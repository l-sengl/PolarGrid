"""Phase 8 (Add-on) tests: Anti-Mojibaker heuristics, presets, sidecar repair, Undo/Redo, and UI."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QThreadPool

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.mojibake import (
    CHARSET_PRESETS,
    MojibakeRepairConfig,
    detect_mojibake_candidates,
    repair_value,
)
from csv_editor.engine.types import CsvImportConfig
from csv_editor.ui.dialogs.mojibake_repair import MojibakeRepairDialog


def _make_mojibake(text: str, true_enc: str, wrong_enc: str, passes: int = 1) -> str:
    cur = text
    for _ in range(passes):
        cur = cur.encode(true_enc).decode(wrong_enc)
    return cur


def test_presets_utf8_as_cp1252_de_fr_es() -> None:
    """Verify detection and repair for all 3 built-in presets (de, fr, es)."""
    # Deutsch
    de_clean = ["für", "Müller", "Straße", "100 €", "Österreich", "Übung"]
    de_broken = [_make_mojibake(s, "utf-8", "cp1252") for s in de_clean]
    de_cands = detect_mojibake_candidates(de_broken, expected_chars=CHARSET_PRESETS["de"])
    assert de_cands
    top_de = de_cands[0]
    assert top_de.encode_as == "cp1252"
    assert top_de.decode_as == "utf-8"
    assert top_de.passes == 1
    assert [
        repair_value(
            s, top_de.encode_as, top_de.decode_as, top_de.passes, True, CHARSET_PRESETS["de"]
        )
        for s in de_broken
    ] == de_clean

    # Französisch
    fr_clean = ["café", "crème brûlée", "élève", "garçon", "cœur", "50 €"]
    fr_broken = [_make_mojibake(s, "utf-8", "cp1252") for s in fr_clean]
    fr_cands = detect_mojibake_candidates(fr_broken, expected_chars=CHARSET_PRESETS["fr"])
    assert fr_cands
    top_fr = fr_cands[0]
    assert top_fr.encode_as == "cp1252"
    assert top_fr.decode_as == "utf-8"
    assert [
        repair_value(
            s, top_fr.encode_as, top_fr.decode_as, top_fr.passes, True, CHARSET_PRESETS["fr"]
        )
        for s in fr_broken
    ] == fr_clean

    # Spanisch
    es_clean = ["español", "niño", "canción", "¿Cómo estás?", "¡Hola!", "pingüino"]
    es_broken = [_make_mojibake(s, "utf-8", "cp1252") for s in es_clean]
    es_cands = detect_mojibake_candidates(es_broken, expected_chars=CHARSET_PRESETS["es"])
    assert es_cands
    top_es = es_cands[0]
    assert top_es.encode_as == "cp1252"
    assert top_es.decode_as == "utf-8"
    assert [
        repair_value(
            s, top_es.encode_as, top_es.decode_as, top_es.passes, True, CHARSET_PRESETS["es"]
        )
        for s in es_broken
    ] == es_clean


def test_double_mojibake_detection_and_repair() -> None:
    """Detect and repair 2-pass double-mojibake (e.g. fÃƒÂ¼r -> für)."""
    clean = ["für", "Müller", "Größe", "Äpfel", "Öl"]
    doubled = [_make_mojibake(s, "utf-8", "cp1252", passes=2) for s in clean]
    assert doubled[0] == "fÃƒÂ¼r"

    cands = detect_mojibake_candidates(doubled, expected_chars=CHARSET_PRESETS["de"])
    assert cands
    top = cands[0]
    assert top.passes == 2
    assert top.decode_as == "utf-8"
    repaired = [
        repair_value(s, top.encode_as, top.decode_as, top.passes, True, CHARSET_PRESETS["de"])
        for s in doubled
    ]
    assert repaired == clean


def test_legacy_codepages_cp850_and_mac_roman_as_cp1252() -> None:
    """Detect and repair legacy DOS cp850 and mac_roman misdecoded as cp1252."""
    # CP850 -> CP1252
    cp850_clean = ["März", "Größe", "Ärger", "Öffnung", "Über"]
    cp850_broken = [_make_mojibake(s, "cp850", "cp1252") for s in cp850_clean]
    cands_850 = detect_mojibake_candidates(cp850_broken, expected_chars=CHARSET_PRESETS["de"])
    assert cands_850
    top_850 = cands_850[0]
    assert top_850.encode_as == "cp1252"
    assert top_850.decode_as == "cp850"
    assert [
        repair_value(
            s, top_850.encode_as, top_850.decode_as, top_850.passes, True, CHARSET_PRESETS["de"]
        )
        for s in cp850_broken
    ] == cp850_clean

    # Mac Roman -> CP1252
    mac_clean = ["Müller", "Straße", "Bäcker", "Schön"]
    mac_broken = [_make_mojibake(s, "mac_roman", "cp1252") for s in mac_clean]
    cands_mac = detect_mojibake_candidates(mac_broken, expected_chars=CHARSET_PRESETS["de"])
    assert cands_mac
    top_mac = cands_mac[0]
    assert top_mac.encode_as == "cp1252"
    assert top_mac.decode_as == "mac_roman"
    assert [
        repair_value(
            s, top_mac.encode_as, top_mac.decode_as, top_mac.passes, True, CHARSET_PRESETS["de"]
        )
        for s in mac_broken
    ] == mac_clean


def test_mixed_data_protection_sidecar_new_column_and_undo_redo(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Verify mixed-data protection, in_place vs new column, overlay merge, and Undo/Redo."""
    csv_path = tmp_csv_dir / "mixed_mojibake.csv"
    broken_mueller = _make_mojibake("Müller", "utf-8", "cp1252")
    broken_strasse = _make_mojibake("Straße", "utf-8", "cp1252")
    broken_euro = _make_mojibake("12 €", "utf-8", "cp1252")

    # Mix already-valid German strings with mojibake in the exact same column
    csv_path.write_text(
        "\n".join(
            [
                "id;text",
                f"1;{broken_mueller}",
                "2;für",
                f"3;{broken_strasse}",
                "4;Österreich",
                f"5;{broken_euro}",
                "6;ASCII only",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        text_col_id = snap0.columns[1].col_id

        # Analyze via CsvEngine
        cands = engine.analyze_mojibake(text_col_id, expected_chars=CHARSET_PRESETS["de"])
        assert cands
        top = cands[0]
        assert top.encode_as == "cp1252"
        assert top.decode_as == "utf-8"

        # 1. Repair into a NEW column (in_place=False)
        cfg_new = MojibakeRepairConfig(
            col_ids=[text_col_id],
            encode_as=top.encode_as,
            decode_as=top.decode_as,
            passes=top.passes,
            only_suspicious=True,
            target_chars=CHARSET_PRESETS["de"],
            in_place=False,
        )
        snap1 = engine.apply_mojibake_repair(cfg_new)
        assert len(snap1.columns) == 3
        assert snap1.columns[2].name == "text_repariert"
        new_cid = snap1.columns[2].col_id

        page1 = engine.fetch_page(0, 6, [text_col_id, new_cid])
        # Original column untouched
        assert page1[text_col_id][0] == broken_mueller
        # New column repaired AND already-valid cells protected
        assert page1[new_cid] == [
            "Müller",
            "für",
            "Straße",
            "Österreich",
            "12 €",
            "ASCII only",
        ]

        # Undo restores 2 columns
        snap_undo = engine.undo()
        assert len(snap_undo.columns) == 2

        # Redo restores 3 columns
        snap_redo = engine.redo()
        assert len(snap_redo.columns) == 3

        # 2. Repair in-place on original column (with an unpromoted overlay edit too!)
        engine.undo()
        engine.set_cells([(5, text_col_id, _make_mojibake("Büro", "utf-8", "cp1252"))])
        cfg_inplace = MojibakeRepairConfig(
            col_ids=[text_col_id],
            encode_as=top.encode_as,
            decode_as=top.decode_as,
            passes=top.passes,
            only_suspicious=True,
            target_chars=CHARSET_PRESETS["de"],
            in_place=True,
        )
        progress_events: list[int] = []
        snap_in = engine.apply_mojibake_repair(
            cfg_inplace, progress_cb=lambda pct, _msg: progress_events.append(pct)
        )
        assert len(snap_in.columns) == 2
        assert progress_events[0] == 0
        assert progress_events[-1] == 100
        page_in = engine.fetch_page(0, 6, [text_col_id])
        assert page_in[text_col_id] == [
            "Müller",
            "für",
            "Straße",
            "Österreich",
            "12 €",
            "Büro",
        ]

        # Undo restores broken values
        engine.undo()
        page_back = engine.fetch_page(0, 6, [text_col_id])
        assert page_back[text_col_id][0] == broken_mueller
        assert page_back[text_col_id][5] == _make_mojibake("Büro", "utf-8", "cp1252")


def test_mojibake_module_has_no_qt_imports() -> None:
    """Verify AGENTS.md rule: engine/mojibake.py never imports PySide6."""
    code = (
        "import sys; import csv_editor.engine.mojibake; "
        "assert not any(m.startswith('PySide6') for m in sys.modules)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_mojibake_repair_dialog_ui(qtbot, tmp_csv_dir: Path, tmp_path: Path) -> None:
    """Verify MojibakeRepairDialog preset switching, candidate ranking, and preview table."""
    csv_path = tmp_csv_dir / "ui_mojibake.csv"
    broken_cafe = _make_mojibake("café", "utf-8", "cp1252")
    broken_garcon = _make_mojibake("garçon", "utf-8", "cp1252")
    csv_path.write_text(f"id;txt\n1;{broken_cafe}\n2;{broken_garcon}\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        samples = engine.sample_non_ascii_values(snap.columns[1].col_id)

        dlg = MojibakeRepairDialog(
            engine=engine,
            columns=snap.columns,
            initial_col_idx=1,
            initial_samples=samples,
        )
        qtbot.addWidget(dlg)

        # Switch preset to French ("fr")
        fr_idx = dlg.preset_combo.findData("fr")
        assert fr_idx >= 0
        dlg.preset_combo.setCurrentIndex(fr_idx)

        assert dlg.candidate_list.count() >= 1
        assert dlg.preview_table.rowCount() >= 2
        repaired_vals = {
            dlg.preview_table.item(r, 1).text() for r in range(dlg.preview_table.rowCount())
        }
        assert "café" in repaired_vals
        assert "garçon" in repaired_vals

        dlg.new_column_check.setChecked(True)
        cfg = dlg.get_config()
        assert cfg.col_ids == [c.col_id for c in snap.columns]
        assert cfg.encode_as == "cp1252"
        assert cfg.decode_as == "utf-8"
        assert cfg.in_place is False
        assert cfg.only_suspicious is True

        dlg.close()
        QThreadPool.globalInstance().waitForDone(2000)


def test_sloppy_cp1252_header_bom_and_multi_column_sample(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Verify Sloppy-CP1252 (0x81..0x9D gaps), header ï»¿ BOM cleanup, and multi-col sampling."""
    # 1. Sloppy-CP1252 handles both CP1252 Euro ('â‚¬') AND C1 gap bytes ('Ã\x81lvaro' -> 'Álvaro')
    assert (
        repair_value("Ã\x81lvaro 10 â‚¬", "cp1252", "utf-8", 1, True, CHARSET_PRESETS["es"])
        == "Álvaro 10 €"
    )
    assert (
        repair_value("Ã‡aÄŸlar Åžahin", "cp1252", "utf-8", 1, True, CHARSET_PRESETS["de"])
        == "Çağlar Şahin"
    )

    # 2. Header BOM 'ï»¿id' & multi-column sampling across columns
    csv_path = tmp_csv_dir / "bom_and_multi.csv"
    csv_path.write_text(
        "ï»¿id;name;betrag\n1;MÃ¼ller;12,50 â‚¬\n2;StraÃŸe;99,00 â‚¬\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        assert snap0.columns[0].name == "ï»¿id"

        all_cids = [c.col_id for c in snap0.columns]
        multi_samples = engine.sample_non_ascii_values_multi(all_cids)
        assert "ï»¿id" in multi_samples
        assert "MÃ¼ller" in multi_samples
        assert "12,50 â‚¬" in multi_samples

        snap1 = engine.apply_mojibake_repair(
            MojibakeRepairConfig(
                col_ids=all_cids,
                encode_as="cp1252",
                decode_as="utf-8",
                passes=1,
                only_suspicious=True,
                target_chars=CHARSET_PRESETS["de"],
                in_place=True,
            )
        )
        assert snap1.columns[0].name == "id"
        page = engine.fetch_page(0, 2, [c.col_id for c in snap1.columns])
        assert page[snap1.columns[1].col_id] == ["Müller", "Straße"]
        assert page[snap1.columns[2].col_id] == ["12,50 €", "99,00 €"]

