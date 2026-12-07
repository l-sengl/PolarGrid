#!/usr/bin/env python3
"""Capture Light- and Dark-Theme screenshots of all main CSV Editor windows & dialogs.

Usage:
    QT_QPA_PLATFORM=offscreen .venv/bin/python tools/capture_ui_screenshots.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QThreadPool, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QWidget

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.types import CsvImportConfig, FilterCondition, SortSpec
from csv_editor.ui.dialogs.autofilter import AutoFilterDialog
from csv_editor.ui.dialogs.export_dialog import ExportDialog
from csv_editor.ui.dialogs.find_replace import FindReplaceDialog
from csv_editor.ui.dialogs.import_wizard import ImportWizardDialog
from csv_editor.ui.dialogs.mojibake_repair import MojibakeRepairDialog
from csv_editor.ui.dialogs.python_calc import PythonCalcDialog
from csv_editor.ui.dialogs.sort_dialog import SortDialog
from csv_editor.ui.dialogs.text_to_cols import TextToColumnsDialog
from csv_editor.ui.main_window import MainWindow


def build_dark_palette() -> QPalette:
    """Create a realistic Linux/Windows dark Fusion palette (similar to Cinnamon Dark)."""
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(45, 45, 48))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(230, 230, 230))
    pal.setColor(QPalette.ColorRole.Base, QColor(30, 30, 32))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(38, 38, 42))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(45, 45, 48))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(230, 230, 230))
    pal.setColor(QPalette.ColorRole.Text, QColor(230, 230, 230))
    pal.setColor(QPalette.ColorRole.Button, QColor(55, 55, 60))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(230, 230, 230))
    pal.setColor(QPalette.ColorRole.BrightText, QColor(255, 80, 80))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(42, 130, 218))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    return pal


def build_light_palette(app: QApplication) -> QPalette:
    """Create the default light Fusion palette."""
    return app.style().standardPalette()


def _grab_widget(widget: QWidget, out_path: Path) -> None:
    widget.show()
    QApplication.processEvents()
    QApplication.processEvents()
    pixmap = widget.grab()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pixmap.save(str(out_path))
    widget.close()
    QApplication.processEvents()


def capture_all_screenshots(out_root: Path) -> list[Path]:
    """Render all major CSV Editor views in Light & Dark themes and return saved PNG paths."""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(sys.argv)
    app.setStyle("Fusion")

    saved: list[Path] = []

    with tempfile.TemporaryDirectory(prefix="csv_editor_shots_") as tmp_str:
        tmp = Path(tmp_str)
        sample_csv = tmp / "kunden_demo.csv"
        broken_csv = tmp / "mojibake_demo.csv"

        sample_csv.write_text(
            "\n".join(
                [
                    "id;name;stadt;kategorie;umsatz",
                    "1;Jürgen Müller;München;A;129.90",
                    "2;Bärbel Schröder;Düsseldorf;B;45.00",
                    "3;Günther Weiß;Köln;A;310.50",
                    "4;Käte Böhm;Lübeck;C;89.99",
                    "5;Sören Großmann;Würzburg;A;19.50",
                    "6;Anja Hübner;Nürnberg;B;250.00",
                    "7;José Núñez;Málaga;A;98.50",
                    "8;Çağlar Şahin;İstanbul;B;142.00",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        broken_csv.write_text(
            "ï»¿id;name;adresse;betrag\n"
            "1;JÃ¼rgen MÃ¼ller;KÃ¶nigstraÃŸe 12;129,90 â‚¬\n"
            "2;BÃ¤rbel SchrÃ¶der;Ã„uÃŸere Neustadt 4;45,00 â‚¬\n"
            "3;JosÃ© NÃºÃ±ez;Calle EspaÃ±a 14;98,50 â‚¬\n"
            "4;Ã‡aÄŸlar Åžahin;GÃ¼neÅŸ Weg 6;142,00 â‚¬\n",
            encoding="utf-8",
        )

        for theme_name in ("light", "dark"):
            theme_dir = out_root / theme_name
            theme_dir.mkdir(parents=True, exist_ok=True)
            if theme_name == "dark":
                app.setPalette(build_dark_palette())
            else:
                app.setPalette(build_light_palette(app))

            # 1. MainWindow with data, filter, sort, and frozen column
            win = MainWindow()
            win.resize(1200, 720)
            snap = win._engine.load_csv(
                CsvImportConfig(path=sample_csv, delimiter=";", all_as_text=False)
            )
            snap = win._engine.apply_filters_and_sort(
                filters=[FilterCondition(col_id="c3", op="in_set", value={"A", "B"})],
                sorts=[SortSpec(col_id="c4", descending=True)],
            )
            win._current_file = sample_csv
            win._model.set_snapshot(snap)
            win._update_ui_state()
            win._table_view.freeze_columns(1)
            win._table_view.setCurrentIndex(win._model.index(0, 1))
            win.show()
            loop = QEventLoop()
            QTimer.singleShot(120, loop.quit)
            loop.exec()
            QThreadPool.globalInstance().waitForDone(500)
            QApplication.processEvents()
            win._update_ram_label(force=True)
            p_main = theme_dir / "01_main_window.png"
            _grab_widget(win, p_main)
            saved.append(p_main)

            # 2. Dialogs using a clean engine
            with CsvEngine(temp_root=tmp / f"eng_{theme_name}") as eng:
                wiz = ImportWizardDialog(eng, broken_csv)
                p_wiz = theme_dir / "02_import_wizard.png"
                _grab_widget(wiz, p_wiz)
                saved.append(p_wiz)

                snap_s = eng.load_csv(
                    CsvImportConfig(path=sample_csv, delimiter=";", all_as_text=True)
                )

                af = AutoFilterDialog(
                    col_id=snap_s.columns[2].col_id,
                    col_name=snap_s.columns[2].name,
                    distinct_values=["München", "Düsseldorf", "Köln", "Lübeck", "Málaga"],
                    has_more=False,
                    existing_conditions=[],
                )
                p_af = theme_dir / "03_autofilter.png"
                _grab_widget(af, p_af)
                saved.append(p_af)

                sd = SortDialog(columns=snap_s.columns, existing_sorts=[SortSpec("c4", True)])
                p_sd = theme_dir / "04_sort_dialog.png"
                _grab_widget(sd, p_sd)
                saved.append(p_sd)

                fr = FindReplaceDialog()
                p_fr = theme_dir / "05_find_replace.png"
                _grab_widget(fr, p_fr)
                saved.append(p_fr)

                t2c = TextToColumnsDialog(engine=eng, columns=snap_s.columns, initial_col_idx=1)
                p_t2c = theme_dir / "07_text_to_cols.png"
                _grab_widget(t2c, p_t2c)
                saved.append(p_t2c)

                pc = PythonCalcDialog(eng, snap_s.columns, 1)
                p_pc = theme_dir / "08_python_calc.png"
                _grab_widget(pc, p_pc)
                saved.append(p_pc)

                exp = ExportDialog(default_path=tmp / "out.csv", has_active_filters=True)
                p_exp = theme_dir / "09_export_dialog.png"
                _grab_widget(exp, p_exp)
                saved.append(p_exp)

            with CsvEngine(temp_root=tmp / f"moji_{theme_name}") as eng_m:
                snap_m = eng_m.load_csv(
                    CsvImportConfig(path=broken_csv, delimiter=";", all_as_text=True)
                )
                samples = eng_m.sample_non_ascii_values_multi([c.col_id for c in snap_m.columns])
                moji = MojibakeRepairDialog(
                    engine=eng_m,
                    columns=snap_m.columns,
                    initial_col_idx=1,
                    initial_samples=samples,
                )
                p_moji = theme_dir / "06_mojibake_repair.png"
                _grab_widget(moji, p_moji)
                saved.append(p_moji)

    QThreadPool.globalInstance().waitForDone(2000)
    return saved


if __name__ == "__main__":
    out = Path("test_artifacts/screenshots")
    paths = capture_all_screenshots(out)
    print(f"Captured {len(paths)} screenshots in {out.resolve()}:")
    for p in paths:
        print(f"  - {p}")
