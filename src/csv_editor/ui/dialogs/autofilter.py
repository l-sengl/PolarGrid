"""LibreOffice Calc-inspired column Autofilter popup dialog.

Supports:
- Searchable value checklist (up to 1,000 distinct values + overflow notice)
- `(Leer)` / `(Nicht leer)` quick filters
- Condition filters (`contains`, `not_contains`, `equals`, `not_equals`,
  `starts_with`, `ends_with`, `regex`, `gt`, `gte`, `lt`, `lte`, `between`)
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from csv_editor.engine.types import FilterCondition, FilterOperator

_CONDITION_OPERATORS: list[tuple[str, FilterOperator | None]] = [
    ("Kein Bedingungsfilter", None),
    ("enthält", "contains"),
    ("enthält nicht", "not_contains"),
    ("ist gleich (=)", "equals"),
    ("ist ungleich (!=)", "not_equals"),
    ("beginnt mit", "starts_with"),
    ("endet mit", "ends_with"),
    ("Regulärer Ausdruck (Regex)", "regex"),
    ("größer als (>)", "gt"),
    ("größer gleich (>=)", "gte"),
    ("kleiner als (<)", "lt"),
    ("kleiner gleich (<=)", "lte"),
    ("zwischen", "between"),
    ("(Leer)", "is_empty"),
    ("(Nicht leer)", "not_empty"),
]

EMPTY_LABEL: str = "(Leer)"


class AutoFilterDialog(QDialog):
    """Column autofilter dialog combining condition filters and distinct value checkboxes."""

    def __init__(
        self,
        col_id: str,
        col_name: str,
        distinct_values: Sequence[str],
        has_more: bool,
        existing_conditions: Sequence[FilterCondition] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._col_id = col_id
        self._col_name = col_name
        self._distinct_values = list(distinct_values)
        self._has_more = has_more
        self._cleared = False
        self._inclusion_mode = False

        self.setWindowTitle(f"Autofilter: {col_name}")
        self.setMinimumWidth(380)
        self.setMinimumHeight(480)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        # --- Condition filter group ---
        cond_group = QGroupBox("Bedingungsfilter", self)
        cond_layout = QVBoxLayout(cond_group)

        self._op_combo = QComboBox(cond_group)
        for label, op in _CONDITION_OPERATORS:
            self._op_combo.addItem(label, op)
        self._op_combo.currentIndexChanged.connect(self._update_condition_inputs)
        cond_layout.addWidget(self._op_combo)

        val_row = QHBoxLayout()
        self._val1_edit = QLineEdit(cond_group)
        self._val1_edit.setPlaceholderText("Wert...")
        self._val2_edit = QLineEdit(cond_group)
        self._val2_edit.setPlaceholderText("Bis-Wert...")
        val_row.addWidget(self._val1_edit)
        val_row.addWidget(self._val2_edit)
        cond_layout.addLayout(val_row)

        self._case_check = QCheckBox("Groß-/Kleinschreibung beachten", cond_group)
        cond_layout.addWidget(self._case_check)
        layout.addWidget(cond_group)

        # --- Value list group ---
        values_group = QGroupBox("Werte filtern", self)
        values_layout = QVBoxLayout(values_group)

        self._search_edit = QLineEdit(values_group)
        self._search_edit.setPlaceholderText("Werte suchen...")
        self._search_edit.textChanged.connect(self._filter_value_list)
        values_layout.addWidget(self._search_edit)

        quick_row = QHBoxLayout()
        self._select_all_btn = QPushButton("Alle auswählen", values_group)
        self._select_all_btn.clicked.connect(lambda: self._set_visible_checked(True))
        self._select_none_btn = QPushButton("Keine auswählen", values_group)
        self._select_none_btn.clicked.connect(lambda: self._set_visible_checked(False))
        quick_row.addWidget(self._select_all_btn)
        quick_row.addWidget(self._select_none_btn)
        values_layout.addLayout(quick_row)

        self._value_list = QListWidget(values_group)
        values_layout.addWidget(self._value_list, 1)

        if has_more:
            notice = QLabel(
                f"Hinweis: Es werden die ersten {len(self._distinct_values):,} "
                "eindeutigen Werte angezeigt.",
                values_group,
            )
            notice.setWordWrap(True)
            notice.setStyleSheet("font-size: 11px;")
            values_layout.addWidget(notice)

        layout.addWidget(values_group, 1)

        # --- Action buttons ---
        btn_row = QHBoxLayout()
        self._clear_btn = QPushButton("Filter entfernen", self)
        self._clear_btn.clicked.connect(self._on_clear)
        self._cancel_btn = QPushButton("Abbrechen", self)
        self._cancel_btn.clicked.connect(self.reject)
        self._apply_btn = QPushButton("Anwenden", self)
        self._apply_btn.setDefault(True)
        self._apply_btn.clicked.connect(self._on_apply)

        btn_row.addWidget(self._clear_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._apply_btn)
        layout.addLayout(btn_row)

        self._populate_values(existing_conditions)
        self._populate_existing_condition(existing_conditions)
        self._update_condition_inputs()

    def _populate_values(self, existing_conditions: Sequence[FilterCondition]) -> None:
        in_set_values: set[str] | None = None
        not_in_set_values: set[str] | None = None
        for cond in existing_conditions:
            if cond.col_id == self._col_id and cond.op == "in_set":
                raw = cond.value if isinstance(cond.value, (list, tuple, set, frozenset)) else []
                in_set_values = {"" if v is None else str(v) for v in raw}
                self._inclusion_mode = True
                break
            if cond.col_id == self._col_id and cond.op == "not_in_set":
                raw = cond.value if isinstance(cond.value, (list, tuple, set, frozenset)) else []
                not_in_set_values = {"" if v is None else str(v) for v in raw}
                self._inclusion_mode = False
                break

        self._value_list.clear()
        for val in self._distinct_values:
            display = EMPTY_LABEL if val == "" else val
            item = QListWidgetItem(display, self._value_list)
            item.setData(Qt.ItemDataRole.UserRole, val)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            if in_set_values is not None:
                checked = val in in_set_values
            elif not_in_set_values is not None:
                checked = val not in not_in_set_values
            else:
                checked = True
            item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)

    def _populate_existing_condition(self, existing_conditions: Sequence[FilterCondition]) -> None:
        for cond in existing_conditions:
            if cond.col_id != self._col_id or cond.op in ("in_set", "not_in_set"):
                continue
            for idx in range(self._op_combo.count()):
                if self._op_combo.itemData(idx) == cond.op:
                    self._op_combo.setCurrentIndex(idx)
                    break
            if cond.value is not None:
                self._val1_edit.setText(str(cond.value))
            if cond.value2 is not None:
                self._val2_edit.setText(str(cond.value2))
            self._case_check.setChecked(cond.case_sensitive)
            break

    def _update_condition_inputs(self) -> None:
        op = self._op_combo.currentData()
        needs_val1 = op is not None and op not in ("is_empty", "not_empty")
        needs_val2 = op == "between"
        self._val1_edit.setEnabled(needs_val1)
        self._val1_edit.setVisible(needs_val1)
        self._val2_edit.setEnabled(needs_val2)
        self._val2_edit.setVisible(needs_val2)
        self._case_check.setEnabled(
            op
            in (
                "contains",
                "not_contains",
                "equals",
                "not_equals",
                "starts_with",
                "ends_with",
                "regex",
            )
        )

    def _filter_value_list(self, text: str) -> None:
        needle = text.strip().lower()
        for i in range(self._value_list.count()):
            item = self._value_list.item(i)
            matches = not needle or needle in item.text().lower()
            item.setHidden(not matches)

    def _set_visible_checked(self, checked: bool) -> None:
        if not self._search_edit.text().strip():
            self._inclusion_mode = not checked
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for i in range(self._value_list.count()):
            item = self._value_list.item(i)
            if not item.isHidden():
                item.setCheckState(state)

    def _on_clear(self) -> None:
        self._cleared = True
        self.accept()

    def _on_apply(self) -> None:
        op: FilterOperator | None = self._op_combo.currentData()
        if op == "between":
            v1 = self._val1_edit.text().strip()
            v2 = self._val2_edit.text().strip()
            if not v1 or not v2:
                QMessageBox.warning(
                    self,
                    "Unvollständiger Bereich",
                    "Bitte geben Sie für 'zwischen' sowohl den Start- als auch den Bis-Wert ein.",
                )
                return
        self.accept()

    def build_conditions(self) -> list[FilterCondition]:
        """Return the active `FilterCondition`s for this column (empty if cleared)."""
        if self._cleared:
            return []

        conditions: list[FilterCondition] = []
        op: FilterOperator | None = self._op_combo.currentData()
        if op is not None:
            if op in ("is_empty", "not_empty"):
                conditions.append(FilterCondition(col_id=self._col_id, op=op))
            elif op == "between":
                v1 = self._val1_edit.text().strip()
                v2 = self._val2_edit.text().strip()
                if v1 and v2:
                    conditions.append(
                        FilterCondition(
                            col_id=self._col_id,
                            op=op,
                            value=v1,
                            value2=v2,
                            case_sensitive=self._case_check.isChecked(),
                        )
                    )
            else:
                v1 = self._val1_edit.text()
                if v1 != "":
                    conditions.append(
                        FilterCondition(
                            col_id=self._col_id,
                            op=op,
                            value=v1,
                            case_sensitive=self._case_check.isChecked(),
                        )
                    )

        # Add value-set condition only when user unchecked at least one value.
        # When `has_more=True` and the user unchecked items from the default all-checked list,
        # emit `not_in_set` so unseen distinct values past the 1,000-item sample are preserved.
        total_items = self._value_list.count()
        if total_items > 0:
            checked_vals: list[str] = []
            unchecked_vals: list[str] = []
            for i in range(total_items):
                item = self._value_list.item(i)
                val_s = str(item.data(Qt.ItemDataRole.UserRole))
                if item.checkState() == Qt.CheckState.Checked:
                    checked_vals.append(val_s)
                else:
                    unchecked_vals.append(val_s)
            if len(checked_vals) < total_items:
                if (
                    self._has_more
                    and not self._inclusion_mode
                    and 0 < len(unchecked_vals) < len(checked_vals)
                ):
                    conditions.append(
                        FilterCondition(
                            col_id=self._col_id,
                            op="not_in_set",
                            value=tuple(unchecked_vals),
                            case_sensitive=True,
                        )
                    )
                else:
                    conditions.append(
                        FilterCondition(
                            col_id=self._col_id,
                            op="in_set",
                            value=tuple(checked_vals),
                            case_sensitive=True,
                        )
                    )

        return conditions
