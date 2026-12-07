"""Fault-tolerant streaming CSV to uncompressed Arrow IPC importer.

Streams arbitrary CSV files (including malformed bytes, NUL bytes, mixed EOLs,
unescaped quotes, multiline quoted fields, and jagged rows) into fixed 65,536-row
uncompressed Arrow IPC RecordBatches with constant bounded memory.
"""

from __future__ import annotations

import csv
import io
import math
import re
import sys
from collections.abc import Iterator
from pathlib import Path

import polars as pl
import psutil
import pyarrow as pa
import pyarrow.compute as pc

from csv_editor.engine.dates import (
    build_parse_datetime_expr,
    convert_series_date_format,
    format_datetime_expr,
    import_column_type_to_date_mode,
)
from csv_editor.engine.numbers import (
    INT64_MAX,
    INT64_MIN,
    build_parse_float_expr,
    build_parse_int_expr,
    parse_int_scalar,
    parse_number_scalar,
)
from csv_editor.engine.sniffer import iter_csv_rows_explicit_eol
from csv_editor.engine.temp_store import ManagedIpcWriter, TempStore
from csv_editor.engine.types import (
    BATCH_SIZE,
    CancelToken,
    ColumnRef,
    CsvImportConfig,
    MemoryMode,
    ProgressCallback,
    TableSnapshot,
    noop_progress,
)

# Windows-safe CSV field size limit (C long is 32-bit on 64-bit Windows).
csv.field_size_limit(min(sys.maxsize, 2_147_483_647))

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1
_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")

