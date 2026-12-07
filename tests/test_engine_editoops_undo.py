"""Phase 3 backend tests: EditOverlay, >100k sidecar promotion, editing ops, and Undo/Redo."""

from __future__ import annotations

from pathlib import Path

import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pytest

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.overlay import EditOverlay, promote_overlay_column
from csv_editor.engine.types import (
    BATCH_SIZE,
    INSERTED_ROW_BIT,
    OVERLAY_PROMOTION_THRESHOLD,
    CancelToken,
    CsvExportConfig,
    CsvImportConfig,
    OperationCancelledError,
)


def _write_small_csv(path: Path, rows: int = 10) -> Path:
    lines = ["id;name;note"]
    for i in range(rows):
        lines.append(f"{i};Row_{i};Note_{i}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_large_csv(path: Path, rows: int) -> Path:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("id;val\n")
        for i in range(rows):
            fh.write(f"{i};v{i}\n")
    return path


# ---------------------------------------------------------------------------
# EditOverlay Unit Tests
# ---------------------------------------------------------------------------


def test_edit_overlay_copy_on_write_and_immutability() -> None:
    ov0 = EditOverlay()
    ov1 = ov0.with_edits({"c0": {0: "a", 5: "b"}, "c1": {2: "x"}})
    ov2 = ov1.with_edits({"c0": {5: "B_NEW", 10: "c"}})

    # Original overlays remain completely untouched (CoW)
    assert len(ov0) == 0
    assert ov1.get_cell("c0", 5) == "b"
    assert ov1.get_cell("c0", 10) is None
    assert ov2.get_cell("c0", 5) == "B_NEW"
    assert ov2.get_cell("c0", 10) == "c"
    assert ov2.get_cell("c1", 2) == "x"
    assert ov2.total_edit_count() == 4

    # Unmodified column dict is shared by reference (zero unnecessary copy)
    assert ov1["c1"] is ov2["c1"]

    ov3 = ov2.without_columns(["c0"])
    assert "c0" not in ov3
    assert ov3.get_cell("c1", 2) == "x"
    assert ov2.get_cell("c0", 0) == "a"


def test_promote_overlay_column_exceeding_100k_materializes_sidecar(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    total_rows = OVERLAY_PROMOTION_THRESHOLD + 500  # 100,500 rows (> 100k threshold)
    csv_path = _write_large_csv(tmp_csv_dir / "big_promote.csv", total_rows)

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        base_ipc = snap0.columns[1].ipc_path
        val_col = snap0.columns[1]

        # Build an EditOverlay with 100,001 dirty physical-row cells (> 100,000)
        dirty_count = OVERLAY_PROMOTION_THRESHOLD + 1
        edits = {i: f"edited_{i}" for i in range(dirty_count)}
        ov = EditOverlay({val_col.col_id: edits})
        assert ov.columns_exceeding(OVERLAY_PROMOTION_THRESHOLD, snap0.physical_row_count) == [
            val_col.col_id
        ]

        new_col, new_ov = promote_overlay_column(
            col_ref=val_col,
            physical_row_count=snap0.physical_row_count,
            overlay=ov,
            temp_store=engine._temp_store,
        )

        # Sidecar written with new immutable path and fixed BATCH_SIZE batches
        assert new_col.ipc_path is not None
        assert new_col.ipc_path != base_ipc
        assert new_col.ipc_path.exists()
        assert new_ov.col_edit_count(val_col.col_id) == 0

        reader = engine._temp_store.open_reader(new_col.ipc_path)
        assert reader.num_record_batches == 2  # 65,536 + 34,964
        assert reader.get_batch(0).num_rows == BATCH_SIZE
        assert reader.get_batch(1).num_rows == total_rows - BATCH_SIZE
        assert reader.get_batch(0).column(0)[0].as_py() == "edited_0"
        assert reader.get_batch(1).column(0)[dirty_count - BATCH_SIZE - 1].as_py() == (
            f"edited_{dirty_count - 1}"
        )
        # Unedited tail row preserved from original IPC
        assert reader.get_batch(1).column(0)[-1].as_py() == f"v{total_rows - 1}"


# ---------------------------------------------------------------------------
# CsvEngine Editing, Fill Promotion, Paste, Row/Col Structural Ops & Undo/Redo
# ---------------------------------------------------------------------------


def test_fill_selection_over_100k_promotes_to_sidecar_and_undoes(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    total_rows = OVERLAY_PROMOTION_THRESHOLD + 200  # 100,200 rows
    csv_path = _write_large_csv(tmp_csv_dir / "fill_100k.csv", total_rows)

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        col0_id = snap0.columns[0].col_id
        col1_id = snap0.columns[1].col_id
        orig_ipc = snap0.columns[1].ipc_path

        progress_marks: list[int] = []
        snap1 = engine.fill_selection(
            row_slice=slice(0, OVERLAY_PROMOTION_THRESHOLD + 50),
            col_ids=[col1_id],
            value_or_formula="MASS_FILLED",
            cancel=CancelToken(),
            progress=lambda pct, _msg: progress_marks.append(pct),
        )

        # Must have promoted directly to a new sidecar .arrow and left overlay empty
        assert snap1.columns[1].ipc_path != orig_ipc
        assert snap1.columns[0].ipc_path == orig_ipc  # untouched column still points to base
        assert engine._get_overlay_for(snap1).col_edit_count(col1_id) == 0
        assert progress_marks[-1] == 100

        # Verify filled region and untouched tail
        head = engine.fetch_page(0, 5, [col0_id, col1_id])
        assert head[col1_id] == ["MASS_FILLED"] * 5
        boundary = engine.fetch_page(OVERLAY_PROMOTION_THRESHOLD + 48, 5, [col1_id])
        assert boundary[col1_id] == [
            "MASS_FILLED",
            "MASS_FILLED",
            f"v{OVERLAY_PROMOTION_THRESHOLD + 50}",
            f"v{OVERLAY_PROMOTION_THRESHOLD + 51}",
            f"v{OVERLAY_PROMOTION_THRESHOLD + 52}",
        ]

        # Undo in O(1) restores original values
        snap_undo = engine.undo()
        assert snap_undo.columns[1].ipc_path == orig_ipc
        assert engine.fetch_page(0, 3, [col1_id])[col1_id] == ["v0", "v1", "v2"]

        # Redo restores filled values
        engine.redo()
        assert engine.fetch_page(0, 3, [col1_id])[col1_id] == ["MASS_FILLED"] * 3


def test_fill_selection_cancellation(tmp_csv_dir: Path, tmp_path: Path) -> None:
    csv_path = _write_small_csv(tmp_csv_dir / "cancel_fill.csv", rows=20)
    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        token = CancelToken()
        token.cancel()
        with pytest.raises(OperationCancelledError):
            engine.fill_selection(
                slice(0, 10),
                [snap0.columns[1].col_id],
                "X",
                cancel=token,
            )
        assert engine.current_snapshot == snap0


def test_paste_tsv_block_multiline_calc_and_auto_grow(tmp_csv_dir: Path, tmp_path: Path) -> None:
    csv_path = _write_small_csv(tmp_csv_dir / "paste.csv", rows=3)
    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        c0, c1, c2 = (c.col_id for c in snap0.columns)

        # RFC-4180 TSV with quoted multi-line cell and 4 rows starting at row 1
        # -> overwrites rows 1, 2 and auto-inserts rows 3, 4 (total 5 rows)
        tsv = (
            '10\t"Line 1\nLine 2"\tAlpha\n'
            '11\t"Quote ""inside"""\tBeta\n'
            "12\tRow3\tGamma\n"
            "13\tRow4\tDelta\n"
        )
        snap1 = engine.paste_tsv_block(start_row=1, start_col_idx=0, tsv_text=tsv)

        assert snap1.total_rows == 5
        assert snap1.visible_rows == 5

        page = engine.fetch_page(0, 5)
        assert page[c0] == ["0", "10", "11", "12", "13"]
        assert page[c1] == ["Row_0", "Line 1\nLine 2", 'Quote "inside"', "Row3", "Row4"]
        assert page[c2] == ["Note_0", "Alpha", "Beta", "Gamma", "Delta"]

        # Verify newly grown rows use synthetic INSERTED_ROW_BIT physical IDs
        assert snap1.base_row_ids_path is not None
        reader = engine._temp_store.open_reader(snap1.base_row_ids_path)
        row_ids = reader.get_batch(0).column(0).to_pylist()
        assert row_ids[:3] == [0, 1, 2]
        assert all(pid >= INSERTED_ROW_BIT for pid in row_ids[3:])

        # Single Undo reverts BOTH cell overwrites AND auto-grown rows
        snap_undo = engine.undo()
        assert snap_undo.total_rows == 3
        assert engine.fetch_page(0, 3)[c1] == ["Row_0", "Row_1", "Row_2"]


def test_undo_redo_across_cell_edit_row_deletion_and_insert(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    csv_path = _write_small_csv(tmp_csv_dir / "undo_chain.csv", rows=6)
    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        c0, c1, _c2 = (c.col_id for c in snap0.columns)

        # Step 1: Edit visual row 4 (physical row 4)
        engine.set_cells([(4, c1, "STICKY_EDIT_R4")])
        assert engine.fetch_page(4, 1, [c1])[c1] == ["STICKY_EDIT_R4"]

        # Step 2: Delete visual rows 1..3 -> physical row 4 moves to visual row 2!
        snap2 = engine.delete_visual_rows([slice(1, 3)])
        assert snap2.total_rows == 4
        assert snap2.visible_rows == 4
        page2 = engine.fetch_page(0, 4, [c0, c1])
        assert page2[c0] == ["0", "3", "4", "5"]
        # Edit MUST stick to physical row 4 even though it is now visual row 2!
        assert page2[c1] == ["Row_0", "Row_3", "STICKY_EDIT_R4", "Row_5"]

        # Step 3: Insert 2 empty rows at visual row 1 and edit one of them
        snap3 = engine.insert_rows(visual_row=1, count=2)
        assert snap3.total_rows == 6
        engine.set_cells([(1, c1, "NEW_INSERTED")])
        page4 = engine.fetch_page(0, 6, [c0, c1])
        assert page4[c1] == ["Row_0", "NEW_INSERTED", None, "Row_3", "STICKY_EDIT_R4", "Row_5"]

        # Export current state and verify CSV content
        export_path = tmp_csv_dir / "exported.csv"
        engine.export_csv(
            CsvExportConfig(path=export_path, delimiter=";", line_terminator="\n")
        )
        exported_lines = export_path.read_text(encoding="utf-8").splitlines()
        assert exported_lines[0] == "id;name;note"
        assert exported_lines[2] == ";NEW_INSERTED;"
        assert exported_lines[5] == "4;STICKY_EDIT_R4;Note_4"

        # Undo all 4 steps back to original
        engine.undo()  # undo NEW_INSERTED edit
        assert engine.fetch_page(1, 1, [c1])[c1] == [None]
        engine.undo()  # undo insert_rows
        assert engine.current_snapshot.total_rows == 4
        engine.undo()  # undo delete_visual_rows
        assert engine.current_snapshot.total_rows == 6
        assert engine.fetch_page(4, 1, [c1])[c1] == ["STICKY_EDIT_R4"]
        engine.undo()  # undo STICKY_EDIT_R4
        assert engine.fetch_page(4, 1, [c1])[c1] == ["Row_4"]
        assert not engine.can_undo()

        # Redo all 4 steps forward again
        for _ in range(4):
            engine.redo()
        assert not engine.can_redo()
        assert engine.fetch_page(0, 6, [c1])[c1] == [
            "Row_0",
            "NEW_INSERTED",
            None,
            "Row_3",
            "STICKY_EDIT_R4",
            "Row_5",
        ]


def test_column_metadata_ops_rename_insert_delete(tmp_csv_dir: Path, tmp_path: Path) -> None:
    csv_path = _write_small_csv(tmp_csv_dir / "cols.csv", rows=4)
    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        c0, c1, c2 = (c.col_id for c in snap0.columns)

        # Rename keeps col_id stable
        snap1 = engine.rename_column(c1, "Full_Name")
        assert snap1.columns[1].col_id == c1
        assert snap1.columns[1].name == "Full_Name"

        # Insert empty column at index 1
        snap2 = engine.insert_column(1, "Inserted_Col")
        assert [c.name for c in snap2.columns] == ["id", "Inserted_Col", "Full_Name", "note"]
        new_cid = snap2.columns[1].col_id
        assert snap2.columns[1].ipc_path is None
        assert engine.fetch_page(0, 4, [new_cid])[new_cid] == [None, None, None, None]

        # Edit the newly inserted column
        engine.set_cells([(2, new_cid, "Hello")])
        assert engine.fetch_page(0, 4, [new_cid])[new_cid] == [None, None, "Hello", None]

        # Delete original note column and inserted column
        snap4 = engine.delete_columns([c2, new_cid])
        assert [c.col_id for c in snap4.columns] == [c0, c1]

        # Undo delete_columns restores both columns AND the edit in Inserted_Col
        snap_back = engine.undo()
        assert [c.name for c in snap_back.columns] == ["id", "Inserted_Col", "Full_Name", "note"]
        assert engine.fetch_page(2, 1, [new_cid])[new_cid] == ["Hello"]

        # Invalid column id raises KeyError
        with pytest.raises(KeyError):
            engine.rename_column("nonexistent_col", "X")


def test_delete_visual_rows_with_active_view_row_ids(tmp_csv_dir: Path, tmp_path: Path) -> None:
    """Deleting visual rows with active view_row_ids removes physical IDs from both."""
    csv_path = _write_small_csv(tmp_csv_dir / "filtered_del.csv", rows=6)
    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        c0 = snap0.columns[0].col_id

        # Simulate a filtered view showing only physical rows [1, 3, 5]
        view_path = engine._temp_store.next_path("view", ".arrow")
        schema = pa.schema([pa.field("row_id", pa.uint32())])
        out = pa.OSFile(str(view_path), "wb")
        try:
            w = pa_ipc.new_file(out, schema, options=pa_ipc.IpcWriteOptions(compression=None))
            batch = pa.RecordBatch.from_arrays(
                [pa.array([1, 3, 5], type=pa.uint32())], schema=schema
            )
            w.write_batch(batch)
            w.close()
        finally:
            out.close()

        from dataclasses import replace

        filtered_snap = replace(snap0, view_row_ids_path=view_path, visible_rows=3)
        engine._push_snapshot(filtered_snap)

        # Delete visual row 1 (which is physical row 3)
        snap_after = engine.delete_visual_rows([slice(1, 2)])
        assert snap_after.visible_rows == 2
        assert snap_after.total_rows == 5
        assert engine.fetch_page(0, 2, [c0])[c0] == ["1", "5"]

        # Export all rows (only_visible=False) must omit physical row 3
        exp_path = tmp_csv_dir / "all_rows.csv"
        engine.export_csv(
            CsvExportConfig(path=exp_path, delimiter=";", line_terminator="\n"),
            only_visible=False,
        )
        ids_exported = [
            line.split(";")[0] for line in exp_path.read_text(encoding="utf-8").splitlines()[1:]
        ]
        assert ids_exported == ["0", "1", "2", "4", "5"]
