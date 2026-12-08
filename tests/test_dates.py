"""Phase 15 tests: Date format conversion, Calc patterns, import column types, and date sort."""

from __future__ import annotations

from pathlib import Path

import polars as pl
from PySide6.QtWidgets import QGroupBox

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.dates import (
    convert_series_date_format,
    translate_calc_date_pattern,
)
from csv_editor.engine.recipe import Recipe, RecipeRunner, format_recipe_as_prompt
from csv_editor.engine.types import (
    CsvExportConfig,
    CsvImportConfig,
    DateConversionConfig,
    SortSpec,
)
from csv_editor.main import main as cli_main
from csv_editor.ui.dialogs.date_format_dialog import DateFormatDialog
from csv_editor.ui.dialogs.import_wizard import ImportWizardDialog


def test_translate_calc_date_pattern_de_en_and_strftime() -> None:
    """Verify German/English Calc format codes and strftime passthrough."""
    assert translate_calc_date_pattern("TT.MM.JJJJ") == "%d.%m.%Y"
    assert translate_calc_date_pattern("DD.MM.YYYY") == "%d.%m.%Y"
    assert translate_calc_date_pattern("JJJJ-MM-TT HH:MM:SS") == "%Y-%m-%d %H:%M:%S"
    assert translate_calc_date_pattern("TT.MM.JJJJ HH:MM") == "%d.%m.%Y %H:%M"
    assert translate_calc_date_pattern("TT.MM.JJ") == "%d.%m.%y"
    assert translate_calc_date_pattern("%d.%m.%Y %H:%M") == "%d.%m.%Y %H:%M"
    assert translate_calc_date_pattern("TT. MMM JJJJ") == "%d. %b %Y"
    assert translate_calc_date_pattern("MMMM JJJJ") == "%B %Y"


def test_dmy_vs_mdy_disambiguation_and_unparsed_protection() -> None:
    """Ambiguous '04/05/2026' parses as 04.05 (DMY) vs 05.04 (MDY); 'k.A.' stays intact."""
    s = pl.Series("d", ["04/05/2026", "k.A.", "", None], dtype=pl.String)

    out_dmy, ch_dmy = convert_series_date_format(
        s, source_mode="dmy", target_format="TT.MM.JJJJ", keep_unparsed=True
    )
    assert out_dmy.to_list() == ["04.05.2026", "k.A.", "", None]
    assert ch_dmy == 1

    out_mdy, ch_mdy = convert_series_date_format(
        s, source_mode="mdy", target_format="TT.MM.JJJJ", keep_unparsed=True
    )
    assert out_mdy.to_list() == ["05.04.2026", "k.A.", "", None]
    assert ch_mdy == 1

    out_drop, _ = convert_series_date_format(
        s, source_mode="mdy", target_format="TT.MM.JJJJ", keep_unparsed=False
    )
    assert out_drop.to_list() == ["05.04.2026", None, None, None]


def test_excel_serial_unix_ts_iso_and_german_month_names() -> None:
    """Verify Excel serials, Unix timestamps, ISO-8601, German/English months, and quarters."""
    # Excel serials: 45658 -> 2025-01-01, 46022 -> 2025-12-31
    s_excel = pl.Series("e", ["45658", "46022", "text"], dtype=pl.String)
    out_excel, _ = convert_series_date_format(
        s_excel, source_mode="excel_serial", target_format="TT.MM.JJJJ", keep_unparsed=True
    )
    assert out_excel.to_list() == ["01.01.2025", "31.12.2025", "text"]

    # Unix timestamps (seconds and milliseconds)
    s_unix = pl.Series("u", ["1735689600", "1735689600000"], dtype=pl.String)
    out_unix, _ = convert_series_date_format(
        s_unix, source_mode="unix_ts", target_format="JJJJ-MM-TT", keep_unparsed=True
    )
    assert out_unix.to_list() == ["2025-01-01", "2025-01-01"]

    # ISO-8601 with T / Z / fractional seconds + compact YYYYMMDD
    s_iso = pl.Series(
        "i",
        ["2026-03-15T14:30:45.123Z", "20251231"],
        dtype=pl.String,
    )
    out_iso_de, _ = convert_series_date_format(
        s_iso, source_mode="ymd", target_format="TT. MMM JJJJ", locale="de"
    )
    assert out_iso_de.to_list() == ["15. Mär 2026", "31. Dez 2025"]

    out_iso_en, _ = convert_series_date_format(
        s_iso, source_mode="ymd", target_format="MMMM JJJJ", locale="en"
    )
    assert out_iso_en.to_list() == ["March 2026", "December 2025"]

    out_quarter, _ = convert_series_date_format(
        s_iso, source_mode="ymd", target_format="Q JJJJ", locale="de"
    )
    assert out_quarter.to_list() == ["Q1 2026", "Q4 2025"]