_BOM_ENCODINGS = frozenset(
    {"utf-8-sig", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"}
)


class _ByteCountingStream(io.RawIOBase):
    """Binary stream wrapper that counts read bytes, reports progress, and checks cancellation."""

    def __init__(
        self,
        raw_fh: io.RawIOBase,
        total_bytes: int,
        cancel: CancelToken | None,
        progress: ProgressCallback,
    ) -> None:
        super().__init__()
        self._raw_fh = raw_fh
        self._total_bytes = max(total_bytes, 1)
        self._cancel = cancel
        self._progress = progress
        self._bytes_read = 0
        self._last_reported_pct = -1

    def readable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        if self._cancel is not None:
            self._cancel.raise_if_cancelled()

        n = self._raw_fh.readinto(b)
        if n is None:
            return 0
        if n > 0:
            self._bytes_read += n
            pct = min(99, int((self._bytes_read * 100) // self._total_bytes))
            if pct > self._last_reported_pct:
                self._last_reported_pct = pct
                self._progress(pct, f"Importiere CSV ({pct} %)...")
        return n

    def tell(self) -> int:
        return self._bytes_read

    def close(self) -> None:
        if not self.closed:
            try:
                self._raw_fh.close()
            finally:
                super().close()


def _iter_sanitized_chunks(
    text_stream: io.TextIOWrapper,
    strip_leading_bom: bool,
    cancel: CancelToken | None,
    chunk_chars: int = 65_536,
) -> Iterator[str]:
    """Yield decoded text chunks with NUL characters replaced by U+FFFD (no EOL translation)."""
    first_chunk = True
    while True:
        if cancel is not None:
            cancel.raise_if_cancelled()
        chunk = text_stream.read(chunk_chars)
        if not chunk:
            break
        if first_chunk:
            first_chunk = False
            if strip_leading_bom and chunk.startswith("\ufeff"):
                chunk = chunk[1:]
        if "\x00" in chunk:
            chunk = chunk.replace("\x00", "\ufffd")
        yield chunk


def _iter_sanitized_lines(
    text_stream: io.TextIOWrapper,
    strip_leading_bom: bool,
    cancel: CancelToken | None,
) -> Iterator[str]:
    """Yield decoded text lines with NUL characters replaced by U+FFFD."""
    first_line = True
    line_idx = 0
    for line in text_stream:
        if (line_idx & 4095) == 0 and cancel is not None:
            cancel.raise_if_cancelled()
        line_idx += 1

        if first_line:
            first_line = False
            if strip_leading_bom and line.startswith("\ufeff"):
                line = line[1:]

        if "\x00" in line:
            line = line.replace("\x00", "\ufffd")
        yield line


def _pa_type_to_polars(arrow_type: pa.DataType) -> pl.DataType:
    if pa.types.is_int64(arrow_type):
        return pl.Int64()
    if pa.types.is_float64(arrow_type):
        return pl.Float64()
    return pl.String()


def _infer_column_type(values: list[str | None]) -> pa.DataType:
    """Infer Int64, Float64, or String for a column batch without data loss."""
    saw_non_empty = False
    all_int = True
    all_float = True

    for val in values:
        if val is None or val == "":
            continue
        saw_non_empty = True
        s = val.strip()
        if not s:
            continue

        if all_int:
            if _INT_RE.match(s):
                iv = int(s)
                if _INT64_MIN <= iv <= _INT64_MAX:
                    continue
            all_int = False

        if all_float:
            if _FLOAT_RE.match(s):
                fv = float(s)
                if math.isfinite(fv):
                    continue
            all_float = False
            break

    if not saw_non_empty:
        return pa.string()
    if all_int:
        return pa.int64()
    if all_float:
        return pa.float64()
    return pa.string()


def _convert_column_values(
    values: list[str | None],
    target_type: pa.DataType,
) -> tuple[pa.Array | None, pa.DataType]:
    """Convert raw column strings to `target_type`, or return (None, widened_type)."""
    if pa.types.is_string(target_type):
        return pa.array(values, type=pa.string()), pa.string()

    if pa.types.is_int64(target_type):
        out_int: list[int | None] = []
        for val in values:
            if val is None or val == "":
                out_int.append(None)
                continue
            s = val.strip()
            if not s:
                out_int.append(None)
                continue
            if _INT_RE.match(s):
                iv = int(s)
                if _INT64_MIN <= iv <= _INT64_MAX:
                    out_int.append(iv)
                    continue
            # Incompatible with Int64: check whether Float64 or String is needed
            widened = _infer_column_type(values)
            if pa.types.is_int64(widened):
                widened = pa.string()
            return None, widened
        return pa.array(out_int, type=pa.int64()), pa.int64()

    if pa.types.is_float64(target_type):
        out_float: list[float | None] = []
        for val in values:
            if val is None or val == "":
                out_float.append(None)
                continue
            s = val.strip()
            if not s:
                out_float.append(None)
                continue
            if _FLOAT_RE.match(s):
                fv = float(s)
                if math.isfinite(fv):
                    out_float.append(fv)
                    continue
            return None, pa.string()
        return pa.array(out_float, type=pa.float64()), pa.float64()

    return pa.array(values, type=pa.string()), pa.string()


def _widen_existing_ipc_file(
    old_path: Path,
    new_schema: pa.Schema,
    temp_store: TempStore,
    cancel: CancelToken | None,
) -> tuple[Path, ManagedIpcWriter]:
    """Stream-rewrite previously written batches to a widened schema via TempStore."""
    new_path = temp_store.next_path("base")
    writer = temp_store.create_writer(new_path, new_schema)

    try:
        reader = temp_store.open_reader(old_path)
        for batch_idx in range(reader.num_record_batches):
            if cancel is not None:
                cancel.raise_if_cancelled()
            batch = reader.get_batch(batch_idx)
            cast_arrays: list[pa.Array] = []
            for col_idx, field in enumerate(new_schema):
                arr = batch.column(col_idx)
                if arr.type != field.type:
                    arr = pc.cast(arr, field.type)
                cast_arrays.append(arr)
            writer.write_batch(pa.RecordBatch.from_arrays(cast_arrays, schema=new_schema))
    except BaseException:
        writer.abort()
        raise

    temp_store.remove_file(old_path)
    return new_path, writer


def _rows_to_columns(
    rows: list[list[str]],
    num_cols: int,
) -> list[list[str | None]]:
    """Transpose row-major CSV rows into column-major lists padded/capped to num_cols."""
    cols: list[list[str | None]] = [[] for _ in range(num_cols)]
    for row in rows:
        row_len = len(row)
        if row_len >= num_cols:
            for c_idx in range(num_cols):
                cols[c_idx].append(row[c_idx])
        else:
            for c_idx in range(row_len):
                cols[c_idx].append(row[c_idx])
            for c_idx in range(row_len, num_cols):
                cols[c_idx].append(None)
    return cols


_FAST_IMPORT_MIN_FREE_RAM: int = 512 * 1024 * 1024
_FAST_IMPORT_ENCODINGS = frozenset({"utf-8", "utf8", "utf-8-sig", "utf8-sig"})


def _has_bare_cr(raw: bytes) -> bool:
    idx = raw.find(b"\r")
    while idx != -1:
        if idx + 1 >= len(raw) or raw[idx + 1 : idx + 2] != b"\n":
            return True
        idx = raw.find(b"\r", idx + 2)
    return False


def _can_use_polars_fast_import(
    cfg: CsvImportConfig,
    file_path: Path,
    total_bytes: int,
    memory_mode: MemoryMode,
    min_free_ram_bytes: int | None = None,
) -> bool:
    """Return True if Gang-1 Polars Multi-Core batched import is safe & eligible."""
    if memory_mode == "eco" or total_bytes <= 0:
        return False
    norm_enc = cfg.encoding.strip().lower().replace("_", "-")
    if norm_enc not in _FAST_IMPORT_ENCODINGS:
        return False
    if cfg.line_terminator != "auto":
        return False
    if len(cfg.delimiter) != 1 or (cfg.quote_char is not None and len(cfg.quote_char) != 1):
        return False
    # If per-column type overrides are set with auto-inference, use Gang-2 to preserve
    # leading zeros in forced-"text" columns without Polars schema inference dropping them.
    if not cfg.all_as_text and any(t != "auto" for t in cfg.column_types.values()):
        return False
    effective_min_ram = (
        _FAST_IMPORT_MIN_FREE_RAM if min_free_ram_bytes is None else min_free_ram_bytes
    )
    try:
        avail = int(psutil.virtual_memory().available)
    except Exception:  # noqa: BLE001
        return False
    if avail < effective_min_ram:
        return False

    # Quick 64 KB prefix check: reject NUL bytes, bare Mac CR, or invalid UTF-8 early
    try:
        with open(file_path, "rb") as fh:
            prefix = fh.read(65_536)
    except OSError:
        return False
    if b"\x00" in prefix or _has_bare_cr(prefix):
        return False
    try:
        prefix.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        # Allow split multi-byte char at the exact 64 KB boundary
        try:
            prefix[:-4].decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return False
    return True


def _try_polars_fast_import(
    cfg: CsvImportConfig,
    file_path: Path,
    total_bytes: int,
    temp_store: TempStore,
    cancel: CancelToken | None,
    progress: ProgressCallback,
    batch_size: int,
) -> TableSnapshot | None:
    """Gang-1 Multi-Core Polars batched import; returns None on PolarsError for Gang-2 fallback."""
    if cancel is not None:
        cancel.raise_if_cancelled()

    progress(2, f"Turbo-Import (Polars Multi-Core): {file_path.name}...")
    try:
        lf = pl.scan_csv(
            file_path,
            separator=cfg.delimiter,
            quote_char=cfg.quote_char,
            has_header=cfg.has_header,
            skip_rows=cfg.skip_rows,
            encoding="utf8",
            infer_schema_length=0 if cfg.all_as_text else 65_536,
            truncate_ragged_lines=False,
            ignore_errors=False,
            try_parse_dates=False,
        )
        pl_schema = lf.collect_schema()
    except (pl.exceptions.PolarsError, OSError, ValueError):
        return None

    if len(pl_schema) == 0:
        return None

    # Read exact raw header cells directly so empty/duplicate headers match Gang-2
    # (instead of exposing Polars' internal `_duplicated_0` suffixes).
    raw_headers: list[str] | None = None
    if cfg.has_header:
        try:
            with open(file_path, encoding=cfg.encoding, errors="replace", newline="") as h_fh:
                if cfg.quote_char is None:
                    h_reader = csv.reader(
                        h_fh, delimiter=cfg.delimiter, quoting=csv.QUOTE_NONE, strict=False
                    )
                else:
                    h_reader = csv.reader(
                        h_fh,
                        delimiter=cfg.delimiter,
                        quotechar=cfg.quote_char,
                        quoting=csv.QUOTE_MINIMAL,
                        strict=False,
                    )
                skipped_h = 0
                for h_row in h_reader:
                    if skipped_h < cfg.skip_rows:
                        skipped_h += 1
                        continue
                    raw_headers = [
                        (c.lstrip("\ufeff") if i == 0 else c).strip()
                        for i, c in enumerate(h_row)
                    ]
                    break
        except OSError:
            raw_headers = None

    # Normalize column headers & dtypes to match Gang-2 schema contract (Int64 / Float64 / String)
    headers: list[str] = []
    physical_names: list[str] = []
    cast_exprs: list[pl.Expr] = []
    col_types: list[pa.DataType] = []
    auto_number_indices: set[int] = set()

    for idx, (orig_name, dt) in enumerate(pl_schema.items()):
        p_name = f"c{idx}"
        physical_names.append(p_name)
        if cfg.has_header:
            if raw_headers is not None and idx < len(raw_headers):
                clean = raw_headers[idx]
            else:
                clean = orig_name.lstrip("\ufeff").strip()
            headers.append(clean if clean else f"Spalte_{idx + 1}")
        else:
            headers.append(f"Spalte_{idx + 1}")

        col_override = cfg.column_types.get(idx, "auto")
        date_mode = import_column_type_to_date_mode(col_override)
        if date_mode is not None:
            dt_expr = build_parse_datetime_expr(orig_name, date_mode)
            fmt_expr = format_datetime_expr(dt_expr, target_format=cfg.import_date_target_format)
            cast_exprs.append(
                pl.coalesce([fmt_expr, pl.col(orig_name).cast(pl.String, strict=False)]).alias(
                    p_name
                )
            )
            col_types.append(pa.string())
        elif col_override == "integer":
            cast_exprs.append(build_parse_int_expr(pl.col(orig_name)).alias(p_name))
            col_types.append(pa.int64())
        elif col_override == "float":
            cast_exprs.append(build_parse_float_expr(pl.col(orig_name)).alias(p_name))
            col_types.append(pa.float64())
        elif col_override == "number":
            cast_exprs.append(build_parse_float_expr(pl.col(orig_name)).alias(p_name))
            col_types.append(pa.int64())
            auto_number_indices.add(idx)
        elif col_override == "text" or cfg.all_as_text:
            cast_exprs.append(pl.col(orig_name).cast(pl.String, strict=False).alias(p_name))
            col_types.append(pa.string())
        elif dt.is_integer():
            cast_exprs.append(pl.col(orig_name).cast(pl.Int64, strict=True).alias(p_name))
            col_types.append(pa.int64())
        elif dt.is_float():
            cast_exprs.append(pl.col(orig_name).cast(pl.Float64, strict=True).alias(p_name))
            col_types.append(pa.float64())
        else:
            cast_exprs.append(pl.col(orig_name).cast(pl.String, strict=False).alias(p_name))
            col_types.append(pa.string())

    schema = pa.schema(
        [pa.field(p_name, dtype) for p_name, dtype in zip(physical_names, col_types, strict=True)]
    )

    ipc_path = temp_store.next_path("base")
    writer = temp_store.create_writer(ipc_path, schema)
    total_rows = 0
    pending_df: pl.DataFrame | None = None
    est_rows = max(batch_size, total_bytes // 48)

    def _write_df_chunk(chunk_df: pl.DataFrame) -> None:
        nonlocal total_rows, ipc_path, writer, schema
        if auto_number_indices:
            widen_needed = False
            for c_idx in list(auto_number_indices):
                s_col = chunk_df[physical_names[c_idx]]
                non_null = s_col.drop_nulls()
                if non_null.len() > 0 and bool(
                    (
                        (non_null != non_null.floor())
                        | (non_null < -9_223_372_036_854_775_000.0)
                        | (non_null > 9_223_372_036_854_775_000.0)
                    ).any()
                ):
                    col_types[c_idx] = pa.float64()
                    auto_number_indices.discard(c_idx)
                    widen_needed = True
            if widen_needed:
                schema = pa.schema(
                    [
                        pa.field(p_name, dtype)
                        for p_name, dtype in zip(physical_names, col_types, strict=True)
                    ]
                )
                if total_rows > 0:
                    writer.close()
                    ipc_path, writer = _widen_existing_ipc_file(
                        ipc_path, schema, temp_store, cancel
                    )
                else:
                    writer.abort()
                    ipc_path = temp_store.next_path("base")
                    writer = temp_store.create_writer(ipc_path, schema)

        arrays: list[pa.Array] = []
        for idx_c, (p_name, pa_type) in enumerate(zip(physical_names, col_types, strict=True)):
            s_c = chunk_df[p_name]
            if idx_c in auto_number_indices and pa.types.is_int64(pa_type):
                arr = s_c.cast(pl.Int64, strict=False).to_arrow().cast(pa.int64())
            else:
                arr = s_c.to_arrow().cast(pa_type)
            arrays.append(arr)
        writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=schema))
        total_rows += chunk_df.height

    try:
        batch_iter = lf.select(cast_exprs).collect_batches(
            chunk_size=batch_size,
            lazy=True,
        )
        for morsel in batch_iter:
            if cancel is not None:
                cancel.raise_if_cancelled()
            if morsel.height == 0:
                continue

            if pending_df is None and morsel.height == batch_size:
                _write_df_chunk(morsel)
            else:
                combined = (
                    morsel
                    if pending_df is None
                    else pl.concat([pending_df, morsel], rechunk=False)
                )
                offset = 0
                while combined.height - offset >= batch_size:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    _write_df_chunk(combined.slice(offset, batch_size))
                    offset += batch_size
                rem = combined.height - offset
                pending_df = combined.slice(offset, rem) if rem > 0 else None

            pct = min(99, max(5, int((total_rows * 95) // max(est_rows, total_rows, 1))))
            progress(pct, f"Turbo-Import ({total_rows:,} Zeilen)...")

        if pending_df is not None and pending_df.height > 0:
            if cancel is not None:
                cancel.raise_if_cancelled()
            _write_df_chunk(pending_df)
            pending_df = None

        writer.close()
    except (pl.exceptions.PolarsError, OSError, ValueError):
        writer.abort()
        return None
    except BaseException:
        writer.abort()
        raise

    progress(100, f"Turbo-Import abgeschlossen ({total_rows:,} Zeilen).")
    column_refs = tuple(
        ColumnRef(
            col_id=p_name,
            name=name,
            ipc_path=ipc_path,
            physical_name=p_name,
            dtype=_pa_type_to_polars(dtype),
        )
        for name, p_name, dtype in zip(headers, physical_names, col_types, strict=True)
    )
    return TableSnapshot(
        description=f"Datei geöffnet (Turbo): {file_path.name}",
        physical_row_count=total_rows,
        columns=column_refs,
        base_row_ids_path=None,
        total_rows=total_rows,
        view_row_ids_path=None,
        visible_rows=total_rows,
    )


def import_csv_to_ipc(
    cfg: CsvImportConfig,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
    batch_size: int = BATCH_SIZE,
    memory_mode: MemoryMode = "eco",
) -> TableSnapshot:
    """Stream-import a CSV file into fixed-size uncompressed Arrow IPC RecordBatches."""
    if batch_size <= 0:
        raise ValueError(f"batch_size must be > 0, got {batch_size}")

    file_path = Path(cfg.path)
    total_bytes = file_path.stat().st_size

    # Phase 10/14: Optional Gang-1 Polars Multi-Core batched import with Gang-2 fallback
    if _can_use_polars_fast_import(cfg, file_path, total_bytes, memory_mode):
        fast_snap = _try_polars_fast_import(
            cfg=cfg,
            file_path=file_path,
            total_bytes=total_bytes,
            temp_store=temp_store,
            cancel=cancel,
            progress=progress,
            batch_size=batch_size,
        )
        if fast_snap is not None:
            return fast_snap
    norm_enc = cfg.encoding.strip().lower().replace("_", "-")
    strip_leading_bom = norm_enc in _BOM_ENCODINGS

    ipc_path: Path | None = None
    writer: ManagedIpcWriter | None = None

    headers: list[str] = []
    physical_names: list[str] = []
    col_types: list[pa.DataType] = []
    schema: pa.Schema | None = None
    total_rows = 0

    def _close_writer() -> None:
        nonlocal writer
        if writer is not None:
            writer.close()
            writer = None

    def _abort_writer() -> None:
        nonlocal writer
        if writer is not None:
            writer.abort()
            writer = None

    def _convert_for_col(
        c_idx: int, col_vals: list[str | None], dtype: pa.DataType
    ) -> tuple[pa.Array | None, pa.DataType]:
        col_override = cfg.column_types.get(c_idx, "auto")
        if col_override == "integer":
            return (
                pa.array([parse_int_scalar(v) for v in col_vals], type=pa.int64()),
                pa.int64(),
            )
        if col_override == "float":
            out_f = [
                None if (nv := parse_number_scalar(v)) is None else float(nv)
                for v in col_vals
            ]
            return pa.array(out_f, type=pa.float64()), pa.float64()
        if col_override == "number":
            parsed = [parse_number_scalar(v) for v in col_vals]
            if pa.types.is_int64(dtype):
                if any(
                    isinstance(x, float)
                    or (isinstance(x, int) and not (INT64_MIN <= x <= INT64_MAX))
                    for x in parsed
                ):
                    return None, pa.float64()
                return (
                    pa.array(
                        [None if x is None else int(x) for x in parsed], type=pa.int64()
                    ),
                    pa.int64(),
                )
            return (
                pa.array(
                    [None if x is None else float(x) for x in parsed], type=pa.float64()
                ),
                pa.float64(),
            )
        return _convert_column_values(col_vals, dtype)

    def _flush_batch(batch_rows: list[list[str]]) -> None:
        nonlocal ipc_path, writer, schema, col_types, physical_names, headers, total_rows

        if cancel is not None:
            cancel.raise_if_cancelled()

        if schema is None:
            # First batch: allow header width to expand if any row in Batch 0 is wider
            max_width = max([len(headers), *(len(r) for r in batch_rows)], default=0)
            while len(headers) < max_width:
                headers.append(f"Spalte_{len(headers) + 1}")
            num_cols = len(headers)
            physical_names = [f"c{idx}" for idx in range(num_cols)]

            col_lists = _rows_to_columns(batch_rows, num_cols)
            if cfg.column_types:
                for c_idx in range(num_cols):
                    d_mode = import_column_type_to_date_mode(cfg.column_types.get(c_idx, "auto"))
                    if d_mode is not None and col_lists[c_idx]:
                        conv, _ = convert_series_date_format(
                            pl.Series("_d", col_lists[c_idx], dtype=pl.String),
                            source_mode=d_mode,
                            target_format=cfg.import_date_target_format,
                            keep_unparsed=True,
                        )
                        col_lists[c_idx] = conv.to_list()

            col_types = []
            for c_idx, col_vals in enumerate(col_lists):
                c_ov = cfg.column_types.get(c_idx, "auto")
                if c_ov == "integer":
                    col_types.append(pa.int64())
                elif c_ov == "float":
                    col_types.append(pa.float64())
                elif c_ov == "number":
                    has_frac = any(
                        isinstance(parse_number_scalar(v), float) for v in col_vals
                    )
                    col_types.append(pa.float64() if has_frac else pa.int64())
                elif c_ov in ("text", "date_dmy", "date_mdy", "date_ymd") or cfg.all_as_text:
                    col_types.append(pa.string())
                else:
                    col_types.append(_infer_column_type(col_vals))

            schema = pa.schema(
                [
                    pa.field(p_name, dtype)
                    for p_name, dtype in zip(physical_names, col_types, strict=True)
                ]
            )
            ipc_path = temp_store.next_path("base")
            writer = temp_store.create_writer(ipc_path, schema)

            arrays: list[pa.Array] = []
            for c_idx, (col_vals, dtype) in enumerate(zip(col_lists, col_types, strict=True)):
                arr, _ = _convert_for_col(c_idx, col_vals, dtype)
                assert arr is not None
                arrays.append(arr)

            if batch_rows:
                writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=schema))
                total_rows += len(batch_rows)
            return

        # Subsequent batches
        num_cols = len(headers)
        col_lists = _rows_to_columns(batch_rows, num_cols)
        if cfg.column_types:
            for c_idx in range(num_cols):
                d_mode = import_column_type_to_date_mode(cfg.column_types.get(c_idx, "auto"))
                if d_mode is not None and col_lists[c_idx]:
                    conv, _ = convert_series_date_format(
                        pl.Series("_d", col_lists[c_idx], dtype=pl.String),
                        source_mode=d_mode,
                        target_format=cfg.import_date_target_format,
                        keep_unparsed=True,
                    )
                    col_lists[c_idx] = conv.to_list()

        arrays = []
        needs_widening = False
        new_types = list(col_types)

        for idx, (col_vals, dtype) in enumerate(zip(col_lists, col_types, strict=True)):
            arr, effective_type = _convert_for_col(idx, col_vals, dtype)
            if arr is None:
                needs_widening = True
                new_types[idx] = effective_type
                arr, _ = _convert_for_col(idx, col_vals, effective_type)
                if arr is None:
                    new_types[idx] = pa.string()
                    arr = pa.array(col_vals, type=pa.string())
            arrays.append(arr)

        if needs_widening:
            assert ipc_path is not None
            col_types = new_types
            schema = pa.schema(
                [
                    pa.field(p_name, dtype)
                    for p_name, dtype in zip(physical_names, col_types, strict=True)
                ]
            )
            _close_writer()
            ipc_path, writer = _widen_existing_ipc_file(
                ipc_path, schema, temp_store, cancel
            )

        assert writer is not None
        writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=schema))
        total_rows += len(batch_rows)

    try:
        progress(0, f"Öffne {file_path.name}...")
        raw_fh = open(file_path, "rb", buffering=0)
        counting_stream = _ByteCountingStream(raw_fh, total_bytes, cancel, progress)
        buffered = io.BufferedReader(counting_stream, buffer_size=1024 * 1024)
        text_stream = io.TextIOWrapper(
            buffered,
            encoding=cfg.encoding,
            errors="replace",
            newline="",
        )

        try:
            reader: Iterator[list[str]]
            if cfg.line_terminator != "auto":
                chunk_iter = _iter_sanitized_chunks(text_stream, strip_leading_bom, cancel)
                reader = iter_csv_rows_explicit_eol(
                    chunk_iter,
                    delimiter=cfg.delimiter,
                    quote_char=cfg.quote_char,
                    line_terminator=cfg.line_terminator,
                    cancel=cancel,
                )
            else:
                line_iter = _iter_sanitized_lines(text_stream, strip_leading_bom, cancel)
                if cfg.quote_char is None:
                    reader = csv.reader(
                        line_iter,
                        delimiter=cfg.delimiter,
                        quoting=csv.QUOTE_NONE,
                        strict=False,
                    )
                else:
                    reader = csv.reader(
                        line_iter,
                        delimiter=cfg.delimiter,
                        quotechar=cfg.quote_char,
                        quoting=csv.QUOTE_MINIMAL,
                        strict=False,
                    )

            skipped = 0
            header_consumed = not cfg.has_header
            batch_rows: list[list[str]] = []

            for row in reader:
                if skipped < cfg.skip_rows:
                    skipped += 1
                    continue

                if not header_consumed:
                    headers = [
                        cell.strip() if cell.strip() else f"Spalte_{idx + 1}"
                        for idx, cell in enumerate(row)
                    ]
                    header_consumed = True
                    continue

                batch_rows.append(row)
                if len(batch_rows) >= batch_size:
                    _flush_batch(batch_rows)
                    batch_rows.clear()

            if batch_rows:
                _flush_batch(batch_rows)
                batch_rows.clear()
            elif schema is None:
                # Header-only or completely empty CSV file
                _flush_batch([])
        finally:
            text_stream.close()

        _close_writer()
        progress(100, f"Import abgeschlossen ({total_rows:,} Zeilen).")

    except BaseException:
        _abort_writer()
        if ipc_path is not None:
            temp_store.remove_file(ipc_path)
        raise

    assert ipc_path is not None
    column_refs = tuple(
        ColumnRef(
            col_id=p_name,
            name=name,
            ipc_path=ipc_path,
            physical_name=p_name,
            dtype=_pa_type_to_polars(dtype),
        )
        for name, p_name, dtype in zip(headers, physical_names, col_types, strict=True)
    )

    return TableSnapshot(
        description=f"Datei geöffnet: {file_path.name}",
        physical_row_count=total_rows,
        columns=column_refs,
        base_row_ids_path=None,
        total_rows=total_rows,
        view_row_ids_path=None,
        visible_rows=total_rows,
    )
