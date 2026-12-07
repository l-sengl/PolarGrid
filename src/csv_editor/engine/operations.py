"""Out-of-core streaming table operations: filtering, sorting, search/replace, and stats.

All operations adhere strictly to the 8 GB RAM budget:
- Projection pushdown: only referenced columns are read from Arrow IPC files.
- Streaming in fixed `BATCH_SIZE = 65_536` row chunks with cooperative cancellation.
- No PySide6 / Qt imports permitted in this module.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import numpy as np
import polars as pl
import pyarrow as pa
import pyarrow.compute as pc

from csv_editor.engine.dates import build_parse_datetime_expr, detect_date_sort_mode
from csv_editor.engine.exporter import read_columns_for_physical_ids, read_row_ids_slice
from csv_editor.engine.numbers import build_parse_float_expr, parse_int_scalar
from csv_editor.engine.overlay import EditOverlay
from csv_editor.engine.temp_store import TempStore
from csv_editor.engine.types import (
    BATCH_SIZE,
    INSERTED_ROW_BIT,
    CancelToken,
    ColumnRef,
    FilterCondition,
    ProgressCallback,
    SelectionStats,
    SortSpec,
    TableSnapshot,
    TextTransformMode,
    noop_progress,
)

_ROW_ID_SCHEMA = pa.schema([pa.field("row_id", pa.uint32())])


# ---------------------------------------------------------------------------
# Internal Helpers: Row-ID Streaming, Polars Series & Numeric Parsing
# ---------------------------------------------------------------------------


def _iter_row_id_chunks(
    row_ids_path: Path | None,
    total_rows: int,
    temp_store: TempStore,
) -> Iterator[np.ndarray]:
    if total_rows <= 0:
        return
    if row_ids_path is None:
        pos = 0
        while pos < total_rows:
            end = min(total_rows, pos + BATCH_SIZE)
            yield np.arange(pos, end, dtype=np.uint32)
            pos = end
        return

    reader = temp_store.open_reader(row_ids_path)
    for b_idx in range(reader.num_record_batches):
        col = reader.get_batch(b_idx).column(0)
        arr = col.to_numpy(zero_copy_only=False)
        if arr.dtype != np.uint32:
            arr = arr.astype(np.uint32, copy=False)
        yield arr


def _write_row_id_chunks(
    chunks: Iterable[np.ndarray],
    temp_store: TempStore,
    prefix: str = "view_row_ids",
    cancel: CancelToken | None = None,
) -> tuple[Path, int]:
    """Stream `UInt32` row-ID chunks into a new Arrow IPC store entry with `BATCH_SIZE` batches."""
    out_path = temp_store.next_path(prefix=prefix, suffix=".arrow")
    total_written = 0
    with temp_store.create_writer(out_path, _ROW_ID_SCHEMA) as writer:
        pending: list[np.ndarray] = []
        pending_len = 0

        for chunk in chunks:
            if cancel is not None:
                cancel.raise_if_cancelled()
            if chunk.size == 0:
                continue
            arr = chunk if chunk.dtype == np.uint32 else chunk.astype(np.uint32, copy=False)
            offset = 0
            while offset < arr.size:
                need = BATCH_SIZE - pending_len
                take = min(need, arr.size - offset)
                pending.append(arr[offset : offset + take])
                pending_len += take
                offset += take
                if pending_len == BATCH_SIZE:
                    merged = pending[0] if len(pending) == 1 else np.concatenate(pending)
                    writer.write_batch(
                        pa.RecordBatch.from_arrays(
                            [pa.array(merged, type=pa.uint32())],
                            schema=_ROW_ID_SCHEMA,
                        )
                    )
                    total_written += BATCH_SIZE
                    pending.clear()
                    pending_len = 0

        if pending_len > 0:
            merged = pending[0] if len(pending) == 1 else np.concatenate(pending)
            writer.write_batch(
                pa.RecordBatch.from_arrays(
                    [pa.array(merged, type=pa.uint32())],
                    schema=_ROW_ID_SCHEMA,
                )
            )
            total_written += pending_len
    return out_path, total_written


def _make_polars_series(name: str, values: list[Any], dtype: pl.DataType) -> pl.Series:
    """Build a Polars Series safely even if `EditOverlay` introduced mixed Python types."""
    if not values:
        return pl.Series(name=name, values=[], dtype=dtype)
    try:
        return pl.Series(name=name, values=values, dtype=dtype, strict=True)
    except Exception:  # noqa: BLE001
        # Mixed types (e.g. string edited into an Int64 column): fall back losslessly to pl.String
        str_vals = [
            None if v is None else (v if isinstance(v, str) else str(v))
            for v in values
        ]
        return pl.Series(name=name, values=str_vals, dtype=pl.String)


def _try_parse_float(value: Any) -> float | None:
    """Parse a Python scalar or numeric-looking string (including German comma decimal)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            f = float(s)
            return f if math.isfinite(f) else None
        except ValueError:
            pass
        # Handle German decimal comma ("12,50") and optional thousands dot ("1.234,56")
        if "," in s:
            if "." in s and s.rfind(",") > s.rfind("."):
                candidate = s.replace(".", "").replace(",", ".")
            elif "." not in s and s.count(",") == 1:
                candidate = s.replace(",", ".")
            else:
                return None
            try:
                f = float(candidate)
                return f if math.isfinite(f) else None
            except ValueError:
                return None
    return None


def _numeric_expr(col_name: str, dtype: pl.DataType) -> pl.Expr:
    """Produce a Float64 Polars expression for numeric comparisons, tolerating German decimals."""
    col = pl.col(col_name)
    if dtype in (pl.Int64, pl.Float64):
        return col.cast(pl.Float64, strict=False)
    return build_parse_float_expr(col)


def _build_filter_expr(cond: FilterCondition, dtype: pl.DataType) -> pl.Expr:
    """Translate a `FilterCondition` into a vectorized Polars boolean expression."""
    col = pl.col(cond.col_id)
    as_str = col.cast(pl.String, strict=False)
    op = cond.op

    if op == "is_empty":
        return col.is_null() | (as_str.str.strip_chars() == "")
    if op == "not_empty":
        return col.is_not_null() & (as_str.str.strip_chars() != "")

    if op in ("in_set", "not_in_set"):
        raw_vals = (
            cond.value
            if isinstance(cond.value, (list, tuple, set, frozenset))
            else [cond.value]
        )
        allowed: list[str] = []
        include_empty = False
        for v in raw_vals:
            if v is None or v == "":
                include_empty = True
            else:
                allowed.append(str(v))
        expr = pl.lit(False)
        if allowed:
            if cond.case_sensitive:
                expr = expr | as_str.is_in(allowed).fill_null(False)
            else:
                lower_allowed = [s.lower() for s in allowed]
                expr = expr | as_str.str.to_lowercase().is_in(lower_allowed).fill_null(False)
        if include_empty:
            expr = expr | col.is_null() | (as_str == "")
        return (~expr) if op == "not_in_set" else expr

    if op in ("gt", "gte", "lt", "lte", "between"):
        num_col = _numeric_expr(cond.col_id, dtype)
        v1 = _try_parse_float(cond.value)
        if v1 is None:
            return pl.lit(False)
        if op == "gt":
            return (num_col > v1).fill_null(False)
        if op == "gte":
            return (num_col >= v1).fill_null(False)
        if op == "lt":
            return (num_col < v1).fill_null(False)
        if op == "lte":
            return (num_col <= v1).fill_null(False)
        v2 = _try_parse_float(cond.value2)
        if v2 is None:
            return pl.lit(False)
        lo, hi = (v1, v2) if v1 <= v2 else (v2, v1)
        return ((num_col >= lo) & (num_col <= hi)).fill_null(False)

    needle = "" if cond.value is None else str(cond.value)
    if op == "regex":
        pattern = needle if cond.case_sensitive else f"(?i){needle}"
        return as_str.str.contains(pattern, literal=False).fill_null(False)

    if cond.case_sensitive:
        haystack = as_str.fill_null("")
        cmp_needle = needle
    else:
        haystack = as_str.fill_null("").str.to_lowercase()
        cmp_needle = needle.lower()

    if op == "contains":
        return haystack.str.contains(cmp_needle, literal=True)
    if op == "not_contains":
        return ~haystack.str.contains(cmp_needle, literal=True)
    if op == "equals":
        # If numeric column and needle parses as number, compare without Float64 precision loss
        if dtype == pl.Int64:
            iv = parse_int_scalar(cond.value)
            if iv is not None:
                return (col == iv).fill_null(False)
        if dtype in (pl.Int64, pl.Float64):
            num_val = _try_parse_float(cond.value)
            if num_val is not None:
                return (col.cast(pl.Float64, strict=False) == num_val).fill_null(False)
        return haystack == cmp_needle
    if op == "not_equals":
        if dtype == pl.Int64:
            iv = parse_int_scalar(cond.value)
            if iv is not None:
                return (col != iv).fill_null(True)
        if dtype in (pl.Int64, pl.Float64):
            num_val = _try_parse_float(cond.value)
            if num_val is not None:
                return (col.cast(pl.Float64, strict=False) != num_val).fill_null(True)
        return haystack != cmp_needle
    if op == "starts_with":
        return haystack.str.starts_with(cmp_needle)
    if op == "ends_with":
        return haystack.str.ends_with(cmp_needle)

    raise ValueError(f"Unsupported filter operator: {op!r}")


