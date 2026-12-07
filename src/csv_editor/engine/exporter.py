"""Streaming Arrow IPC + RowIndex + EditOverlay -> CSV exporter.

Streams rows in fixed `BATCH_SIZE` (65,536) blocks with bounded memory, supporting
`base_row_ids_path`, `view_row_ids_path` (`only_visible=True`), sparse `EditOverlay`
overrides, configurable CSV dialect/encoding/EOL, progress reporting, and cancellation.
"""

from __future__ import annotations

import csv
import os
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from csv_editor.engine.temp_store import TempStore
from csv_editor.engine.types import (
    BATCH_SIZE,
    INSERTED_ROW_BIT,
    CancelToken,
    ColumnRef,
    CsvExportConfig,
    ProgressCallback,
    TableSnapshot,
    noop_progress,
)

# Windows-safe CSV field size limit (C long is 32-bit on 64-bit Windows).
csv.field_size_limit(min(sys.maxsize, 2_147_483_647))

OverlayMapping = Mapping[str, Mapping[int, Any]]


def read_row_ids_slice(
    row_ids_path: Path,
    start: int,
    count: int,
    temp_store: TempStore,
) -> list[int]:
    """Read a slice `[start, start + count)` of UInt32 physical row IDs from an Arrow IPC file."""
    if count <= 0:
        return []

    reader = temp_store.open_reader(row_ids_path)
    num_batches = reader.num_record_batches
    if num_batches == 0:
        return []

    out: list[int] = []
    remaining = count
    pos = start

    # Fast O(1) batch indexing when file uses standard BATCH_SIZE chunks
    batch_idx = pos // BATCH_SIZE
    offset = pos % BATCH_SIZE

    if batch_idx < num_batches:
        batch0_rows = reader.get_batch(0).num_rows
        if num_batches == 1 or batch0_rows == BATCH_SIZE:
            cur_idx = batch_idx
            cur_off = offset
            while remaining > 0 and cur_idx < num_batches:
                batch = reader.get_batch(cur_idx)
                avail = batch.num_rows - cur_off
                if avail <= 0:
                    break
                take = min(remaining, avail)
                out.extend(batch.column(0).slice(cur_off, take).to_pylist())
                remaining -= take
                cur_idx += 1
                cur_off = 0
            return out

    # General fallback for arbitrary non-uniform batch sizes
    skipped = 0
    for idx in range(num_batches):
        batch = reader.get_batch(idx)
        n = batch.num_rows
        if skipped + n <= start:
            skipped += n
            continue
        cur_off = max(0, start - skipped)
        take = min(remaining, n - cur_off)
        out.extend(batch.column(0).slice(cur_off, take).to_pylist())
        remaining -= take
        skipped += n
        if remaining <= 0:
            break

    return out