def test_engine_date_conversion_undo_redo_and_new_column(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Test CsvEngine.convert_date_format (in-place & new column) with Undo/Redo."""
    src = tmp_csv_dir / "dates.csv"
    src.write_text(
        "id;us_date;note\n"
        "1;04/05/2026;ok\n"
        "2;12/31/2025;ok\n"
        "3;offen;keep\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=src, delimiter=";", all_as_text=True))
        date_cid = snap.columns[1].col_id

        cfg_preview = DateConversionConfig(
            col_ids=[date_cid],
            source_mode="mdy",
            target_format="TT.MM.JJJJ",
            keep_unparsed=True,
        )
        pairs = engine.preview_date_conversion(cfg_preview, max_samples=20)
        assert pairs == [
            ("04/05/2026", "05.04.2026"),
            ("12/31/2025", "31.12.2025"),
            ("offen", "offen"),
        ]

        # In-place conversion
        snap2 = engine.convert_date_format(cfg_preview)
        vals = engine.fetch_page(0, 3, [date_cid])[date_cid]
        assert vals == ["05.04.2026", "31.12.2025", "offen"]

        # Undo restores original values
        engine.undo()
        assert engine.fetch_page(0, 3, [date_cid])[date_cid] == [
            "04/05/2026",
            "12/31/2025",
            "offen",
        ]

        # Redo reapplies
        engine.redo()
        assert engine.fetch_page(0, 3, [date_cid])[date_cid] == [
            "05.04.2026",
            "31.12.2025",
            "offen",
        ]

        # New column mode
        cfg_new = DateConversionConfig(
            col_ids=[date_cid],
            source_mode="dmy",
            target_format="JJJJ-MM-TT",
            in_place=False,
            new_col_name="iso_datum",
        )
        snap3 = engine.convert_date_format(cfg_new)
        assert len(snap3.columns) == len(snap2.columns) + 1
        new_col = next(c for c in snap3.columns if c.name == "iso_datum")
        assert engine.fetch_page(0, 3, [new_col.col_id])[new_col.col_id] == [
            "2026-04-05",
            "2025-12-31",
            "offen",
        ]


def test_import_column_types_date_mdy_and_forced_text(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Verify CsvImportConfig.column_types in sniff preview AND batch import."""
    src = tmp_csv_dir / "us_import.csv"
    src.write_text(
        "plz;order_date;qty\n"
        "00123;04/05/2026;10\n"
        "04567;12/31/2025;20\n",
        encoding="utf-8",
    )

    cfg = CsvImportConfig(
        path=src,
        delimiter=";",
        all_as_text=False,
        column_types={0: "text", 1: "date_mdy"},
        import_date_target_format="TT.MM.JJJJ",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        sniffed = engine.sniff(src, override=cfg)
        assert sniffed.preview_rows[0][1] == "05.04.2026"
        assert sniffed.preview_rows[1][1] == "31.12.2025"

        snap = engine.load_csv(cfg)
        plz_cid, dt_cid, qty_cid = [c.col_id for c in snap.columns]
        page = engine.fetch_page(0, 2, [plz_cid, dt_cid, qty_cid])
        # Leading zeros preserved for col 0 ("text"), US dates normalized for col 1, int for col 2
        assert page[plz_cid] == ["00123", "04567"]
        assert page[dt_cid] == ["05.04.2026", "31.12.2025"]
        assert page[qty_cid] == [10, 20]


def test_chronological_sort_on_german_date_strings(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Sorting a TT.MM.JJJJ string column must sort chronologically, not alphabetically."""
    src = tmp_csv_dir / "chrono.csv"
    src.write_text(
        "datum;label\n"
        "31.12.2025;silvester\n"
        "02.01.2026;neujahr2\n"
        "15.06.2025;sommer\n"
        "01.01.2025;anfang\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=src, delimiter=";", all_as_text=True))
        dt_cid = snap.columns[0].col_id

        # Ascending chronological order (alphabetically "01.01.2025", "02.01.2026", "15.06.2025"!)
        engine.apply_filters_and_sort([], [SortSpec(col_id=dt_cid, descending=False)])
        asc = engine.fetch_page(0, 4, [dt_cid])[dt_cid]
        assert asc == ["01.01.2025", "15.06.2025", "31.12.2025", "02.01.2026"]

        # Descending chronological order
        engine.apply_filters_and_sort([], [SortSpec(col_id=dt_cid, descending=True)])
        desc = engine.fetch_page(0, 4, [dt_cid])[dt_cid]
        assert desc == ["02.01.2026", "31.12.2025", "15.06.2025", "01.01.2025"]


def test_recipe_runner_and_cli_for_date_conversion(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Record convert_date_format in Recipe and replay via RecipeRunner + headless CLI."""
    csv_a = tmp_csv_dir / "a.csv"
    csv_a.write_text("id;datum\n1;04/25/2026\n2;12/31/2025\n", encoding="utf-8")

    csv_b = tmp_csv_dir / "b.csv"
    csv_b.write_text("id;datum\n10;01/15/2026\n20;offen\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "t1") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_a, delimiter=";", all_as_text=True))
        dt_cid = snap.columns[1].col_id
        engine.convert_date_format(
            DateConversionConfig(
                col_ids=[dt_cid],
                source_mode="mdy",
                target_format="TT.MM.JJJJ",
                keep_unparsed=True,
            )
        )
        engine.export_csv(
            CsvExportConfig(path=tmp_path / "a_out.csv", delimiter=";", line_terminator="\n")
        )
        recipe: Recipe = engine.get_active_recipe(name="Datum-Rezept")

    assert any(s.kind == "convert_date_format" for s in recipe.steps)
    prompt_text = format_recipe_as_prompt(recipe)
    assert "Datumsformat umstellen" in prompt_text

    # Replay via RecipeRunner
    out_runner = tmp_path / "b_runner.csv"
    RecipeRunner.run(recipe, input_path=csv_b, output_path=out_runner, temp_root=tmp_path / "t2")
    assert out_runner.read_text(encoding="utf-8").splitlines() == [
        "id;datum",
        "10;15.01.2026",
        "20;offen",
    ]

    # Replay via headless CLI `csv-editor run`
    recipe_file = tmp_path / "dates.csvrecipe.json"
    recipe.save(recipe_file)
    out_cli = tmp_path / "b_cli.csv"
    rc = cli_main(["run", str(recipe_file), "--input", str(csv_b), "--output", str(out_cli)])
    assert rc == 0
    assert out_cli.read_text(encoding="utf-8").splitlines() == [
        "id;datum",
        "10;15.01.2026",
        "20;offen",
    ]


def test_import_wizard_column_type_ui_and_date_format_dialog(
    qtbot, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Verify ImportWizardDialog column type preview and DateFormatDialog live preview."""
    src = tmp_csv_dir / "ui_dates.csv"
    src.write_text("id;us_dt\n1;04/05/2026\n2;12/31/2025\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        wiz = ImportWizardDialog(engine, src)
        qtbot.addWidget(wiz)
        wiz.set_column_type(1, "date_mdy")
        cfg = wiz.get_config()
        assert cfg.all_as_text is False
        assert cfg.column_types == {0: "text", 1: "date_mdy"}
        assert wiz.preview_table.item(0, 1).text() == "2026-04-05"
        wiz.close()

        snap = engine.load_csv(CsvImportConfig(path=src, delimiter=";", all_as_text=True))
        dlg = DateFormatDialog(engine, snap.columns, initial_col_ids=[snap.columns[1].col_id])
        qtbot.addWidget(dlg)

        titles = [gb.title() for gb in dlg.findChildren(QGroupBox)]
        assert "Quelle && Spalte" in titles

        mdy_idx = dlg.source_mode_combo.findData("mdy")
        assert mdy_idx >= 0
        dlg.source_mode_combo.setCurrentIndex(mdy_idx)
        dlg.target_format_edit.setText("TT.MM.JJJJ")

        assert dlg.preview_table.rowCount() == 2
        assert dlg.preview_table.item(0, 0).text() == "04/05/2026"
        assert dlg.preview_table.item(0, 1).text() == "05.04.2026"
        assert dlg.preview_table.item(1, 1).text() == "31.12.2025"
        dlg.close()