# ---------------------------------------------------------------------------
# 1. apply_filters_and_sort
# ---------------------------------------------------------------------------


def apply_filters_and_sort_op(
    snapshot: TableSnapshot,
    filters: list[FilterCondition],
    sorts: list[SortSpec],
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> TableSnapshot:
    """Filter and/or sort `snapshot` into a compact `UInt32` `view_row_ids_XXXX.arrow`."""
    col_map = {c.col_id: c for c in snapshot.columns}
    for f in filters:
        if f.col_id not in col_map:
            raise KeyError(f"Unknown filter column id: {f.col_id!r}")
    for s in sorts:
        if s.col_id not in col_map:
            raise KeyError(f"Unknown sort column id: {s.col_id!r}")

    if not filters and not sorts:
        progress(100, "Filter und Sortierung zurückgesetzt.")
        return replace(
            snapshot,
            description="Filter/Sortierung zurücksetzen",
            view_row_ids_path=None,
            visible_rows=snapshot.total_rows,
            active_filters=(),
            active_sorts=(),
        )

    # Strict projection pushdown: only read columns referenced by filters or sorts
    ref_col_ids: list[str] = []
    seen_cols: set[str] = set()
    for cid in [f.col_id for f in filters] + [s.col_id for s in sorts]:
        if cid not in seen_cols:
            seen_cols.add(cid)
            ref_col_ids.append(cid)
    ref_cols = tuple(col_map[cid] for cid in ref_col_ids)

    sort_col_ids: list[str] = []
    seen_sort: set[str] = set()
    for s in sorts:
        if s.col_id not in seen_sort:
            seen_sort.add(s.col_id)
            sort_col_ids.append(s.col_id)

    total_rows = snapshot.total_rows
    progress(0, "Wende Filter & Sortierung an...")

    if not sorts:
        # Pure filter path: stream surviving UInt32 IDs straight to disk (O(1) RAM)
        def _filtered_id_chunks() -> Iterator[np.ndarray]:
            processed = 0
            for chunk in _iter_row_id_chunks(snapshot.base_row_ids_path, total_rows, temp_store):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                n = int(chunk.size)
                phys_list = chunk.tolist()
                col_data = read_columns_for_physical_ids(
                    ref_cols, phys_list, temp_store, overlay=overlay
                )
                series_list = [pl.Series("__row_id__", chunk, dtype=pl.UInt32)]
                for col in ref_cols:
                    series_list.append(
                        _make_polars_series(col.col_id, col_data[col.col_id], col.dtype)
                    )
                df = pl.DataFrame(series_list)

                mask_expr = pl.lit(True)
                for cond in filters:
                    mask_expr = mask_expr & _build_filter_expr(cond, df.schema[cond.col_id])
                filtered_ids = df.filter(mask_expr)["__row_id__"].to_numpy()
                if filtered_ids.size > 0:
                    yield filtered_ids.astype(np.uint32, copy=False)

                processed += n
                pct = min(99, int((processed * 100) // max(total_rows, 1)))
                progress(pct, f"Filtere ({processed:,} / {total_rows:,} Zeilen)...")

        view_path, visible_count = _write_row_id_chunks(
            _filtered_id_chunks(),
            temp_store=temp_store,
            prefix="view_row_ids",
            cancel=cancel,
        )
    else:
        # Sort (with optional filter): collect ONLY __row_id__ + sort key columns
        key_frames: list[pl.DataFrame] = []
        processed = 0
        for chunk in _iter_row_id_chunks(snapshot.base_row_ids_path, total_rows, temp_store):
            if cancel is not None:
                cancel.raise_if_cancelled()
            n = int(chunk.size)
            phys_list = chunk.tolist()
            col_data = read_columns_for_physical_ids(
                ref_cols, phys_list, temp_store, overlay=overlay
            )
            series_list = [pl.Series("__row_id__", chunk, dtype=pl.UInt32)]
            for col in ref_cols:
                series_list.append(_make_polars_series(col.col_id, col_data[col.col_id], col.dtype))
            df = pl.DataFrame(series_list)

            if filters:
                mask_expr = pl.lit(True)
                for cond in filters:
                    mask_expr = mask_expr & _build_filter_expr(cond, df.schema[cond.col_id])
                df = df.filter(mask_expr)

            if df.height > 0:
                key_frames.append(df.select(["__row_id__", *sort_col_ids]))

            processed += n
            pct = min(70, int((processed * 70) // max(total_rows, 1)))
            progress(pct, f"Lese Sortierschlüssel ({processed:,} / {total_rows:,} Zeilen)...")

        if cancel is not None:
            cancel.raise_if_cancelled()

        if key_frames:
            progress(75, "Sortiere Schlüsselspalten...")
            # Normalize schema if overlay mixed types across batches
            target_schema: dict[str, pl.DataType] = {"__row_id__": pl.UInt32()}
            for cid in sort_col_ids:
                dtypes = {f.schema[cid] for f in key_frames}
                target_schema[cid] = pl.String() if len(dtypes) > 1 else next(iter(dtypes))

            aligned_frames = [
                f.cast(target_schema, strict=False) if dict(f.schema) != target_schema else f
                for f in key_frames
            ]
            combined = pl.concat(aligned_frames, rechunk=False)
            del key_frames, aligned_frames

            # Treat empty strings as null for sorting so empty cells consistently sort last
            sort_exprs: list[pl.Expr] = []
            descending_flags: list[bool] = []
            nulls_last_flags: list[bool] = []
            for spec in sorts:
                col_dtype = combined.schema[spec.col_id]
                orig_dtype = col_map[spec.col_id].dtype
                if orig_dtype in (pl.Int64, pl.Float64):
                    if col_dtype in (pl.Int64, pl.Float64):
                        sort_exprs.append(pl.col(spec.col_id))
                    else:
                        # Preserve numeric sort even if EditOverlay introduced a text cell
                        sort_exprs.append(_numeric_expr(spec.col_id, col_dtype))
                elif col_dtype == pl.String:
                    col_series = combined.get_column(spec.col_id)
                    sample_vals = (
                        col_series.drop_nulls()
                        .filter(col_series.drop_nulls().str.strip_chars() != "")
                        .head(200)
                        .to_list()
                    )
                    date_sort_mode = detect_date_sort_mode(sample_vals)
                    if date_sort_mode is not None:
                        sort_exprs.append(
                            build_parse_datetime_expr(spec.col_id, date_sort_mode).dt.epoch("us")
                        )
                    else:
                        sort_exprs.append(
                            pl.when(pl.col(spec.col_id) == "")
                            .then(None)
                            .otherwise(pl.col(spec.col_id))
                        )
                else:
                    sort_exprs.append(pl.col(spec.col_id))
                descending_flags.append(spec.descending)
                nulls_last_flags.append(spec.nulls_last)

            sorted_ids = combined.sort(
                by=sort_exprs,
                descending=descending_flags,
                nulls_last=nulls_last_flags,
                maintain_order=True,
            )["__row_id__"].to_numpy()
            del combined

            progress(90, "Schreibe sortierten Zeilenindex...")

            def _sorted_chunks() -> Iterator[np.ndarray]:
                total_sorted = int(sorted_ids.size)
                for off in range(0, total_sorted, BATCH_SIZE):
                    yield sorted_ids[off : off + BATCH_SIZE].astype(np.uint32, copy=False)

            view_path, visible_count = _write_row_id_chunks(
                _sorted_chunks(),
                temp_store=temp_store,
                prefix="view_row_ids",
                cancel=cancel,
            )
        else:
            view_path, visible_count = _write_row_id_chunks(
                [],
                temp_store=temp_store,
                prefix="view_row_ids",
                cancel=cancel,
            )

    parts: list[str] = []
    if filters:
        parts.append(f"Filter ({len(filters)})")
    if sorts:
        parts.append(f"Sortierung ({len(sorts)})")
    desc = " & ".join(parts) if parts else "Ansicht aktualisieren"
    progress(100, f"{desc}: {visible_count:,} Zeilen sichtbar.")

    return replace(
        snapshot,
        description=desc,
        view_row_ids_path=view_path,
        visible_rows=visible_count,
        active_filters=tuple(filters),
        active_sorts=tuple(sorts),
    )


# ---------------------------------------------------------------------------
# 2. distinct_column_sample
# ---------------------------------------------------------------------------


def distinct_column_sample_op(
    snapshot: TableSnapshot,
    col_id: str,
    limit: int,
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
    cascade: bool = True,
) -> tuple[list[str], bool]:
    """Collect up to `limit` distinct display strings for `col_id`.

    When `cascade=True` and active filters exist on *other* columns, only rows
    matching those other-column filters are sampled (excluding any filter on
    `col_id` itself so users can re-enable unchecked values in the same column).
    """
    col_map = {c.col_id: c for c in snapshot.columns}
    if col_id not in col_map:
        raise KeyError(f"Unknown column id: {col_id!r}")
    col_ref = col_map[col_id]
    if limit <= 0 or snapshot.total_rows <= 0:
        progress(100, "Fertig.")
        return [], False

    distinct_vals: set[str] = set()
    has_more = False

    def _add_val(val: Any) -> bool:
        nonlocal has_more
        s = "" if val is None else (val if isinstance(val, str) else str(val))
        if s not in distinct_vals:
            if len(distinct_vals) >= limit:
                has_more = True
                return True
            distinct_vals.add(s)
        return False

    other_filters = (
        [f for f in snapshot.active_filters if f.col_id != col_id and f.col_id in col_map]
        if cascade
        else []
    )
    has_self_filter = any(f.col_id == col_id for f in snapshot.active_filters)

    progress(0, f"Lese eindeutige Werte für '{col_ref.name}'...")

    # Case 1: Cascading without a filter on `col_id` itself -> view_row_ids already has exact rows!
    if other_filters and not has_self_filter:
        vis_rows = snapshot.visible_rows
        if vis_rows > 0:
            row_ids_path = (
                snapshot.view_row_ids_path
                if snapshot.view_row_ids_path is not None
                else snapshot.base_row_ids_path
            )
            processed = 0
            for chunk in _iter_row_id_chunks(row_ids_path, vis_rows, temp_store):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                col_data = read_columns_for_physical_ids(
                    (col_ref,), chunk.tolist(), temp_store, overlay=overlay
                )
                for val in col_data[col_id]:
                    if _add_val(val):
                        break
                if has_more:
                    break
                processed += int(chunk.size)
                pct = min(99, int((processed * 100) // max(vis_rows, 1)))
                progress(pct, f"Lese Werte für '{col_ref.name}' ({pct} %)...")

    # Case 2: Cascading WITH an active filter on `col_id` -> evaluate `other_filters` in 65k batches
    elif other_filters and has_self_filter:
        needed_ids: list[str] = [col_id]
        for cond in other_filters:
            if cond.col_id not in needed_ids:
                needed_ids.append(cond.col_id)
        ref_cols = tuple(col_map[cid] for cid in needed_ids)
        total_rows = snapshot.total_rows
        processed = 0
        for chunk in _iter_row_id_chunks(snapshot.base_row_ids_path, total_rows, temp_store):
            if cancel is not None:
                cancel.raise_if_cancelled()
            col_data = read_columns_for_physical_ids(
                ref_cols, chunk.tolist(), temp_store, overlay=overlay
            )
            series_list = [
                _make_polars_series(c.col_id, col_data[c.col_id], c.dtype) for c in ref_cols
            ]
            df = pl.DataFrame(series_list)
            mask_expr = pl.lit(True)
            for cond in other_filters:
                mask_expr = mask_expr & _build_filter_expr(cond, df.schema[cond.col_id])
            matched_series = df.filter(mask_expr)[col_id]
            for val in matched_series.unique().to_list():
                if _add_val(val):
                    break
            if has_more:
                break
            processed += int(chunk.size)
            pct = min(99, int((processed * 100) // max(total_rows, 1)))
            progress(pct, f"Lese Werte für '{col_ref.name}' ({pct} %)...")

    # Case 3: No other-column filters -> fast vectorized C++ path when base_row_ids is implicit
    elif (
        snapshot.base_row_ids_path is None
        and col_ref.ipc_path is not None
        and not overlay.get(col_id)
    ):
        reader = temp_store.open_reader(col_ref.ipc_path)
        arrow_idx = reader.schema.get_field_index(col_ref.physical_name)
        num_batches = reader.num_record_batches
        if arrow_idx >= 0:
            for b_idx in range(num_batches):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                arr = temp_store.get_column_batch(col_ref.ipc_path, b_idx, col_ref.physical_name)
                if arr.null_count > 0 and _add_val(None):
                    break
                for val in pc.unique(arr).to_pylist():
                    if _add_val(val):
                        break
                if has_more:
                    break
                pct = min(99, int(((b_idx + 1) * 100) // max(num_batches, 1)))
                progress(pct, f"Lese Werte für '{col_ref.name}' ({pct} %)...")
        else:
            _add_val(None)
    else:
        total_rows = snapshot.total_rows
        processed = 0
        for chunk in _iter_row_id_chunks(snapshot.base_row_ids_path, total_rows, temp_store):
            if cancel is not None:
                cancel.raise_if_cancelled()
            col_data = read_columns_for_physical_ids(
                (col_ref,), chunk.tolist(), temp_store, overlay=overlay
            )
            for val in col_data[col_id]:
                if _add_val(val):
                    break
            if has_more:
                break
            processed += int(chunk.size)
            pct = min(99, int((processed * 100) // max(total_rows, 1)))
            progress(pct, f"Lese Werte für '{col_ref.name}' ({pct} %)...")

    progress(100, f"{len(distinct_vals):,} eindeutige Werte geladen.")
    return sorted(distinct_vals), has_more


# ---------------------------------------------------------------------------
# 3. find_next & replace_all
# ---------------------------------------------------------------------------


def find_next_op(
    snapshot: TableSnapshot,
    query: str,
    start_row: int,
    start_col: int,
    col_ids: list[str] | None,
    regex: bool,
    case_sensitive: bool,
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
) -> tuple[int, str] | None:
    """Batch-based search starting at `(start_row, start_col)` with wrap-around."""
    if not query or snapshot.visible_rows <= 0 or not snapshot.columns:
        return None

    if col_ids is None:
        target_cols = [(idx, c) for idx, c in enumerate(snapshot.columns)]
    else:
        wanted = set(col_ids)
        target_cols = [(idx, c) for idx, c in enumerate(snapshot.columns) if c.col_id in wanted]
    if not target_cols:
        return None

    pattern = re.compile(query, 0 if case_sensitive else re.IGNORECASE) if regex else None
    needle = query if case_sensitive else query.lower()

    def _matches(val: Any) -> bool:
        if val is None:
            return False
        text = val if isinstance(val, str) else str(val)
        if pattern is not None:
            return pattern.search(text) is not None
        return (needle in text) if case_sensitive else (needle in text.lower())

    n_vis = snapshot.visible_rows
    s_row = max(0, min(start_row, n_vis - 1))
    s_col = max(0, start_col)

    row_ids_path = (
        snapshot.view_row_ids_path
        if snapshot.view_row_ids_path is not None
        else snapshot.base_row_ids_path
    )
    col_refs = tuple(c for _, c in target_cols)

    def _scan_range(r_start: int, r_end: int, first_row_min_col: int) -> tuple[int, str] | None:
        pos = r_start
        while pos < r_end:
            if cancel is not None:
                cancel.raise_if_cancelled()
            take = min(BATCH_SIZE, r_end - pos)
            if row_ids_path is not None:
                phys_ids: Sequence[int] = read_row_ids_slice(row_ids_path, pos, take, temp_store)
            else:
                phys_ids = range(pos, pos + take)

            col_data = read_columns_for_physical_ids(
                col_refs, phys_ids, temp_store, overlay=overlay
            )
            actual = len(phys_ids)
            for local_r in range(actual):
                vis_r = pos + local_r
                min_c = first_row_min_col if vis_r == r_start else 0
                for col_idx, col_ref in target_cols:
                    if col_idx < min_c:
                        continue
                    if _matches(col_data[col_ref.col_id][local_r]):
                        return (vis_r, col_ref.col_id)
            pos += take
        return None

    # Pass 1: from (s_row, s_col) to EOF
    hit = _scan_range(s_row, n_vis, s_col)
    if hit is not None:
        return hit

    # Pass 2 (wrap-around): from row 0 up to s_row (inclusive, up to s_col)
    if s_row > 0:
        hit = _scan_range(0, s_row, 0)
        if hit is not None:
            return hit

    # Check earlier columns on s_row itself
    if s_col > 0:
        if row_ids_path is not None:
            phys_ids = read_row_ids_slice(row_ids_path, s_row, 1, temp_store)
        else:
            phys_ids = [s_row]
        col_data = read_columns_for_physical_ids(col_refs, phys_ids, temp_store, overlay=overlay)
        for col_idx, col_ref in target_cols:
            if col_idx >= s_col:
                break
            if _matches(col_data[col_ref.col_id][0]):
                return (s_row, col_ref.col_id)

    return None


def replace_all_op(
    snapshot: TableSnapshot,
    query: str,
    replacement: str,
    col_ids: list[str] | None,
    regex: bool,
    case_sensitive: bool,
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> tuple[tuple[ColumnRef, ...], EditOverlay, int]:
    """Vectorized `str.replace_all` into new Arrow sidecar files for target columns."""
    if not query or not snapshot.columns:
        return snapshot.columns, overlay, 0

    if col_ids is None:
        target_col_ids = {c.col_id for c in snapshot.columns}
    else:
        col_map = {c.col_id: c for c in snapshot.columns}
        for cid in col_ids:
            if cid not in col_map:
                raise KeyError(f"Unknown column id: {cid!r}")
        target_col_ids = set(col_ids)

    if not target_col_ids:
        return snapshot.columns, overlay, 0

    # Prepare Polars pattern & Python regex for inserted-row overlay entries
    if regex:
        polars_pattern = query if case_sensitive else f"(?i){query}"
        polars_literal = False
        py_regex = re.compile(query, 0 if case_sensitive else re.IGNORECASE)
    elif case_sensitive:
        polars_pattern = query
        polars_literal = True
        py_regex = None
    else:
        polars_pattern = f"(?i){re.escape(query)}"
        polars_literal = False
        py_regex = re.compile(re.escape(query), re.IGNORECASE)

    phys_count = snapshot.physical_row_count
    num_batches = (phys_count + BATCH_SIZE - 1) // BATCH_SIZE if phys_count > 0 else 0
    total_target_cols = sum(1 for c in snapshot.columns if c.col_id in target_col_ids)

    live_phys_mask: np.ndarray | None = None
    live_inserted_set: set[int] | None = None
    if snapshot.base_row_ids_path is not None:
        live_phys_mask, live_inserted_set = _build_pid_membership(
            snapshot.base_row_ids_path,
            snapshot.total_rows,
            phys_count,
            temp_store,
            cancel=cancel,
        )

    updated_cols: list[ColumnRef] = []
    cur_overlay = overlay
    total_matches = 0
    processed_cols = 0

    progress(0, "Ersetze Vorkommen...")

    for col in snapshot.columns:
        if col.col_id not in target_col_ids:
            updated_cols.append(col)
            continue

        col_edits = cur_overlay.get(col.col_id) or {}
        edits_by_batch: dict[int, list[tuple[int, Any]]] = {}
        inserted_updates: dict[int, Any] = {}
        col_matches = 0

        for pid, val in col_edits.items():
            if 0 <= pid < phys_count:
                b_idx = pid // BATCH_SIZE
                b_off = pid % BATCH_SIZE
                bucket = edits_by_batch.get(b_idx)
                if bucket is None:
                    edits_by_batch[b_idx] = [(b_off, val)]
                else:
                    bucket.append((b_off, val))
            elif pid >= INSERTED_ROW_BIT and val is not None:
                if live_inserted_set is not None and pid not in live_inserted_set:
                    continue
                text = val if isinstance(val, str) else str(val)
                if py_regex is not None:
                    new_text, cnt = py_regex.subn(replacement, text)
                else:
                    cnt = text.count(query)
                    new_text = text.replace(query, replacement) if cnt > 0 else text
                if cnt > 0:
                    col_matches += cnt
                    inserted_updates[pid] = new_text

        if phys_count > 0:
            physical_name = col.physical_name or col.col_id
            schema = pa.schema([pa.field(physical_name, pa.string())])
            sidecar_path = temp_store.next_path(prefix="sidecar", suffix=".arrow")
            src_reader = temp_store.open_reader(col.ipc_path) if col.ipc_path is not None else None
            src_col_idx = (
                src_reader.schema.get_field_index(col.physical_name)
                if src_reader is not None
                else -1
            )

            col_phys_matches = 0
            with temp_store.create_writer(sidecar_path, schema) as writer:
                for b_idx in range(num_batches):
                    if cancel is not None:
                        cancel.raise_if_cancelled()

                    expected_rows = min(BATCH_SIZE, phys_count - b_idx * BATCH_SIZE)
                    if (
                        src_reader is not None
                        and src_col_idx >= 0
                        and b_idx < src_reader.num_record_batches
                    ):
                        assert col.ipc_path is not None
                        src_col = temp_store.get_column_batch(
                            col.ipc_path, b_idx, col.physical_name
                        )
                        if len(src_col) > expected_rows:
                            src_col = src_col.slice(0, expected_rows)
                        batch_edits = edits_by_batch.get(b_idx)
                        if not batch_edits and len(src_col) == expected_rows:
                            s = pl.from_arrow(src_col)
                            if not isinstance(s, pl.Series):
                                s = pl.Series(physical_name, src_col.to_pylist())
                            str_series = s.cast(pl.String, strict=False)
                        else:
                            vals = src_col.to_pylist()
                            if len(vals) < expected_rows:
                                vals.extend([None] * (expected_rows - len(vals)))
                            if batch_edits:
                                for off, v in batch_edits:
                                    if 0 <= off < expected_rows:
                                        vals[off] = v
                            str_vals = [
                                None if v is None else (v if isinstance(v, str) else str(v))
                                for v in vals
                            ]
                            str_series = pl.Series(physical_name, str_vals, dtype=pl.String)
                    else:
                        vals = [None] * expected_rows
                        batch_edits = edits_by_batch.get(b_idx)
                        if batch_edits:
                            for off, v in batch_edits:
                                if 0 <= off < expected_rows:
                                    vals[off] = None if v is None else str(v)
                        str_series = pl.Series(physical_name, vals, dtype=pl.String)

                    # Vectorized count + replace_all in Polars (masked to live base_row_ids)
                    counts_s = str_series.str.count_matches(
                        polars_pattern, literal=polars_literal
                    )
                    if live_phys_mask is not None:
                        b_start = b_idx * BATCH_SIZE
                        sub_live = live_phys_mask[b_start : b_start + expected_rows]
                        cnt_here = int(
                            counts_s.filter(pl.Series("_m", sub_live)).sum() or 0
                        )
                    else:
                        cnt_here = int(counts_s.sum() or 0)
                    raw_cnt = int(counts_s.sum() or 0)
                    if raw_cnt > 0:
                        col_phys_matches += cnt_here
                        replaced = str_series.str.replace_all(
                            polars_pattern,
                            replacement,
                            literal=polars_literal,
                        )
                    else:
                        replaced = str_series

                    arr = replaced.to_arrow().cast(pa.string())
                    writer.write_batch(pa.RecordBatch.from_arrays([arr], schema=schema))

                    overall_pct = min(
                        99,
                        int(
                            ((processed_cols * num_batches + b_idx + 1) * 100)
                            // max(total_target_cols * num_batches, 1)
                        ),
                    )
                    progress(overall_pct, f"Ersetze in '{col.name}' ({overall_pct} %)...")

            if col_phys_matches > 0:
                col_matches += col_phys_matches
                updated_cols.append(
                    replace(
                        col,
                        ipc_path=sidecar_path,
                        physical_name=physical_name,
                        dtype=pl.String(),
                    )
                )
                cur_overlay = cur_overlay.without_physical_edits(col.col_id, phys_count)
            else:
                temp_store.remove_file(sidecar_path)
                updated_cols.append(col)
        else:
            updated_cols.append(col)

        if inserted_updates:
            cur_overlay = cur_overlay.with_edits({col.col_id: inserted_updates})

        total_matches += col_matches
        processed_cols += 1

    progress(100, f"Ersetzen abgeschlossen ({total_matches:,} Treffer).")
    return tuple(updated_cols), cur_overlay, total_matches


# ---------------------------------------------------------------------------
# 4. compute_selection_stats
# ---------------------------------------------------------------------------


def _polars_accumulate_series(
    s: pl.Series,
) -> tuple[int, int, int, float, float | None, float | None]:
    """Vectorized GIL-free Polars stats over a single 65k Series.

    Returns `(cell_count, non_empty_count, numeric_count, sum_val, min_val, max_val)`.
    Matches `_try_parse_float` semantics (including German decimal commas and thousands dots).
    """
    n = s.len()
    if n == 0:
        return (0, 0, 0, 0.0, None, None)

    if s.dtype == pl.Null:
        return (n, 0, 0, 0.0, None, None)

    if s.dtype == pl.Boolean:
        return (n, n - s.null_count(), 0, 0.0, None, None)

    if s.dtype.is_numeric():
        non_empty = n - s.null_count()
        f = s.cast(pl.Float64, strict=False)
        finite = f.filter(f.is_finite())
        cnt = finite.len()
        if cnt == 0:
            return (n, non_empty, 0, 0.0, None, None)
        return (
            n,
            non_empty,
            cnt,
            float(finite.sum()),  # type: ignore[arg-type]
            float(finite.min()),  # type: ignore[arg-type]
            float(finite.max()),  # type: ignore[arg-type]
        )

    str_s = s if s.dtype == pl.String else s.cast(pl.String)
    stripped = str_s.str.strip_chars()
    ne_mask = stripped.is_not_null() & (stripped != "")
    non_empty = int(ne_mask.sum())
    if non_empty == 0:
        return (n, 0, 0, 0.0, None, None)

    ne = stripped.filter(ne_mask)
    f_direct = ne.cast(pl.Float64, strict=False)

    # Fast check: only run German decimal normalization on values that failed direct float cast
    # and actually contain a comma.
    comma_mask = f_direct.is_null() & ne.str.contains(",", literal=True)
    if comma_mask.any():
        cand = ne.filter(comma_mask)
        has_dot = cand.str.contains(".", literal=True)
        de_single = (
            (~has_dot)
            & (cand.str.count_matches(",", literal=True) == 1)
        )
        de_thousands = has_dot & cand.str.contains(r"\.[^,]*,[^.]*$", literal=False)
        de_df = pl.DataFrame({"c": cand, "s": de_single, "t": de_thousands})
        de_nums = (
            de_df.select(
                pl.when(pl.col("t"))
                .then(
                    pl.col("c")
                    .str.replace_all(".", "", literal=True)
                    .str.replace(",", ".", literal=True)
                )
                .when(pl.col("s"))
                .then(pl.col("c").str.replace(",", ".", literal=True))
                .otherwise(None)
                .cast(pl.Float64, strict=False)
                .alias("v")
            )
            .get_column("v")
        )
        direct_finite = f_direct.filter(f_direct.is_finite())
        de_finite = de_nums.filter(de_nums.is_finite())
        cnt = direct_finite.len() + de_finite.len()
        if cnt == 0:
            return (n, non_empty, 0, 0.0, None, None)
        sum_val = 0.0
        min_val: float | None = None
        max_val: float | None = None
        if direct_finite.len() > 0:
            sum_val += float(direct_finite.sum())  # type: ignore[arg-type]
            min_val = float(direct_finite.min())  # type: ignore[arg-type]
            max_val = float(direct_finite.max())  # type: ignore[arg-type]
        if de_finite.len() > 0:
            sum_val += float(de_finite.sum())  # type: ignore[arg-type]
            d_min = float(de_finite.min())  # type: ignore[arg-type]
            d_max = float(de_finite.max())  # type: ignore[arg-type]
            min_val = d_min if min_val is None else min(min_val, d_min)
            max_val = d_max if max_val is None else max(max_val, d_max)
        return (n, non_empty, cnt, sum_val, min_val, max_val)

    finite = f_direct.filter(f_direct.is_finite())
    cnt = finite.len()
    if cnt == 0:
        return (n, non_empty, 0, 0.0, None, None)
    return (
        n,
        non_empty,
        cnt,
        float(finite.sum()),  # type: ignore[arg-type]
        float(finite.min()),  # type: ignore[arg-type]
        float(finite.max()),  # type: ignore[arg-type]
    )


def _polars_accumulate_arrow_array(
    arr: pa.Array,
) -> tuple[int, int, int, float, float | None, float | None]:
    """Zero-copy Arrow -> Polars stats aggregation for a single 65k batch."""
    n = len(arr)
    if n == 0:
        return (0, 0, 0, 0.0, None, None)
    s = pl.from_arrow(arr)
    if not isinstance(s, pl.Series):
        return (n, 0, 0, 0.0, None, None)
    return _polars_accumulate_series(s)


def compute_selection_stats_op(
    snapshot: TableSnapshot,
    row_ranges: list[slice],
    col_ids: list[str],
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> SelectionStats:
    """Compute Count, Non-Empty, Numeric Count, Sum, Avg, Min, Max across selected ranges.

    Uses zero-copy GIL-free Polars aggregation per 65k Arrow batch on contiguous ranges.
    """
    if not row_ranges or not col_ids or snapshot.visible_rows <= 0:
        return SelectionStats(cell_count=0, non_empty_count=0, numeric_count=0)

    col_map = {c.col_id: c for c in snapshot.columns}
    target_cols = tuple(col_map[cid] for cid in col_ids if cid in col_map)
    if not target_cols:
        return SelectionStats(cell_count=0, non_empty_count=0, numeric_count=0)

    # Normalize & merge slices
    intervals: list[tuple[int, int]] = []
    extra_indices: list[int] = []
    for sl in row_ranges:
        start, stop, step = sl.indices(snapshot.visible_rows)
        if step == 1:
            if start < stop:
                intervals.append((start, stop))
        else:
            extra_indices.extend(range(start, stop, step))

    merged_intervals: list[tuple[int, int]] = []
    if intervals:
        intervals.sort()
        cur_s, cur_e = intervals[0]
        for s, e in intervals[1:]:
            if s <= cur_e:
                cur_e = max(cur_e, e)
            else:
                merged_intervals.append((cur_s, cur_e))
                cur_s, cur_e = s, e
        merged_intervals.append((cur_s, cur_e))

    row_ids_path = (
        snapshot.view_row_ids_path
        if snapshot.view_row_ids_path is not None
        else snapshot.base_row_ids_path
    )

    total_rows_work = sum(e - s for s, e in merged_intervals) + len(extra_indices)
    total_cell_work = max(1, total_rows_work * len(target_cols))
    done_cells = 0

    cell_count = 0
    non_empty_count = 0
    numeric_count = 0
    sum_val = 0.0
    min_val: float | None = None
    max_val: float | None = None

    def _merge_partial(
        c_cnt: int, ne_cnt: int, n_cnt: int, s_val: float, mn: float | None, mx: float | None
    ) -> None:
        nonlocal cell_count, non_empty_count, numeric_count, sum_val, min_val, max_val
        cell_count += c_cnt
        non_empty_count += ne_cnt
        if n_cnt > 0:
            numeric_count += n_cnt
            sum_val += s_val
            if mn is not None:
                min_val = mn if min_val is None else min(min_val, mn)
            if mx is not None:
                max_val = mx if max_val is None else max(max_val, mx)

    def _accumulate_python(cols: Sequence[ColumnRef], phys_ids: Sequence[int]) -> None:
        col_data = read_columns_for_physical_ids(
            cols, phys_ids, temp_store, overlay=overlay
        )
        for col in cols:
            vals = col_data[col.col_id]
            if not vals:
                continue
            has_overlay = bool(overlay.get(col.col_id))
            if col.dtype == pl.String and not has_overlay:
                s = pl.Series("", vals, dtype=pl.String)
            elif not has_overlay:
                try:
                    s = pl.Series("", vals)
                except (TypeError, ValueError):
                    s = pl.Series(
                        "",
                        [None if v is None else str(v) for v in vals],
                        dtype=pl.String,
                    )
            else:
                # Overlay batch may mix Python types (e.g. str + int + bool); stringify safely
                # so bools stay non-empty & non-numeric and no ValueError loop is needed.
                s = pl.Series(
                    "",
                    [None if v is None else str(v) for v in vals],
                    dtype=pl.String,
                )
            _merge_partial(*_polars_accumulate_series(s))

    # Pre-index overlay physical row IDs per column for O(1) batch-dirty checks
    dirty_batches_by_col: dict[str, set[int]] = {}
    for col in target_cols:
        col_ov = overlay.get(col.col_id)
        if col_ov:
            dirty_batches_by_col[col.col_id] = {pid // BATCH_SIZE for pid in col_ov}

    # Fast vectorized Polars path when rows are identity-mapped (no active filter/sort/deletes)
    if row_ids_path is None:
        for col in target_cols:
            dirty_batches = dirty_batches_by_col.get(col.col_id)
            reader = temp_store.open_reader(col.ipc_path) if col.ipc_path is not None else None
            arrow_idx = (
                reader.schema.get_field_index(col.physical_name)
                if reader is not None
                else -1
            )
            num_batches = reader.num_record_batches if reader is not None else 0

            for start, stop in merged_intervals:
                pos = start
                while pos < stop:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    b_idx = pos // BATCH_SIZE
                    b_off = pos % BATCH_SIZE
                    take = min(BATCH_SIZE - b_off, stop - pos)

                    if (
                        col.ipc_path is not None
                        and arrow_idx >= 0
                        and b_idx < num_batches
                        and (dirty_batches is None or b_idx not in dirty_batches)
                    ):
                        arr = temp_store.get_column_batch(
                            col.ipc_path, b_idx, col.physical_name
                        )
                        if b_off > 0 or take < len(arr):
                            arr = arr.slice(b_off, min(take, max(0, len(arr) - b_off)))
                        _merge_partial(*_polars_accumulate_arrow_array(arr))
                        # Pad if interval extended beyond physical batch length
                        if len(arr) < take:
                            cell_count += take - len(arr)
                    else:
                        _accumulate_python([col], range(pos, pos + take))

                    pos += take
                    done_cells += take
                    pct = min(99, int((done_cells * 100) // total_cell_work))
                    progress(pct, f"Berechne Statistik ({pct} %)...")
    else:
        for start, stop in merged_intervals:
            pos = start
            while pos < stop:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                take = min(BATCH_SIZE, stop - pos)
                pids: Sequence[int] = read_row_ids_slice(row_ids_path, pos, take, temp_store)
                _accumulate_python(target_cols, pids)
                pos += take
                done_cells += take * len(target_cols)
                pct = min(99, int((done_cells * 100) // total_cell_work))
                progress(pct, f"Berechne Statistik ({pct} %)...")

    if extra_indices:
        for off in range(0, len(extra_indices), BATCH_SIZE):
            if cancel is not None:
                cancel.raise_if_cancelled()
            chunk_vrows = extra_indices[off : off + BATCH_SIZE]
            if row_ids_path is not None:
                pids = [
                    read_row_ids_slice(row_ids_path, vr, 1, temp_store)[0]
                    for vr in chunk_vrows
                ]
            else:
                pids = chunk_vrows
            _accumulate_python(target_cols, pids)
            done_cells += len(chunk_vrows) * len(target_cols)
            pct = min(99, int((done_cells * 100) // total_cell_work))
            progress(pct, f"Berechne Statistik ({pct} %)...")

    if numeric_count == 0:
        return SelectionStats(
            cell_count=cell_count,
            non_empty_count=non_empty_count,
            numeric_count=0,
        )

    return SelectionStats(
        cell_count=cell_count,
        non_empty_count=non_empty_count,
        numeric_count=numeric_count,
        sum_val=sum_val,
        avg_val=sum_val / numeric_count,
        min_val=min_val,
        max_val=max_val,
    )


# ---------------------------------------------------------------------------
# Phase 5: Mass Operations (Delete Filtered, Every N-th, Dedup, Text, Split)
# ---------------------------------------------------------------------------


def _build_pid_membership(
    row_ids_path: Path | None,
    total_rows: int,
    physical_row_count: int,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
) -> tuple[np.ndarray, set[int]]:
    """Build an O(1)-lookup membership mask (for base IDs) + set (for synthetic IDs)."""
    phys_mask = np.zeros(max(physical_row_count, 0), dtype=np.bool_)
    inserted_set: set[int] = set()
    for chunk in _iter_row_id_chunks(row_ids_path, total_rows, temp_store):
        if cancel is not None:
            cancel.raise_if_cancelled()
        base_mask = chunk < INSERTED_ROW_BIT
        if np.any(base_mask):
            base_ids = chunk[base_mask]
            if physical_row_count > 0:
                valid = base_ids[base_ids < physical_row_count]
                phys_mask[valid] = True
        if not np.all(base_mask):
            inserted_set.update(int(x) for x in chunk[~base_mask].tolist())
    return phys_mask, inserted_set


def _filter_chunk_by_membership(
    chunk: np.ndarray,
    phys_mask: np.ndarray,
    inserted_set: set[int],
    keep_matches: bool,
) -> np.ndarray:
    """Keep or exclude entries in `chunk` based on `(phys_mask, inserted_set)`."""
    n = int(chunk.size)
    if n == 0:
        return chunk
    in_set = np.zeros(n, dtype=np.bool_)
    base_mask = chunk < INSERTED_ROW_BIT
    if np.any(base_mask) and phys_mask.size > 0:
        base_positions = np.flatnonzero(base_mask)
        base_ids = chunk[base_positions]
        valid = base_ids < phys_mask.size
        if np.any(valid):
            in_set[base_positions[valid]] = phys_mask[base_ids[valid]]
    if inserted_set and not np.all(base_mask):
        ins_positions = np.flatnonzero(~base_mask)
        for pos in ins_positions:
            if int(chunk[pos]) in inserted_set:
                in_set[pos] = True
    keep = in_set if keep_matches else ~in_set
    if np.all(keep):
        return chunk
    return chunk[keep]


def delete_filtered_rows_op(
    snapshot: TableSnapshot,
    keep_instead_of_delete: bool,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> TableSnapshot:
    """Delete visible filtered rows (or keep only visible rows) via pure UInt32 row masks."""
    if not snapshot.active_filters or snapshot.view_row_ids_path is None:
        return snapshot

    progress(0, "Aktualisiere Zeilenindex...")
    view_mask, view_inserted = _build_pid_membership(
        snapshot.view_row_ids_path,
        snapshot.visible_rows,
        snapshot.physical_row_count,
        temp_store,
        cancel=cancel,
    )

    total_base = snapshot.total_rows

    def _surviving_chunks() -> Iterator[np.ndarray]:
        processed = 0
        for chunk in _iter_row_id_chunks(snapshot.base_row_ids_path, total_base, temp_store):
            if cancel is not None:
                cancel.raise_if_cancelled()
            filtered = _filter_chunk_by_membership(
                chunk,
                view_mask,
                view_inserted,
                keep_matches=keep_instead_of_delete,
            )
            if filtered.size > 0:
                yield filtered
            processed += int(chunk.size)
            pct = min(99, int((processed * 100) // max(total_base, 1)))
            progress(pct, f"Verarbeite Zeilenindex ({pct} %)...")

    new_base_path, surviving_count = _write_row_id_chunks(
        _surviving_chunks(),
        temp_store=temp_store,
        prefix="rows",
        cancel=cancel,
    )
    removed = total_base - surviving_count
    desc = (
        f"Nur gefilterte Zeilen behalten ({removed:,} gelöscht)"
        if keep_instead_of_delete
        else f"Gefilterte Zeilen löschen ({removed:,} gelöscht)"
    )
    progress(100, f"{removed:,} Zeile(n) entfernt.")
    return replace(
        snapshot,
        description=desc,
        base_row_ids_path=new_base_path,
        total_rows=surviving_count,
        view_row_ids_path=None,
        visible_rows=surviving_count,
        active_filters=(),
        active_sorts=(),
    )


def delete_every_nth_row_op(
    snapshot: TableSnapshot,
    n: int,
    offset: int,
    on_visible_only: bool,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> TableSnapshot:
    """Delete every n-th row (`n >= 2`) starting at 0-based `offset` via UInt32 masking."""
    if n < 2:
        raise ValueError(f"n must be >= 2, got {n}")
    if offset < 0:
        raise ValueError(f"offset must be >= 0, got {offset}")

    progress(0, f"Lösche jede {n}. Zeile...")

    def _keep_mask_for_range(start_idx: int, length: int) -> np.ndarray:
        indices = np.arange(start_idx, start_idx + length, dtype=np.int64)
        delete_mask = (indices >= offset) & (((indices - offset) % n) == 0)
        return ~delete_mask

    if on_visible_only and snapshot.view_row_ids_path is not None:
        del_phys_mask = np.zeros(max(snapshot.physical_row_count, 0), dtype=np.bool_)
        del_inserted: set[int] = set()
        n_vis = snapshot.visible_rows

        def _new_view_chunks() -> Iterator[np.ndarray]:
            pos = 0
            for chunk in _iter_row_id_chunks(snapshot.view_row_ids_path, n_vis, temp_store):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                sz = int(chunk.size)
                keep = _keep_mask_for_range(pos, sz)
                if not np.all(keep):
                    removed_ids = chunk[~keep]
                    base_m = removed_ids < INSERTED_ROW_BIT
                    if np.any(base_m) and del_phys_mask.size > 0:
                        b_ids = removed_ids[base_m]
                        del_phys_mask[b_ids[b_ids < del_phys_mask.size]] = True
                    if not np.all(base_m):
                        del_inserted.update(int(x) for x in removed_ids[~base_m].tolist())
                if np.any(keep):
                    yield chunk[keep]
                pos += sz
                pct = min(50, int((pos * 50) // max(n_vis, 1)))
                progress(pct, f"Aktualisiere Ansicht ({pct} %)...")

        new_view_path, new_visible = _write_row_id_chunks(
            _new_view_chunks(),
            temp_store=temp_store,
            prefix="view_row_ids",
            cancel=cancel,
        )
        if new_visible == n_vis:
            temp_store.remove_file(new_view_path)
            return snapshot

        total_base = snapshot.total_rows

        def _filtered_base_chunks() -> Iterator[np.ndarray]:
            pos = 0
            for chunk in _iter_row_id_chunks(snapshot.base_row_ids_path, total_base, temp_store):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                kept = _filter_chunk_by_membership(
                    chunk, del_phys_mask, del_inserted, keep_matches=False
                )
                if kept.size > 0:
                    yield kept
                pos += int(chunk.size)
                pct = 50 + min(49, int((pos * 49) // max(total_base, 1)))
                progress(pct, f"Aktualisiere Zeilenindex ({pct} %)...")

        try:
            new_base_path, new_total = _write_row_id_chunks(
                _filtered_base_chunks(),
                temp_store=temp_store,
                prefix="rows",
                cancel=cancel,
            )
        except Exception:
            temp_store.remove_file(new_view_path)
            raise

        removed_cnt = total_base - new_total
        progress(100, f"{removed_cnt:,} Zeile(n) gelöscht.")
        return replace(
            snapshot,
            description=f"Jede {n}. Zeile löschen ({removed_cnt:,} entfernt)",
            base_row_ids_path=new_base_path,
            total_rows=new_total,
            view_row_ids_path=new_view_path,
            visible_rows=new_visible,
        )

    # Apply directly to base_row_ids
    total_base = snapshot.total_rows
    del_phys_mask = np.zeros(max(snapshot.physical_row_count, 0), dtype=np.bool_)
    del_inserted = set()
    has_view = snapshot.view_row_ids_path is not None

    def _new_base_chunks() -> Iterator[np.ndarray]:
        pos = 0
        for chunk in _iter_row_id_chunks(snapshot.base_row_ids_path, total_base, temp_store):
            if cancel is not None:
                cancel.raise_if_cancelled()
            sz = int(chunk.size)
            keep = _keep_mask_for_range(pos, sz)
            if has_view and not np.all(keep):
                removed_ids = chunk[~keep]
                base_m = removed_ids < INSERTED_ROW_BIT
                if np.any(base_m) and del_phys_mask.size > 0:
                    b_ids = removed_ids[base_m]
                    del_phys_mask[b_ids[b_ids < del_phys_mask.size]] = True
                if not np.all(base_m):
                    del_inserted.update(int(x) for x in removed_ids[~base_m].tolist())
            if np.any(keep):
                yield chunk[keep]
            pos += sz
            scale = 80 if has_view else 100
            cap = 80 if has_view else 99
            pct = min(cap, int((pos * scale) // max(total_base, 1)))
            progress(pct, f"Lösche jede {n}. Zeile ({pct} %)...")

    new_base_path, new_total = _write_row_id_chunks(
        _new_base_chunks(),
        temp_store=temp_store,
        prefix="rows",
        cancel=cancel,
    )
    if new_total == total_base:
        temp_store.remove_file(new_base_path)
        return snapshot

    new_view_path: Path | None = None
    new_visible = new_total
    if has_view and snapshot.view_row_ids_path is not None:
        def _sync_view_chunks() -> Iterator[np.ndarray]:
            for chunk in _iter_row_id_chunks(
                snapshot.view_row_ids_path, snapshot.visible_rows, temp_store
            ):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                kept = _filter_chunk_by_membership(
                    chunk, del_phys_mask, del_inserted, keep_matches=False
                )
                if kept.size > 0:
                    yield kept

        try:
            new_view_path, new_visible = _write_row_id_chunks(
                _sync_view_chunks(),
                temp_store=temp_store,
                prefix="view_row_ids",
                cancel=cancel,
            )
        except Exception:
            temp_store.remove_file(new_base_path)
            raise

    removed_cnt = total_base - new_total
    progress(100, f"{removed_cnt:,} Zeile(n) gelöscht.")
    return replace(
        snapshot,
        description=f"Jede {n}. Zeile löschen ({removed_cnt:,} entfernt)",
        base_row_ids_path=new_base_path,
        total_rows=new_total,
        view_row_ids_path=new_view_path,
        visible_rows=new_visible,
    )


def deduplicate_op(
    snapshot: TableSnapshot,
    subset_col_ids: list[str],
    keep: Literal["first", "last"],
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> tuple[TableSnapshot, int]:
    """Remove duplicate rows by `subset_col_ids` using projection pushdown + Polars unique."""
    col_map = {c.col_id: c for c in snapshot.columns}
    target_ids = subset_col_ids if subset_col_ids else [c.col_id for c in snapshot.columns]
    for cid in target_ids:
        if cid not in col_map:
            raise KeyError(f"Unknown column id: {cid!r}")
    if not target_ids or snapshot.total_rows <= 1:
        return snapshot, 0

    dedup_cols = tuple(col_map[cid] for cid in target_ids)
    total_base = snapshot.total_rows
    progress(0, "Suche Duplikate...")

    key_frames: list[pl.DataFrame] = []
    processed = 0
    for chunk in _iter_row_id_chunks(snapshot.base_row_ids_path, total_base, temp_store):
        if cancel is not None:
            cancel.raise_if_cancelled()
        col_data = read_columns_for_physical_ids(
            dedup_cols, chunk.tolist(), temp_store, overlay=overlay
        )
        series_list = [pl.Series("__row_id__", chunk, dtype=pl.UInt32)]
        for col in dedup_cols:
            series_list.append(_make_polars_series(col.col_id, col_data[col.col_id], col.dtype))
        key_frames.append(pl.DataFrame(series_list))
        processed += int(chunk.size)
        pct = min(70, int((processed * 70) // max(total_base, 1)))
        progress(pct, f"Lese Schlüsselspalten ({processed:,} / {total_base:,} Zeilen)...")

    if cancel is not None:
        cancel.raise_if_cancelled()

    target_schema: dict[str, pl.DataType] = {"__row_id__": pl.UInt32()}
    for cid in target_ids:
        dtypes = {f.schema[cid] for f in key_frames}
        target_schema[cid] = pl.String() if len(dtypes) > 1 else next(iter(dtypes))

    aligned = [
        f.cast(target_schema, strict=False) if dict(f.schema) != target_schema else f
        for f in key_frames
    ]
    combined = pl.concat(aligned, rechunk=False)
    del key_frames, aligned

    progress(80, "Entferne Duplikate...")
    unique_ids = combined.unique(
        subset=target_ids,
        keep=keep,
        maintain_order=True,
    )["__row_id__"].to_numpy()
    del combined

    surviving_count = int(unique_ids.size)
    removed_count = total_base - surviving_count
    if removed_count == 0:
        progress(100, "Keine Duplikate gefunden.")
        return snapshot, 0

    def _unique_chunks() -> Iterator[np.ndarray]:
        for off in range(0, surviving_count, BATCH_SIZE):
            yield unique_ids[off : off + BATCH_SIZE].astype(np.uint32, copy=False)

    new_base_path, written_base = _write_row_id_chunks(
        _unique_chunks(),
        temp_store=temp_store,
        prefix="rows",
        cancel=cancel,
    )

    new_view_path: Path | None = None
    new_visible = written_base
    if snapshot.view_row_ids_path is not None:
        surv_mask, surv_inserted = _build_pid_membership(
            new_base_path, written_base, snapshot.physical_row_count, temp_store, cancel=cancel
        )

        def _sync_view() -> Iterator[np.ndarray]:
            for chunk in _iter_row_id_chunks(
                snapshot.view_row_ids_path, snapshot.visible_rows, temp_store
            ):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                kept = _filter_chunk_by_membership(
                    chunk, surv_mask, surv_inserted, keep_matches=True
                )
                if kept.size > 0:
                    yield kept

        try:
            new_view_path, new_visible = _write_row_id_chunks(
                _sync_view(),
                temp_store=temp_store,
                prefix="view_row_ids",
                cancel=cancel,
            )
        except Exception:
            temp_store.remove_file(new_base_path)
            raise

    progress(100, f"{removed_count:,} Duplikate entfernt.")
    new_snap = replace(
        snapshot,
        description=f"Duplikate entfernen ({removed_count:,} entfernt)",
        base_row_ids_path=new_base_path,
        total_rows=written_base,
        view_row_ids_path=new_view_path,
        visible_rows=new_visible,
    )
    return new_snap, removed_count


def _apply_polars_text_transform(series: pl.Series, mode: TextTransformMode) -> pl.Series:
    if mode == "trim":
        return series.str.strip_chars()
    if mode == "upper":
        return series.str.to_uppercase()
    if mode == "lower":
        return series.str.to_lowercase()
    if mode == "title":
        return series.str.to_titlecase()
    raise ValueError(f"Unsupported text transform mode: {mode!r}")


def _apply_python_text_transform(text: str, mode: TextTransformMode) -> str:
    if mode == "trim":
        return text.strip()
    if mode == "upper":
        return text.upper()
    if mode == "lower":
        return text.lower()
    if mode == "title":
        return text.title()
    raise ValueError(f"Unsupported text transform mode: {mode!r}")


def transform_text_op(
    snapshot: TableSnapshot,
    col_ids: list[str],
    mode: TextTransformMode,
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> tuple[tuple[ColumnRef, ...], EditOverlay]:
    """Stream target columns through Polars string transforms into new sidecar Arrow files."""
    if mode not in ("trim", "upper", "lower", "title"):
        raise ValueError(f"Unsupported text transform mode: {mode!r}")
    col_map = {c.col_id: c for c in snapshot.columns}
    for cid in col_ids:
        if cid not in col_map:
            raise KeyError(f"Unknown column id: {cid!r}")
    target_set = set(col_ids)
    if not target_set:
        return snapshot.columns, overlay

    phys_count = snapshot.physical_row_count
    num_batches = (phys_count + BATCH_SIZE - 1) // BATCH_SIZE if phys_count > 0 else 0
    total_target_cols = sum(1 for c in snapshot.columns if c.col_id in target_set)

    updated_cols: list[ColumnRef] = []
    cur_overlay = overlay
    processed_cols = 0

    progress(0, f"Transformiere Text ({mode})...")

    for col in snapshot.columns:
        if col.col_id not in target_set:
            updated_cols.append(col)
            continue

        col_edits = cur_overlay.get(col.col_id) or {}
        edits_by_batch: dict[int, list[tuple[int, Any]]] = {}
        inserted_updates: dict[int, Any] = {}

        for pid, val in col_edits.items():
            if 0 <= pid < phys_count:
                b_idx = pid // BATCH_SIZE
                b_off = pid % BATCH_SIZE
                bucket = edits_by_batch.get(b_idx)
                if bucket is None:
                    edits_by_batch[b_idx] = [(b_off, val)]
                else:
                    bucket.append((b_off, val))
            elif pid >= INSERTED_ROW_BIT and val is not None:
                text = val if isinstance(val, str) else str(val)
                inserted_updates[pid] = _apply_python_text_transform(text, mode)

        if phys_count > 0:
            physical_name = col.physical_name or col.col_id
            schema = pa.schema([pa.field(physical_name, pa.string())])
            sidecar_path = temp_store.next_path(prefix="sidecar", suffix=".arrow")
            src_reader = temp_store.open_reader(col.ipc_path) if col.ipc_path is not None else None
            src_col_idx = (
                src_reader.schema.get_field_index(col.physical_name)
                if src_reader is not None
                else -1
            )

            with temp_store.create_writer(sidecar_path, schema) as writer:
                for b_idx in range(num_batches):
                    if cancel is not None:
                        cancel.raise_if_cancelled()

                    expected_rows = min(BATCH_SIZE, phys_count - b_idx * BATCH_SIZE)
                    batch_edits = edits_by_batch.get(b_idx)
                    if (
                        src_reader is not None
                        and src_col_idx >= 0
                        and b_idx < src_reader.num_record_batches
                    ):
                        assert col.ipc_path is not None
                        src_col = temp_store.get_column_batch(
                            col.ipc_path, b_idx, col.physical_name
                        )
                        if len(src_col) > expected_rows:
                            src_col = src_col.slice(0, expected_rows)
                        if not batch_edits and len(src_col) == expected_rows:
                            s = pl.from_arrow(src_col)
                            if not isinstance(s, pl.Series):
                                s = pl.Series(physical_name, src_col.to_pylist())
                            str_series = s.cast(pl.String, strict=False)
                        else:
                            vals = src_col.to_pylist()
                            if len(vals) < expected_rows:
                                vals.extend([None] * (expected_rows - len(vals)))
                            if batch_edits:
                                for off, v in batch_edits:
                                    if 0 <= off < expected_rows:
                                        vals[off] = v
                            str_vals = [
                                None if v is None else (v if isinstance(v, str) else str(v))
                                for v in vals
                            ]
                            str_series = pl.Series(physical_name, str_vals, dtype=pl.String)
                    else:
                        vals = [None] * expected_rows
                        if batch_edits:
                            for off, v in batch_edits:
                                if 0 <= off < expected_rows:
                                    vals[off] = None if v is None else str(v)
                        str_series = pl.Series(physical_name, vals, dtype=pl.String)

                    transformed = _apply_polars_text_transform(str_series, mode)
                    arr = transformed.to_arrow().cast(pa.string())
                    writer.write_batch(pa.RecordBatch.from_arrays([arr], schema=schema))

                    overall_pct = min(
                        99,
                        int(
                            ((processed_cols * num_batches + b_idx + 1) * 100)
                            // max(total_target_cols * num_batches, 1)
                        ),
                    )
                    progress(overall_pct, f"Transformiere '{col.name}' ({overall_pct} %)...")

            updated_cols.append(
                replace(
                    col,
                    ipc_path=sidecar_path,
                    physical_name=physical_name,
                    dtype=pl.String(),
                )
            )
            cur_overlay = cur_overlay.without_physical_edits(col.col_id, phys_count)
        else:
            updated_cols.append(col)

        if inserted_updates:
            cur_overlay = cur_overlay.with_edits({col.col_id: inserted_updates})

        processed_cols += 1

    progress(100, "Text-Transformation abgeschlossen.")
    return tuple(updated_cols), cur_overlay


def split_text_to_columns_op(
    snapshot: TableSnapshot,
    col_id: str,
    delimiter: str,
    max_splits: int,
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> tuple[tuple[ColumnRef, ...], EditOverlay]:
    """Split `col_id` by `delimiter` into sidecar columns inserted right of `col_id`."""
    if not delimiter:
        raise ValueError("Delimiter must not be empty.")
    col_idx = next((i for i, c in enumerate(snapshot.columns) if c.col_id == col_id), -1)
    if col_idx < 0:
        raise KeyError(f"Unknown column id: {col_id!r}")

    src_col_ref = snapshot.columns[col_idx]
    phys_count = snapshot.physical_row_count
    num_batches = (phys_count + BATCH_SIZE - 1) // BATCH_SIZE if phys_count > 0 else 0

    col_edits = overlay.get(col_id) or {}
    edits_by_batch: dict[int, list[tuple[int, Any]]] = {}
    inserted_vals: dict[int, str] = {}
    for pid, val in col_edits.items():
        if 0 <= pid < phys_count:
            b_idx = pid // BATCH_SIZE
            b_off = pid % BATCH_SIZE
            bucket = edits_by_batch.get(b_idx)
            if bucket is None:
                edits_by_batch[b_idx] = [(b_off, val)]
            else:
                bucket.append((b_off, val))
        elif pid >= INSERTED_ROW_BIT and val is not None:
            inserted_vals[pid] = val if isinstance(val, str) else str(val)

    src_reader = (
        temp_store.open_reader(src_col_ref.ipc_path)
        if src_col_ref.ipc_path is not None
        else None
    )
    src_arrow_idx = (
        src_reader.schema.get_field_index(src_col_ref.physical_name)
        if src_reader is not None
        else -1
    )

    def _read_str_batch(b_idx: int) -> pl.Series:
        expected_rows = min(BATCH_SIZE, phys_count - b_idx * BATCH_SIZE)
        batch_edits = edits_by_batch.get(b_idx)
        if (
            src_reader is not None
            and src_col_ref.ipc_path is not None
            and src_arrow_idx >= 0
            and b_idx < src_reader.num_record_batches
        ):
            src_col = temp_store.get_column_batch(
                src_col_ref.ipc_path, b_idx, src_col_ref.physical_name
            )
            if len(src_col) > expected_rows:
                src_col = src_col.slice(0, expected_rows)
            if not batch_edits and len(src_col) == expected_rows:
                s = pl.from_arrow(src_col)
                if not isinstance(s, pl.Series):
                    s = pl.Series("src", src_col.to_pylist())
                return s.cast(pl.String, strict=False)
            vals = src_col.to_pylist()
            if len(vals) < expected_rows:
                vals.extend([None] * (expected_rows - len(vals)))
            if batch_edits:
                for off, v in batch_edits:
                    if 0 <= off < expected_rows:
                        vals[off] = v
            str_vals = [
                None if v is None else (v if isinstance(v, str) else str(v))
                for v in vals
            ]
            return pl.Series("src", str_vals, dtype=pl.String)

        vals = [None] * expected_rows
        if batch_edits:
            for off, v in batch_edits:
                if 0 <= off < expected_rows:
                    vals[off] = None if v is None else str(v)
        return pl.Series("src", vals, dtype=pl.String)

    progress(0, f"Analysiere Spalte '{src_col_ref.name}'...")

    # Determine number of output columns
    if max_splits > 0:
        num_parts = max_splits + 1
    else:
        max_delims = 0
        for b_idx in range(num_batches):
            if cancel is not None:
                cancel.raise_if_cancelled()
            s = _read_str_batch(b_idx)
            batch_max = s.str.count_matches(delimiter, literal=True).max()
            if batch_max is not None and int(batch_max) > max_delims:
                max_delims = int(batch_max)
            pct = min(30, int(((b_idx + 1) * 30) // max(num_batches, 1)))
            progress(pct, f"Bestimme Spaltenanzahl ({pct} %)...")
        for txt in inserted_vals.values():
            cnt = txt.count(delimiter)
            if cnt > max_delims:
                max_delims = cnt
        num_parts = max(1, min(max_delims + 1, 256))

    new_col_ids = [f"col_{uuid.uuid4().hex[:12]}" for _ in range(num_parts)]
    field_names = [f"split_{i}" for i in range(num_parts)]
    sidecar_path: Path | None = None

    if phys_count > 0:
        schema = pa.schema([pa.field(fname, pa.string()) for fname in field_names])
        sidecar_path = temp_store.next_path(prefix="sidecar", suffix=".arrow")
        with temp_store.create_writer(sidecar_path, schema) as writer:
            for b_idx in range(num_batches):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                s = _read_str_batch(b_idx)
                split_struct = s.str.splitn(delimiter, num_parts)
                struct_df = split_struct.struct.unnest()
                arrays: list[pa.Array] = []
                for part_i in range(num_parts):
                    field_col = f"field_{part_i}"
                    if field_col in struct_df.columns:
                        arr = struct_df[field_col].cast(pl.String).to_arrow().cast(pa.string())
                    else:
                        arr = pa.array([None] * len(s), type=pa.string())
                    arrays.append(arr)
                writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=schema))
                pct = 30 + min(69, int(((b_idx + 1) * 69) // max(num_batches, 1)))
                progress(pct, f"Teile Spalte '{src_col_ref.name}' ({pct} %)...")

    # Also split any synthetic inserted rows into the new columns' overlay
    cur_overlay = overlay
    if inserted_vals:
        new_ov_edits: dict[str, dict[int, Any]] = {cid: {} for cid in new_col_ids}
        for pid, txt in inserted_vals.items():
            parts = txt.split(delimiter, num_parts - 1)
            for i, part in enumerate(parts):
                new_ov_edits[new_col_ids[i]][pid] = part
        cur_overlay = cur_overlay.with_edits(new_ov_edits)

    new_col_refs = [
        ColumnRef(
            col_id=new_col_ids[i],
            name=f"{src_col_ref.name}_{i + 1}",
            ipc_path=sidecar_path,
            physical_name=field_names[i],
            dtype=pl.String(),
        )
        for i in range(num_parts)
    ]

    cols = list(snapshot.columns)
    cols[col_idx + 1 : col_idx + 1] = new_col_refs
    progress(100, f"In {num_parts} Spalte(n) aufgeteilt.")
    return tuple(cols), cur_overlay