def read_columns_for_physical_ids(
    columns: Sequence[ColumnRef],
    physical_row_ids: Sequence[int],
    temp_store: TempStore,
    overlay: OverlayMapping | None = None,
    *,
    use_cache: bool = True,
) -> dict[str, list[Any]]:
    """Read pure Python lists for `columns` at the given `physical_row_ids`.

    Never returns live PyArrow buffers or arrays. Supports:
    - Contiguous ranges (O(1) batch seek + slice)
    - Arbitrary scattered/sorted/filtered UInt32 physical row IDs
    - Synthetic inserted rows (`phys_id >= INSERTED_ROW_BIT`)
    - Columns with `ipc_path is None` (empty newly inserted columns)
    - Sparse `overlay` overrides (`overlay[col_id][phys_id]`)
    """
    n_rows = len(physical_row_ids)
    result: dict[str, list[Any]] = {}
    if not columns:
        return result
    if n_rows == 0:
        return {col.col_id: [] for col in columns}

    # Detect contiguous fast path (strictly consecutive physical IDs, none inserted)
    first_id = physical_row_ids[0]
    is_contiguous = (
        first_id < INSERTED_ROW_BIT
        and physical_row_ids[-1] == first_id + n_rows - 1
        and physical_row_ids[-1] < INSERTED_ROW_BIT
    )
    if is_contiguous and n_rows > 2:
        # Verify contiguity in O(n) only if non-range object; range is always contiguous
        if not isinstance(physical_row_ids, range):
            expected = first_id
            for pid in physical_row_ids:
                if pid != expected:
                    is_contiguous = False
                    break
                expected += 1

    # Group columns by their backing Arrow IPC file so each batch is read at most once per file
    by_path: dict[Path, list[ColumnRef]] = defaultdict(list)
    for col in columns:
        if col.ipc_path is None:
            result[col.col_id] = [None] * n_rows
        else:
            by_path[col.ipc_path].append(col)

    if is_contiguous:
        start_id = first_id
        for ipc_path, file_cols in by_path.items():
            reader = temp_store.open_reader(ipc_path)
            num_batches = reader.num_record_batches
            schema = reader.schema
            col_indices = [schema.get_field_index(c.physical_name) for c in file_cols]

            col_lists: list[list[Any]] = [[] for _ in file_cols]
            remaining = n_rows
            cur_batch_idx = start_id // BATCH_SIZE
            cur_offset = start_id % BATCH_SIZE

            while remaining > 0 and cur_batch_idx < num_batches:
                first_valid_idx = next((idx for idx in col_indices if idx >= 0), -1)
                if first_valid_idx < 0:
                    for local_i in range(len(file_cols)):
                        col_lists[local_i].extend([None] * remaining)
                    remaining = 0
                    break
                first_col = file_cols[
                    next(i for i, idx in enumerate(col_indices) if idx >= 0)
                ]
                first_arr = temp_store.get_column_batch(
                    ipc_path, cur_batch_idx, first_col.physical_name, use_cache=use_cache
                )
                avail = len(first_arr) - cur_offset
                if avail <= 0:
                    break
                take = min(remaining, avail)
                for local_i, (col, arrow_col_idx) in enumerate(
                    zip(file_cols, col_indices, strict=True)
                ):
                    if arrow_col_idx < 0:
                        col_lists[local_i].extend([None] * take)
                    else:
                        col_arr = (
                            first_arr
                            if col is first_col
                            else temp_store.get_column_batch(
                                ipc_path, cur_batch_idx, col.physical_name, use_cache=use_cache
                            )
                        )
                        col_lists[local_i].extend(
                            col_arr.slice(cur_offset, take).to_pylist()
                        )
                remaining -= take
                cur_batch_idx += 1
                cur_offset = 0

            # Pad with None if physical_row_ids extended past file end
            if remaining > 0:
                for local_i in range(len(file_cols)):
                    col_lists[local_i].extend([None] * remaining)

            for col, values in zip(file_cols, col_lists, strict=True):
                result[col.col_id] = values
    else:
        # General path: group output positions by batch_idx
        batch_groups: dict[int, tuple[list[int], list[int]]] = {}
        for out_pos, pid in enumerate(physical_row_ids):
            if pid >= INSERTED_ROW_BIT:
                continue
            b_idx = pid // BATCH_SIZE
            b_off = pid % BATCH_SIZE
            group = batch_groups.get(b_idx)
            if group is None:
                batch_groups[b_idx] = ([out_pos], [b_off])
            else:
                group[0].append(out_pos)
                group[1].append(b_off)

        for ipc_path, file_cols in by_path.items():
            reader = temp_store.open_reader(ipc_path)
            num_batches = reader.num_record_batches
            schema = reader.schema
            col_indices = [schema.get_field_index(c.physical_name) for c in file_cols]

            col_buffers: list[list[Any]] = [[None] * n_rows for _ in file_cols]

            for b_idx, (out_positions, local_offsets) in batch_groups.items():
                if b_idx >= num_batches:
                    continue
                valid_pairs = [
                    (local_i, col)
                    for local_i, (col, arrow_col_idx) in enumerate(
                        zip(file_cols, col_indices, strict=True)
                    )
                    if arrow_col_idx >= 0
                ]
                if not valid_pairs:
                    continue
                cached_arrays = [
                    (
                        local_i,
                        temp_store.get_column_batch(
                            ipc_path, b_idx, col.physical_name, use_cache=use_cache
                        ),
                    )
                    for local_i, col in valid_pairs
                ]
                batch_len = len(cached_arrays[0][1])
                # Clamp/filter valid offsets within this batch
                if all(0 <= off < batch_len for off in local_offsets):
                    idx_arr = pa.array(local_offsets, type=pa.int32())
                    for local_i, col_arr in cached_arrays:
                        vals = pc.take(col_arr, idx_arr).to_pylist()
                        buf = col_buffers[local_i]
                        for pos, val in zip(out_positions, vals, strict=True):
                            buf[pos] = val
                else:
                    valid_pos: list[int] = []
                    valid_off: list[int] = []
                    for pos, off in zip(out_positions, local_offsets, strict=True):
                        if 0 <= off < batch_len:
                            valid_pos.append(pos)
                            valid_off.append(off)
                    if valid_off:
                        idx_arr = pa.array(valid_off, type=pa.int32())
                        for local_i, col_arr in cached_arrays:
                            vals = pc.take(col_arr, idx_arr).to_pylist()
                            buf = col_buffers[local_i]
                            for pos, val in zip(valid_pos, vals, strict=True):
                                buf[pos] = val

            for col, values in zip(file_cols, col_buffers, strict=True):
                result[col.col_id] = values

    # Apply sparse EditOverlay overrides keyed by physical_row_id
    if overlay:
        for col in columns:
            col_edits = overlay.get(col.col_id)
            if not col_edits:
                continue
            buf = result[col.col_id]
            for out_pos, pid in enumerate(physical_row_ids):
                if pid in col_edits:
                    buf[out_pos] = col_edits[pid]

    return result


