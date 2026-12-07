"""Phase 10 & 14 tests: Spillable RAM-First TempStore, LZ4 Spillover & Chunked Import."""

from __future__ import annotations

from pathlib import Path

import pyarrow as pa
import pyarrow.ipc as pa_ipc

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.mojibake import CHARSET_PRESETS, MojibakeRepairConfig
from csv_editor.engine.temp_store import TempStore
from csv_editor.engine.types import BATCH_SIZE, CsvImportConfig, FilterCondition, SortSpec
from csv_editor.ui.main_window import MainWindow


def test_temp_store_lru_byte_budget_eviction(tmp_path: Path) -> None:
    """Verify strict LRU byte-budget enforcement on spilled disk files."""
    with TempStore(temp_root=tmp_path, memory_mode="turbo", custom_budget_mb=1) as store:
        ipc_path = store.next_path("base")
        schema = pa.schema([pa.field("c0", pa.string())])
        out_file = pa.OSFile(str(ipc_path), "wb")
        writer = pa_ipc.new_file(out_file, schema)
        try:
            # 6 batches x ~300 KB each = ~1.8 MB (> 1 MB budget)
            for b in range(6):
                arr = pa.array([f"Batch_{b}_Payload_" + ("X" * 280) for _ in range(1_000)])
                writer.write_batch(pa.RecordBatch.from_arrays([arr], schema=schema))
        finally:
            writer.close()
            out_file.close()

        for b in range(6):
            _ = store.get_column_batch(ipc_path, b, "c0")
            st = store.get_memory_status()
            assert st.cache_used_bytes <= st.cache_budget_bytes

        # Most recently used batch (5) is still cached -> 0 extra disk reads
        reads_before = store.disk_read_count
        _ = store.get_column_batch(ipc_path, 5, "c0")
        assert store.disk_read_count == reads_before
        assert store.get_memory_status().hit_count >= 1


def test_workspaces_ram_first_zero_disk_writes_and_lz4_spill_on_shrink(
    monkeypatch, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """In Turbo/Auto mode within budget, session has ZERO disk writes; shrinking spills LZ4."""
    monkeypatch.setattr("csv_editor.engine.importer._FAST_IMPORT_MIN_FREE_RAM", 1024)

    csv_path = tmp_csv_dir / "workspaces_ram_first.csv"
    lines = ["id;cat;kunde;preis"]
    for i in range(5_000):
        name = "JÃ¼rgen MÃ¼ller" if i % 10 == 0 else f"Kunde_{i}"
        lines.append(f"{i};CAT_{i % 5};{name};{10.0 + (i % 100):.2f}")
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp", memory_mode="turbo", custom_budget_mb=512) as eng:
        session_dir = eng._temp_store.session_dir

        # 1. Load, filter, sort, auto-fill formula, repair mojibake, deduplicate, undo/redo
        snap = eng.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=False))
        cat_cid = snap.columns[1].col_id
        kunde_cid = snap.columns[2].col_id
        preis_cid = snap.columns[3].col_id

        eng.apply_filters_and_sort(
            [FilterCondition(col_id=cat_cid, op="equals", value="CAT_2")],
            [SortSpec(col_id=preis_cid, descending=True)],
        )
        eng.apply_filters_and_sort([], [])

        snap2 = eng.insert_column(len(snap.columns), "brutto")
        brutto_cid = snap2.columns[-1].col_id
        eng.set_cells([(0, brutto_cid, "=D1*1.19")])
        eng.auto_fill(slice(0, 1), slice(0, snap2.visible_rows), [brutto_cid])

        eng.apply_mojibake_repair(
            MojibakeRepairConfig(
                col_ids=[kunde_cid],
                encode_as="cp1252",
                decode_as="utf-8",
                passes=1,
                only_suspicious=True,
                target_chars=CHARSET_PRESETS["de"],
                in_place=True,
            )
        )
        eng.deduplicate(subset_col_ids=[cat_cid], keep="first")
        eng.undo()

        # Verify 100% RAM-First operation: ZERO temp-disk writes & ZERO .arrow files on disk!
        st_turbo = eng.get_memory_status()
        assert st_turbo.disk_write_count == 0
        assert st_turbo.disk_read_count == 0
        assert st_turbo.spilled_files == 0
        assert st_turbo.in_memory_files >= 1
        assert list(session_dir.glob("*.arrow")) == []

        expected_first_five = eng.fetch_page(0, 5, [kunde_cid, brutto_cid])
        assert expected_first_five[kunde_cid][0] == "Jürgen Müller"

        # 2. Shrink Turbo budget to 1 MB -> forces partial LRU LZ4 spill-to-disk on overflow!
        eng.apply_expression_column(
            target_col_name="big_payload",
            overwrite_col_id=None,
            expr_text="'Payload_' + ('X' * 400)",
            mode="python",
        )
        st_overflow = eng.set_memory_mode("turbo", custom_budget_mb=1)
        assert st_overflow.cache_used_bytes <= st_overflow.cache_budget_bytes
        assert st_overflow.spilled_files >= 1
        assert st_overflow.disk_write_count >= 1

        # 3. Switch to 'eco' -> spills ALL remaining in-memory streams to LZ4 disk!
        st_eco = eng.set_memory_mode("eco", custom_budget_mb=1)
        assert st_eco.mode == "eco"
        assert st_eco.in_memory_files == 0
        assert st_eco.cache_used_bytes <= st_eco.cache_budget_bytes
        assert st_eco.spilled_files >= 2
        spilled_on_disk = list(session_dir.glob("*.arrow"))
        assert len(spilled_on_disk) >= 2

        # Verify spilled LZ4 files read back bit-identically and populate read cache on 2nd scan
        after_spill = eng.fetch_page(0, 5, [kunde_cid, brutto_cid])
        assert after_spill == expected_first_five

        # Switch back to generous budget -> 2nd scan on spilled column has 0 extra disk reads
        eng.set_memory_mode("turbo", custom_budget_mb=512)
        eng.find_next("Jürgen Müller", 0, 0, col_ids=[kunde_cid])
        reads_after_prime = eng.get_memory_status().disk_read_count
        eng.find_next("Kunde_4999", 0, 0, col_ids=[kunde_cid])
        assert eng.get_memory_status().disk_read_count == reads_after_prime


