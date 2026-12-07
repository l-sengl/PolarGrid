"""Recipe & Automation dialog: 1-click JSON templates, Dropzone, Headless-CLI & AI-Prompt export."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QFontDatabase
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from csv_editor.engine.recipe import Recipe, RecipeStep, format_recipe_as_prompt


class _TemplateDropZone(QLabel):
    """Drag-&-Drop target accepting CSV files to immediately execute the active recipe."""

    csv_dropped = Signal(Path)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "Vorlagen-Dropzone: Neue CSV-Datei hierher ziehen, um dieses Rezept direkt auszuführen",
            parent,
        )
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAcceptDrops(True)
        self.setMinimumHeight(46)
        self.setStyleSheet(
            "QLabel { border: 2px dashed palette(mid); border-radius: 6px; padding: 8px; }"
        )

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.is_file() and p.suffix.lower() in (".csv", ".tsv", ".txt"):
                        event.acceptProposedAction()
                        return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.is_file() and p.suffix.lower() in (".csv", ".tsv", ".txt"):
                        event.acceptProposedAction()
                        self.csv_dropped.emit(p)
                        return
        event.ignore()


class RecipePanelDialog(QDialog):
    """View, toggle, save (.csvrecipe.json), run, and copy CLI / AI-Prompt specs for recipes."""

    run_recipe_requested = Signal(object, Path, Path)

    def __init__(
        self,
        recipe: Recipe,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._base_recipe = recipe
        self._steps: list[RecipeStep] = list(recipe.steps)

        self.setWindowTitle("Rezept & Automatisierung (1-Klick-Vorlagen & Headless-CLI)")
        self.resize(960, 660)

        self._build_ui()
        self._populate_steps()
        self._refresh_previews()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Top bar: Recipe Name + Load Template button
        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Rezept-Name:", self))
        self.name_edit = QLineEdit(self._base_recipe.name, self)
        name_row.addWidget(self.name_edit, 1)

        self.btn_load_template = QPushButton("Vorlage laden (.csvrecipe.json)...", self)
        self.btn_load_template.clicked.connect(self._on_load_template)
        name_row.addWidget(self.btn_load_template)
        root.addLayout(name_row)

        # Import / Export summary line
        self.io_summary_label = QLabel("", self)
        root.addWidget(self.io_summary_label)

        # Splitter: left = step checklist, right = CLI one-liner + AI-Prompt / JSON spec
        splitter = QSplitter(Qt.Orientation.Horizontal, self)

        left_group = QGroupBox("Aufgezeichnete Schritte", self)
        left_layout = QVBoxLayout(left_group)
        self.step_list = QListWidget(self)
        left_layout.addWidget(self.step_list, 1)

        step_btns = QHBoxLayout()
        self.btn_remove_step = QPushButton("Ausgewählten Schritt entfernen", self)
        self.btn_remove_step.clicked.connect(self._on_remove_selected_step)
        step_btns.addWidget(self.btn_remove_step)
        step_btns.addStretch(1)
        left_layout.addLayout(step_btns)
        splitter.addWidget(left_group)

        right_group = QGroupBox("Headless-CLI && Rezept-Spezifikation (KI-Prompt / JSON)", self)
        right_layout = QVBoxLayout(right_group)

        cli_row = QHBoxLayout()
        self.cli_edit = QLineEdit(self)
        self.cli_edit.setReadOnly(True)
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.cli_edit.setFont(mono)
        self.btn_copy_cli = QPushButton("CLI-Befehl kopieren", self)
        self.btn_copy_cli.clicked.connect(self._on_copy_cli)
        cli_row.addWidget(self.cli_edit, 1)
        cli_row.addWidget(self.btn_copy_cli)
        right_layout.addLayout(cli_row)

        self.spec_preview = QPlainTextEdit(self)
        self.spec_preview.setReadOnly(True)
        self.spec_preview.setFont(mono)
        right_layout.addWidget(self.spec_preview, 1)

        spec_btns = QHBoxLayout()
        self.btn_copy_prompt = QPushButton("Als KI-Prompt / Spezifikation kopieren", self)
        self.btn_copy_prompt.clicked.connect(self._on_copy_prompt)
        spec_btns.addStretch(1)
        spec_btns.addWidget(self.btn_copy_prompt)
        right_layout.addLayout(spec_btns)
        splitter.addWidget(right_group)

        splitter.setSizes([360, 580])
        root.addWidget(splitter, 1)

        # Drag & Drop zone for immediate batch execution
        self.drop_zone = _TemplateDropZone(self)
        self.drop_zone.csv_dropped.connect(self._on_csv_dropped)
        root.addWidget(self.drop_zone)

        # Bottom action buttons
        action_row = QHBoxLayout()
        self.btn_save_template = QPushButton(
            "Als 1-Klick-Vorlage speichern (.csvrecipe.json)...", self
        )
        self.btn_save_template.clicked.connect(self._on_save_template)
        self.btn_run_on_csv = QPushButton("Auf CSV-Datei ausführen...", self)
        self.btn_run_on_csv.clicked.connect(self._on_run_on_csv)
        self.btn_close = QPushButton("Schließen", self)
        self.btn_close.clicked.connect(self.accept)

        action_row.addWidget(self.btn_save_template)
        action_row.addWidget(self.btn_run_on_csv)
        action_row.addStretch(1)
        action_row.addWidget(self.btn_close)
        root.addLayout(action_row)

        # Live preview updates
        self.name_edit.textChanged.connect(self._refresh_previews)
        self.step_list.itemChanged.connect(self._on_step_toggled)

    def _populate_steps(self) -> None:
        self.step_list.blockSignals(True)
        try:
            self.step_list.clear()
            imp = self._base_recipe.import_config
            exp = self._base_recipe.export_config
            imp_desc = (
                f"{imp.get('encoding', 'utf-8')}, Trenner {imp.get('delimiter', ';')!r}"
                if imp
                else "Standard (UTF-8, ';')"
            )
            exp_desc = (
                f"{exp.get('encoding', 'utf-8')}, Trenner {exp.get('delimiter', ';')!r}"
                if exp
                else "Standard (UTF-8, ';')"
            )
            self.io_summary_label.setText(
                f"<b>Import:</b> {imp_desc}   |   <b>Export:</b> {exp_desc}   "
                f"|   <b>Schritte:</b> {len(self._steps)}"
            )
            for idx, step in enumerate(self._steps, start=1):
                item = QListWidgetItem(f"{idx}. {step.label}", self.step_list)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(
                    Qt.CheckState.Checked if step.enabled else Qt.CheckState.Unchecked
                )
        finally:
            self.step_list.blockSignals(False)

    def _on_step_toggled(self, item: QListWidgetItem) -> None:
        row = self.step_list.row(item)
        if 0 <= row < len(self._steps):
            step = self._steps[row]
            self._steps[row] = RecipeStep(
                kind=step.kind,
                params=step.params,
                label=step.label,
                enabled=(item.checkState() == Qt.CheckState.Checked),
            )
            self._refresh_previews()

    def _on_remove_selected_step(self) -> None:
        row = self.step_list.currentRow()
        if 0 <= row < len(self._steps):
            self._steps.pop(row)
            self._populate_steps()
            self._refresh_previews()

    def build_recipe(self) -> Recipe:
        """Build the current `Recipe` reflecting checked/removed steps and name."""
        return Recipe(
            version=self._base_recipe.version,
            name=self.name_edit.text().strip() or "Unbenanntes Rezept",
            created_at=self._base_recipe.created_at,
            import_config=dict(self._base_recipe.import_config),
            steps=tuple(self._steps),
            export_config=dict(self._base_recipe.export_config),
        )

    def _build_cli_command(self, recipe: Recipe) -> str:
        safe_name = recipe.name.replace('"', "").replace(" ", "_")
        return f'csv-editor run "{safe_name}.csvrecipe.json" --input input.csv --output output.csv'

    def _refresh_previews(self) -> None:
        recipe = self.build_recipe()
        self.cli_edit.setText(self._build_cli_command(recipe))
        self.spec_preview.setPlainText(format_recipe_as_prompt(recipe))

    def _on_copy_cli(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self.cli_edit.text())

    def _on_copy_prompt(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self.spec_preview.toPlainText())

    def _on_save_template(self) -> None:
        default_name = f"{self.build_recipe().name.replace(' ', '_')}.csvrecipe.json"
        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Als 1-Klick-Vorlage speichern",
            str(Path.home() / default_name),
            "CSV-Rezept-Vorlagen (*.csvrecipe.json);;JSON-Dateien (*.json)",
        )
        if not filename:
            return
        path = Path(filename)
        if not path.name.endswith(".json"):
            path = path.with_suffix(".csvrecipe.json")
        self.build_recipe().save(path)
        QMessageBox.information(
            self,
            "Vorlage gespeichert",
            f"1-Klick-Vorlage gespeichert:\n{path}\n\n"
            f'Headless-CLI:\ncsv-editor run "{path.name}" --input input.csv --output output.csv',
        )

    def _on_load_template(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self,
            "Rezept-Vorlage laden",
            str(Path.home()),
            "CSV-Rezept-Vorlagen (*.csvrecipe.json *.json);;Alle Dateien (*.*)",
        )
        if not filename:
            return
        try:
            loaded = Recipe.load(Path(filename))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Fehler beim Laden", f"Vorlage ungültig:\n{exc}")
            return
        self._base_recipe = loaded
        self._steps = list(loaded.steps)
        self.name_edit.setText(loaded.name)
        self._populate_steps()
        self._refresh_previews()

    def _on_csv_dropped(self, input_path: Path) -> None:
        default_out = input_path.with_name(f"{input_path.stem}_processed.csv")
        self.run_recipe_requested.emit(self.build_recipe(), input_path, default_out)

    def _on_run_on_csv(self) -> None:
        in_name, _ = QFileDialog.getOpenFileName(
            self,
            "Eingabe-CSV für Vorlage wählen",
            str(Path.home()),
            "CSV-Dateien (*.csv *.tsv *.txt);;Alle Dateien (*.*)",
        )
        if not in_name:
            return
        in_path = Path(in_name)
        default_out = in_path.with_name(f"{in_path.stem}_processed.csv")
        out_name, _ = QFileDialog.getSaveFileName(
            self,
            "Zieldatei für Ausgabe-CSV wählen",
            str(default_out),
            "CSV-Dateien (*.csv);;Alle Dateien (*.*)",
        )
        if not out_name:
            return
        self.run_recipe_requested.emit(self.build_recipe(), in_path, Path(out_name))