def _format_csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _atomic_replace_with_retry(
    src: Path,
    dst: Path,
    *,
    retries: int = 5,
    base_delay_s: float = 0.05,
) -> None:
    """Replace `dst` with `src` atomically, retrying transient Windows `PermissionError`s."""
    last_exc: PermissionError | None = None
    for attempt in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(base_delay_s * (attempt + 1))

    raise PermissionError(
        f"Zieldatei '{dst.name}' konnte nicht überschrieben werden "
        "(möglicherweise in einem anderen Programm wie Excel geöffnet oder schreibgeschützt): "
        f"{last_exc}"
    ) from last_exc


def export_snapshot_to_csv(
    snapshot: TableSnapshot,
    cfg: CsvExportConfig,
    temp_store: TempStore,
    only_visible: bool = False,
    overlay: OverlayMapping | None = None,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
    batch_size: int = BATCH_SIZE,
) -> None:
    """Stream `snapshot` to a CSV file in `batch_size`-row blocks with bounded memory."""
    if batch_size <= 0:
        raise ValueError(f"batch_size must be > 0, got {batch_size}")

    out_path = Path(cfg.path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.parent / f".{out_path.name}.{os.getpid()}.{uuid.uuid4().hex[:10]}.part"

    use_view_order = only_visible or (
        bool(snapshot.active_sorts)
        and not snapshot.active_filters
        and snapshot.view_row_ids_path is not None
        and snapshot.visible_rows == snapshot.total_rows
    )
    if use_view_order:
        row_ids_path = (
            snapshot.view_row_ids_path
            if snapshot.view_row_ids_path is not None
            else snapshot.base_row_ids_path
        )
        total_rows = snapshot.visible_rows
    else:
        row_ids_path = snapshot.base_row_ids_path
        total_rows = snapshot.total_rows

    columns = snapshot.columns
    col_ids = [c.col_id for c in columns]

    progress(0, f"Exportiere nach {out_path.name}...")

    try:
        with open(
            tmp_path,
            mode="w",
            encoding=cfg.encoding,
            errors="replace",
            newline="",
        ) as fh:
            if cfg.quote_char:
                writer = csv.writer(
                    fh,
                    delimiter=cfg.delimiter,
                    quotechar=cfg.quote_char,
                    quoting=csv.QUOTE_MINIMAL,
                    lineterminator=cfg.line_terminator,
                )
            else:
                writer = csv.writer(
                    fh,
                    delimiter=cfg.delimiter,
                    quoting=csv.QUOTE_NONE,
                    escapechar="\\",
                    lineterminator=cfg.line_terminator,
                )

            if cfg.include_header:
                writer.writerow([col.name for col in columns])

            written_rows = 0
            while written_rows < total_rows:
                if cancel is not None:
                    cancel.raise_if_cancelled()

                chunk_len = min(batch_size, total_rows - written_rows)
                if row_ids_path is not None:
                    phys_ids: Sequence[int] = read_row_ids_slice(
                        row_ids_path,
                        written_rows,
                        chunk_len,
                        temp_store,
                    )
                else:
                    phys_ids = range(written_rows, written_rows + chunk_len)

                col_data = read_columns_for_physical_ids(
                    columns,
                    phys_ids,
                    temp_store,
                    overlay=overlay,
                    use_cache=False,
                )
                ordered_cols = [col_data[cid] for cid in col_ids]
                actual_chunk = len(phys_ids)

                if ordered_cols:
                    rows_iter = (
                        [_format_csv_cell(col_vals[i]) for col_vals in ordered_cols]
                        for i in range(actual_chunk)
                    )
                    writer.writerows(rows_iter)
                else:
                    writer.writerows([] for _ in range(actual_chunk))

                written_rows += actual_chunk
                pct = (
                    min(99, int((written_rows * 100) // total_rows))
                    if total_rows > 0
                    else 99
                )
                progress(pct, f"Exportiere ({written_rows:,} / {total_rows:,} Zeilen)...")

                if actual_chunk == 0:
                    break

            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

        if cancel is not None:
            cancel.raise_if_cancelled()
        _atomic_replace_with_retry(tmp_path, out_path)
        progress(100, f"Export abgeschlossen ({total_rows:,} Zeilen).")
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