def test_polars_turbo_import_chunked_batches_and_broken_quote_fallback(
    monkeypatch, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Gang-1 Polars batched import produces exact 65,536-row batches & falls back cleanly."""
    monkeypatch.setattr("csv_editor.engine.importer._FAST_IMPORT_MIN_FREE_RAM", 1024)

    # 1. > 135,000 rows clean UTF-8 CSV -> Gang-1 Turbo-Import with exact BATCH_SIZE chunks
    clean_csv = tmp_csv_dir / "clean_turbo_140k.csv"
    clean_csv.write_text(
        "id;name;price\n"
        + "".join(f"{i};Müller_{i % 50};{i * 0.5:.2f}\n" for i in range(140_000)),
        encoding="utf-8",
    )
    with CsvEngine(temp_root=tmp_path / "t1", memory_mode="turbo", custom_budget_mb=512) as eng:
        snap = eng.load_csv(CsvImportConfig(path=clean_csv, delimiter=";", all_as_text=False))
        assert "Turbo" in snap.description
        assert snap.total_rows == 140_000
        assert eng.get_memory_status().disk_write_count == 0

        ipc_path = snap.columns[0].ipc_path
        assert ipc_path is not None
        reader = eng._temp_store.open_reader(ipc_path)
        assert reader.num_record_batches == 3
        assert reader.get_batch(0).num_rows == BATCH_SIZE
        assert reader.get_batch(1).num_rows == BATCH_SIZE
        assert reader.get_batch(2).num_rows == 140_000 - 2 * BATCH_SIZE

        tail = eng.fetch_page(139_998, 2, [c.col_id for c in snap.columns])
        assert tail[snap.columns[0].col_id] == [139_998, 139_999]

    # 2. Broken CSV (unescaped quotes mid-field + jagged rows) -> automatic fallback to Gang 2!
    broken_csv = tmp_csv_dir / "broken_quotes.csv"
    broken_csv.write_text(
        'id;note\n1;24" Monitor ohne Escaping\n2;Kurz\n3;Lang;EXTRA_COL\n',
        encoding="utf-8",
    )
    with CsvEngine(temp_root=tmp_path / "t2", memory_mode="turbo", custom_budget_mb=512) as eng:
        snap_fb = eng.load_csv(CsvImportConfig(path=broken_csv, delimiter=";", all_as_text=True))
        assert snap_fb.total_rows == 3
        assert eng.get_memory_status().disk_write_count == 0
        page_fb = eng.fetch_page(0, 3, [c.col_id for c in snap_fb.columns])
        assert page_fb[snap_fb.columns[1].col_id][0] == '24" Monitor ohne Escaping'
        assert len(snap_fb.columns) == 3


def test_main_window_memory_mode_switches_page_cache_and_label(qtbot) -> None:
    """Verify MainWindow memory mode menu updates PageCache capacity and status bar label."""
    win = MainWindow()
    qtbot.addWidget(win)
    try:
        win.apply_memory_mode("turbo", custom_budget_mb=4096, persist=False)
        assert win.table_model.max_cached_pages == 64
        assert "[Turbo]" in win.ram_label.text()
        assert win.action_mem_turbo.isChecked()

        win.apply_memory_mode("eco", persist=False)
        assert win.table_model.max_cached_pages == 8
        assert "[Eco]" in win.ram_label.text()
        assert win.action_mem_eco.isChecked()
    finally:
        win.close()
