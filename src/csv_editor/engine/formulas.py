"""Dual Calc-formula & Python/Polars expression engine.

Supports:
- LibreOffice Calc formulas starting with `=` (English & German function names,
  `;` or `,` argument separators, `&` string concatenation, cell refs `A1`/`$A$1`,
  and range refs `B1:B1000`/`B:B` for aggregates).
- `FormulaCompiler`: compiles relative row-wise Calc formulas directly into
  vectorized Polars `pl.Expr` so Auto-Fill across 1M-10M rows runs in < 1s.
- Polars (`c("Col") * 1.19`, `col_A`) and Python (`row["Col"]`, `val`, `A`, `B`)
  column transformations with 20-row live preview and 65k-batch streaming.

No PySide6 / Qt imports are permitted in this module.
"""

from __future__ import annotations

import ast
import datetime
import math
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
import pyarrow as pa

from csv_editor.engine.exporter import read_columns_for_physical_ids, read_row_ids_slice
from csv_editor.engine.numbers import build_parse_float_expr, safe_values_to_sidecar_batch
from csv_editor.engine.operations import _make_polars_series, _try_parse_float
from csv_editor.engine.overlay import EditOverlay
from csv_editor.engine.temp_store import ManagedIpcWriter, TempStore
from csv_editor.engine.types import (
    BATCH_SIZE,
    INSERTED_ROW_BIT,
    CancelToken,
    ColumnRef,
    ExpressionMode,
    ProgressCallback,
    TableSnapshot,
    excel_col_name,
    noop_progress,
    parse_excel_col_name,
)
from csv_editor.i18n import t

# Canonical English Calc function names (German aliases mapped here)
_FUNC_ALIASES: dict[str, str] = {
    "IF": "IF",
    "WENN": "IF",
    "SUM": "SUM",
    "SUMME": "SUM",
    "AVG": "AVG",
    "AVERAGE": "AVG",
    "MITTELWERT": "AVG",
    "MIN": "MIN",
    "MAX": "MAX",
    "COUNT": "COUNT",
    "ANZAHL": "COUNT",
    "ROUND": "ROUND",
    "RUNDEN": "ROUND",
    "ABS": "ABS",
    "LEFT": "LEFT",
    "LINKS": "LEFT",
    "RIGHT": "RIGHT",
    "RECHTS": "RIGHT",
    "MID": "MID",
    "TEIL": "MID",
    "LEN": "LEN",
    "LÄNGE": "LEN",
    "LAENGE": "LEN",
    "TRIM": "TRIM",
    "GLÄTTEN": "TRIM",
    "GLAETTEN": "TRIM",
    "UPPER": "UPPER",
    "GROSS": "UPPER",
    "LOWER": "LOWER",
    "KLEIN": "LOWER",
    "CONCAT": "CONCAT",
    "CONCATENATE": "CONCAT",
    "VERKETTEN": "CONCAT",
    "REPLACE": "REPLACE",
    "ERSETZEN": "REPLACE",
    "SUBSTITUTE": "REPLACE",
    "WECHSELN": "REPLACE",
    "AND": "AND",
    "UND": "AND",
    "OR": "OR",
    "ODER": "OR",
    "NOT": "NOT",
    "NICHT": "NOT",
}

_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(\$?[A-Za-z]{1,3})(\$?\d+)?:\s*(\$?[A-Za-z]{1,3})(\$?\d+)?"
    r"(?![A-Za-z0-9_(])"
)
_CELL_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(\$?)([A-Za-z]{1,3})(\$?)(\d+)"
    r"(?![A-Za-z0-9_(])"
)
_COL_ONLY_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(\$?)([A-Za-z]{1,3}):\s*(\$?)([A-Za-z]{1,3})"
    r"(?![A-Za-z0-9_\d(])"
)
_GERMAN_DECIMAL_RE = re.compile(r"(?<=\d),(?=\d)")


@dataclass(frozen=True, slots=True)
class CellRef:
    col_idx: int
    row_idx: int  # 0-based visual row index (A1 -> row_idx=0, A2 -> row_idx=1)
    abs_col: bool
    abs_row: bool


@dataclass(frozen=True, slots=True)
class RangeRef:
    start_col: int
    end_col: int
    start_row: int | None  # None => entire column (e.g. B:B)
    end_row: int | None


def _split_code_and_strings(expr: str) -> list[tuple[bool, str]]:
    """Split `expr` into `(is_string_literal, segment)` chunks, handling `\"\"` escapes."""
    segments: list[tuple[bool, str]] = []
    i = 0
    n = len(expr)
    buf: list[str] = []
    while i < n:
        ch = expr[i]
        if ch == '"':
            if buf:
                segments.append((False, "".join(buf)))
                buf.clear()
            str_buf = ['"']
            i += 1
            while i < n:
                c = expr[i]
                if c == '"':
                    if i + 1 < n and expr[i + 1] == '"':
                        str_buf.append('\\"')
                        i += 2
                        continue
                    str_buf.append('"')
                    i += 1
                    break
                if c == "\\":
                    str_buf.append("\\\\")
                else:
                    str_buf.append(c)
                i += 1
            segments.append((True, "".join(str_buf)))
        else:
            buf.append(ch)
            i += 1
    if buf:
        segments.append((False, "".join(buf)))
    return segments


def preprocess_calc_formula(formula: str) -> str:
    """Normalize a Calc formula (`=...`) into valid Python syntax for `ast.parse`."""
    body = formula.strip()
    if body.startswith("="):
        body = body[1:].strip()
    if not body:
        return "None"

    segments = _split_code_and_strings(body)
    has_semicolon = any((not is_str and ";" in seg) for is_str, seg in segments)
    call_stack: list[bool] = []
    last_non_space = ""

    out_parts: list[str] = []
    for is_str, seg in segments:
        if is_str:
            out_parts.append(seg)
            last_non_space = '"'
            continue

        code = seg
        # When `;` is used as argument separator (German Calc), `1,19` is always a decimal literal.
        # Without `;`, `1,19` outside function argument lists (e.g. `=A1*1,19` or `=(A1+1,5)*2`)
        # is also unambiguously a German decimal literal rather than a Python tuple.
        if has_semicolon:
            code = _GERMAN_DECIMAL_RE.sub(".", code)
            code = code.replace(";", ",")
        else:
            chars: list[str] = []
            n_code = len(code)
            for idx_c, ch in enumerate(code):
                if ch == "(":
                    call_stack.append(last_non_space.isalnum() or last_non_space == "_")
                    chars.append(ch)
                    last_non_space = ch
                elif ch == ")":
                    if call_stack:
                        call_stack.pop()
                    chars.append(ch)
                    last_non_space = ch
                elif (
                    ch == ","
                    and (not call_stack or not call_stack[-1])
                    and idx_c > 0
                    and code[idx_c - 1].isdigit()
                    and idx_c + 1 < n_code
                    and code[idx_c + 1].isdigit()
                ):
                    chars.append(".")
                    last_non_space = "."
                else:
                    chars.append(ch)
                    if not ch.isspace():
                        last_non_space = ch
            code = "".join(chars)

        # Calc comparison & power operators
        code = code.replace("<>", "!=")
        code = re.sub(r"(?<![<>!=])=(?!=)", "==", code)
        code = code.replace("^", "**")

        # Range references (must run before single cell refs!)
        def _repl_range(m: re.Match[str]) -> str:
            raw_c1 = m.group(1)
            raw_r1 = m.group(2) or ""
            raw_c2 = m.group(3)
            raw_r2 = m.group(4) or ""
            abs_c1 = 1 if raw_c1.startswith("$") else 0
            abs_r1 = 1 if raw_r1.startswith("$") else 0
            abs_c2 = 1 if raw_c2.startswith("$") else 0
            abs_r2 = 1 if raw_r2.startswith("$") else 0
            c1 = raw_c1.lstrip("$").upper()
            r1 = raw_r1.lstrip("$")
            c2 = raw_c2.lstrip("$").upper()
            r2 = raw_r2.lstrip("$")
            return (
                f'__RANGE__("{c1}", "{r1}", "{c2}", "{r2}", '
                f"{abs_c1}, {abs_r1}, {abs_c2}, {abs_r2})"
            )

        code = _RANGE_RE.sub(_repl_range, code)

        # Single cell references (A1, $B$2, AA100)
        def _repl_cell(m: re.Match[str]) -> str:
            abs_c = 1 if m.group(1) == "$" else 0
            col_letters = m.group(2).upper()
            abs_r = 1 if m.group(3) == "$" else 0
            row_num = int(m.group(4))
            return f'__CELL__("{col_letters}", {row_num}, {abs_c}, {abs_r})'

        code = _CELL_RE.sub(_repl_cell, code)
        out_parts.append(code)

    return "".join(out_parts)


def shift_calc_formula(formula: str, row_delta: int, col_delta: int = 0) -> str:
    """Shift relative row and/or column references in a Calc formula."""
    if not formula.startswith("=") or (row_delta == 0 and col_delta == 0):
        return formula

    def _shift_col_letters(letters: str, is_abs: bool) -> str:
        if is_abs or col_delta == 0:
            return letters
        new_idx = max(0, parse_excel_col_name(letters) + col_delta)
        return excel_col_name(new_idx)

    segments = _split_code_and_strings(formula[1:])
    out: list[str] = ["="]
    for is_str, seg in segments:
        if is_str:
            out.append(seg)
            continue

        def _shift_col_range(m: re.Match[str]) -> str:
            a1, c1, a2, c2 = m.group(1), m.group(2), m.group(3), m.group(4)
            nc1 = _shift_col_letters(c1, a1 == "$")
            nc2 = _shift_col_letters(c2, a2 == "$")
            return f"{a1}{nc1}:{a2}{nc2}"

        def _shift_cell(m: re.Match[str]) -> str:
            abs_c, col_l, abs_r, row_s = m.group(1), m.group(2), m.group(3), m.group(4)
            new_col = _shift_col_letters(col_l, abs_c == "$")
            new_row = int(row_s) if abs_r == "$" else max(1, int(row_s) + row_delta)
            return f"{abs_c}{new_col}{abs_r}{new_row}"

        shifted = _COL_ONLY_RANGE_RE.sub(_shift_col_range, seg) if col_delta != 0 else seg
        out.append(_CELL_RE.sub(_shift_cell, shifted))
    return "".join(out)


def _to_number(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    if isinstance(val, bool):
        return 1.0 if val else 0.0
    if isinstance(val, (int, float)):
        return float(val)
    parsed = _try_parse_float(val)
    if parsed is not None:
        return parsed
    raise ValueError(f"Non-numeric value: {val!r}")


def _to_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _normalize_scalar(val: Any) -> Any:
    if isinstance(val, float):
        if not math.isfinite(val):
            return "#FEHLER"
        if val.is_integer() and abs(val) < (1 << 53):
            return int(val)
    return val


# ---------------------------------------------------------------------------
# Single-Cell & Range Calc Formula Evaluator
# ---------------------------------------------------------------------------


def _stream_range_values(
    ref: RangeRef,
    snapshot: TableSnapshot,
    overlay: EditOverlay,
    temp_store: TempStore,
) -> list[Any]:
    """Read values for a range reference in bounded chunks (for small/medium ranges)."""
    if snapshot.visible_rows <= 0 or not snapshot.columns:
        return []
    c_start = max(0, min(ref.start_col, len(snapshot.columns) - 1))
    c_end = max(c_start, min(ref.end_col, len(snapshot.columns) - 1))
    cols = snapshot.columns[c_start : c_end + 1]

    r_start = 0 if ref.start_row is None else max(0, ref.start_row)
    r_end = (
        snapshot.visible_rows
        if ref.end_row is None
        else min(snapshot.visible_rows, ref.end_row + 1)
    )
    if r_start >= r_end:
        return []

    row_ids_path = (
        snapshot.view_row_ids_path
        if snapshot.view_row_ids_path is not None
        else snapshot.base_row_ids_path
    )
    out: list[Any] = []
    pos = r_start
    while pos < r_end:
        take = min(BATCH_SIZE, r_end - pos)
        if row_ids_path is not None:
            pids: Sequence[int] = read_row_ids_slice(row_ids_path, pos, take, temp_store)
        else:
            pids = range(pos, pos + take)
        col_data = read_columns_for_physical_ids(cols, pids, temp_store, overlay=overlay)
        for col in cols:
            out.extend(col_data[col.col_id])
        pos += take
    return out


def _aggregate_range(
    func_name: str,
    ref: RangeRef,
    snapshot: TableSnapshot,
    overlay: EditOverlay,
    temp_store: TempStore,
) -> float | int | None:
    """Stream-aggregate `SUM`/`AVG`/`MIN`/`MAX`/`COUNT` over arbitrarily large ranges."""
    if snapshot.visible_rows <= 0 or not snapshot.columns:
        return 0 if func_name in ("SUM", "COUNT") else None
    c_start = max(0, min(ref.start_col, len(snapshot.columns) - 1))
    c_end = max(c_start, min(ref.end_col, len(snapshot.columns) - 1))
    cols = snapshot.columns[c_start : c_end + 1]

    r_start = 0 if ref.start_row is None else max(0, ref.start_row)
    r_end = (
        snapshot.visible_rows
        if ref.end_row is None
        else min(snapshot.visible_rows, ref.end_row + 1)
    )
    if r_start >= r_end:
        return 0 if func_name in ("SUM", "COUNT") else None

    row_ids_path = (
        snapshot.view_row_ids_path
        if snapshot.view_row_ids_path is not None
        else snapshot.base_row_ids_path
    )
    total_sum = 0.0
    num_count = 0
    min_v: float | None = None
    max_v: float | None = None

    pos = r_start
    while pos < r_end:
        take = min(BATCH_SIZE, r_end - pos)
        if row_ids_path is not None:
            pids: Sequence[int] = read_row_ids_slice(row_ids_path, pos, take, temp_store)
        else:
            pids = range(pos, pos + take)
        col_data = read_columns_for_physical_ids(cols, pids, temp_store, overlay=overlay)
        for col in cols:
            for val in col_data[col.col_id]:
                num = _try_parse_float(val)
                if num is None:
                    continue
                num_count += 1
                total_sum += num
                if min_v is None or num < min_v:
                    min_v = num
                if max_v is None or num > max_v:
                    max_v = num
        pos += take

    if func_name == "COUNT":
        return num_count
    if func_name == "SUM":
        return _normalize_scalar(total_sum)
    if num_count == 0:
        return None
    if func_name == "AVG":
        return _normalize_scalar(total_sum / num_count)
    if func_name == "MIN":
        return _normalize_scalar(min_v)
    if func_name == "MAX":
        return _normalize_scalar(max_v)
    return None


def _read_single_cell(
    col_idx: int,
    visual_row: int,
    snapshot: TableSnapshot,
    overlay: EditOverlay,
    temp_store: TempStore,
) -> Any:
    if (
        visual_row < 0
        or visual_row >= snapshot.visible_rows
        or col_idx < 0
        or col_idx >= len(snapshot.columns)
    ):
        return None
    col = snapshot.columns[col_idx]
    row_ids_path = (
        snapshot.view_row_ids_path
        if snapshot.view_row_ids_path is not None
        else snapshot.base_row_ids_path
    )
    if row_ids_path is not None:
        pids: Sequence[int] = read_row_ids_slice(row_ids_path, visual_row, 1, temp_store)
    else:
        pids = [visual_row]
    data = read_columns_for_physical_ids((col,), pids, temp_store, overlay=overlay)
    vals = data.get(col.col_id)
    return vals[0] if vals else None


def evaluate_calc_formula(
    formula: str,
    snapshot: TableSnapshot,
    overlay: EditOverlay,
    temp_store: TempStore,
    row_shift: int = 0,
    col_shift: int = 0,
) -> Any:
    """Evaluate a Calc formula (`=...`) against `snapshot` + `overlay`."""
    try:
        normalized = preprocess_calc_formula(formula)
        tree = ast.parse(normalized, mode="eval")
    except Exception:  # noqa: BLE001
        return "#FEHLER"

    def _eval(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            up = node.id.upper()
            if up in ("TRUE", "WAHR"):
                return True
            if up in ("FALSE", "FALSCH"):
                return False
            raise ValueError(f"Unknown identifier: {node.id}")
        if isinstance(node, ast.UnaryOp):
            operand = _eval(node.operand)
            if isinstance(node.op, ast.UAdd):
                return _to_number(operand)
            if isinstance(node.op, ast.USub):
                return -_to_number(operand)
            if isinstance(node.op, ast.Not):
                return not bool(operand)
            raise ValueError("Unsupported unary operator")
        if isinstance(node, ast.BinOp):
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.BitAnd):
                return _to_text(left) + _to_text(right)
            lnum = _to_number(left)
            rnum = _to_number(right)
            if isinstance(node.op, ast.Add):
                return lnum + rnum
            if isinstance(node.op, ast.Sub):
                return lnum - rnum
            if isinstance(node.op, ast.Mult):
                return lnum * rnum
            if isinstance(node.op, ast.Div):
                if rnum == 0:
                    raise ZeroDivisionError("Division by zero")
                return lnum / rnum
            if isinstance(node.op, ast.Pow):
                return lnum**rnum
            raise ValueError("Unsupported binary operator")
        if isinstance(node, ast.Compare):
            left_val = _eval(node.left)
            for op, comp in zip(node.ops, node.comparators, strict=True):
                right_val = _eval(comp)
                # Try numeric comparison first if both look numeric
                ln = _try_parse_float(left_val)
                rn = _try_parse_float(right_val)
                if ln is not None and rn is not None:
                    a, b = ln, rn
                else:
                    a, b = _to_text(left_val), _to_text(right_val)
                if isinstance(op, ast.Eq):
                    ok = a == b
                elif isinstance(op, ast.NotEq):
                    ok = a != b
                elif isinstance(op, ast.Lt):
                    ok = a < b
                elif isinstance(op, ast.LtE):
                    ok = a <= b
                elif isinstance(op, ast.Gt):
                    ok = a > b
                elif isinstance(op, ast.GtE):
                    ok = a >= b
                else:
                    raise ValueError("Unsupported comparison")
                if not ok:
                    return False
                left_val = right_val
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fname = node.func.id
            if fname == "__CELL__":
                col_l = str(ast.literal_eval(node.args[0]))
                row_num = int(ast.literal_eval(node.args[1]))
                abs_c = bool(ast.literal_eval(node.args[2]))
                abs_r = bool(ast.literal_eval(node.args[3]))
                c_idx = parse_excel_col_name(col_l) + (0 if abs_c else col_shift)
                r_idx = (row_num - 1) + (0 if abs_r else row_shift)
                return _read_single_cell(c_idx, r_idx, snapshot, overlay, temp_store)
            if fname == "__RANGE__":
                c1 = parse_excel_col_name(str(ast.literal_eval(node.args[0])))
                r1_s = str(ast.literal_eval(node.args[1]))
                c2 = parse_excel_col_name(str(ast.literal_eval(node.args[2])))
                r2_s = str(ast.literal_eval(node.args[3]))
                abs_c1 = bool(ast.literal_eval(node.args[4])) if len(node.args) > 4 else False
                abs_r1 = bool(ast.literal_eval(node.args[5])) if len(node.args) > 5 else False
                abs_c2 = bool(ast.literal_eval(node.args[6])) if len(node.args) > 6 else False
                abs_r2 = bool(ast.literal_eval(node.args[7])) if len(node.args) > 7 else False
                sc1 = max(0, c1 + (0 if abs_c1 else col_shift))
                sc2 = max(0, c2 + (0 if abs_c2 else col_shift))
                sr1 = ((int(r1_s) - 1) + (0 if abs_r1 else row_shift)) if r1_s else None
                sr2 = ((int(r2_s) - 1) + (0 if abs_r2 else row_shift)) if r2_s else None
                if sr1 is not None and sr2 is not None:
                    sr1, sr2 = min(sr1, sr2), max(sr1, sr2)
                return RangeRef(
                    start_col=min(sc1, sc2),
                    end_col=max(sc1, sc2),
                    start_row=sr1,
                    end_row=sr2,
                )

            canon = _FUNC_ALIASES.get(fname.upper())
            if canon is None:
                raise ValueError(f"Unknown function: {fname}")

            # Short-circuit IF / WENN
            if canon == "IF":
                cond = bool(_eval(node.args[0]))
                if cond:
                    return _eval(node.args[1]) if len(node.args) > 1 else True
                return _eval(node.args[2]) if len(node.args) > 2 else False

            raw_args = [_eval(arg) for arg in node.args]
            return _eval_calc_func(canon, raw_args, snapshot, overlay, temp_store)

        raise ValueError(f"Unsupported expression node: {type(node).__name__}")

    try:
        return _normalize_scalar(_eval(tree))
    except ZeroDivisionError:
        return "#DIV/0!"
    except Exception:  # noqa: BLE001
        return "#WERT!"


def _eval_calc_func(
    canon: str,
    args: list[Any],
    snapshot: TableSnapshot,
    overlay: EditOverlay,
    temp_store: TempStore,
) -> Any:
    if canon in ("SUM", "AVG", "MIN", "MAX", "COUNT"):
        if len(args) == 1 and isinstance(args[0], RangeRef):
            return _aggregate_range(canon, args[0], snapshot, overlay, temp_store)
        nums: list[float] = []
        for arg in args:
            if isinstance(arg, RangeRef):
                for v in _stream_range_values(arg, snapshot, overlay, temp_store):
                    parsed = _try_parse_float(v)
                    if parsed is not None:
                        nums.append(parsed)
            else:
                parsed = _try_parse_float(arg)
                if parsed is not None:
                    nums.append(parsed)
        if canon == "COUNT":
            return len(nums)
        if canon == "SUM":
            return sum(nums)
        if not nums:
            return None
        if canon == "AVG":
            return sum(nums) / len(nums)
        if canon == "MIN":
            return min(nums)
        if canon == "MAX":
            return max(nums)

    if canon == "ROUND":
        val = _to_number(args[0])
        digits = int(_to_number(args[1])) if len(args) > 1 else 0
        return round(val, digits)
    if canon == "ABS":
        return abs(_to_number(args[0]))
    if canon == "LEFT":
        s = _to_text(args[0])
        n = max(0, int(_to_number(args[1]))) if len(args) > 1 else 1
        return s[:n]
    if canon == "RIGHT":
        s = _to_text(args[0])
        n = max(0, int(_to_number(args[1]))) if len(args) > 1 else 1
        return s[-n:] if n > 0 else ""
    if canon == "MID":
        s = _to_text(args[0])
        start = max(1, int(_to_number(args[1]))) - 1
        length = max(0, int(_to_number(args[2])))
        return s[start : start + length]
    if canon == "LEN":
        return len(_to_text(args[0]))
    if canon == "TRIM":
        return _to_text(args[0]).strip()
    if canon == "UPPER":
        return _to_text(args[0]).upper()
    if canon == "LOWER":
        return _to_text(args[0]).lower()
    if canon == "CONCAT":
        return "".join(_to_text(a) for a in args)
    if canon == "REPLACE":
        s = _to_text(args[0])
        if len(args) == 4:
            # Calc REPLACE(text, pos, len, new_text)
            pos = max(1, int(_to_number(args[1]))) - 1
            length = max(0, int(_to_number(args[2])))
            new_t = _to_text(args[3])
            return s[:pos] + new_t + s[pos + length :]
        # SUBSTITUTE(text, old, new)
        return s.replace(_to_text(args[1]), _to_text(args[2]))
    if canon == "AND":
        return all(bool(a) for a in args)
    if canon == "OR":
        return any(bool(a) for a in args)
    if canon == "NOT":
        return not bool(args[0])
    raise ValueError(f"Unsupported Calc function: {canon}")


# ---------------------------------------------------------------------------
# FormulaCompiler: Vectorized Polars pl.Expr Compiler for 10M-Row Auto-Fill
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CompiledFormula:
    """Result of compiling a relative Calc formula into a vectorized Polars expression."""

    expr: pl.Expr
    referenced_col_ids: tuple[str, ...]


class FormulaCompiler:
    """Compiles row-wise Calc formulas into native vectorized Polars `pl.Expr`."""

    def __init__(
        self,
        snapshot: TableSnapshot,
        overlay: EditOverlay,
        temp_store: TempStore,
    ) -> None:
        self._snapshot = snapshot
        self._overlay = overlay
        self._temp_store = temp_store

    def try_compile(
        self,
        formula: str,
        source_row: int | None = None,
    ) -> CompiledFormula | None:
        """Compile `formula` into a Polars `pl.Expr`, or return `None` if not vectorizable.

        If `source_row` is provided (e.g. from `auto_fill`), relative cell references must
        match `source_row` (same-row relative formula); if `source_row is None` (column
        expression mode), any relative cell reference maps to its column in the current row.
        """
        try:
            normalized = preprocess_calc_formula(formula)
            tree = ast.parse(normalized, mode="eval")
        except Exception:  # noqa: BLE001
            return None

        referenced: list[str] = []
        seen_cols: set[str] = set()

        def _is_computed_numeric_ast(ast_node: ast.AST) -> bool:
            if isinstance(ast_node, ast.BinOp) and not isinstance(ast_node.op, ast.BitAnd):
                return True
            if isinstance(ast_node, ast.UnaryOp) and isinstance(
                ast_node.op, (ast.UAdd, ast.USub)
            ):
                return True
            if isinstance(ast_node, ast.Call) and isinstance(ast_node.func, ast.Name):
                canon_fn = _FUNC_ALIASES.get(ast_node.func.id.upper())
                if canon_fn in ("ROUND", "ABS", "LEN"):
                    return True
            return False

        def _cmp_num_expr(ast_node: ast.AST, e: pl.Expr) -> pl.Expr:
            if (
                isinstance(ast_node, ast.Constant)
                and isinstance(ast_node.value, (int, float))
                and not isinstance(ast_node.value, bool)
            ):
                return pl.lit(float(ast_node.value))
            if _is_computed_numeric_ast(ast_node):
                return e.cast(pl.Float64, strict=False)
            return pl.coalesce([e.cast(pl.Float64, strict=False), build_parse_float_expr(e)])

        def _arith_num_expr(ast_node: ast.AST, e: pl.Expr) -> pl.Expr:
            if isinstance(ast_node, ast.Constant):
                if isinstance(ast_node.value, bool):
                    return pl.lit(1.0 if ast_node.value else 0.0)
                if isinstance(ast_node.value, (int, float)):
                    return pl.lit(float(ast_node.value))
                if ast_node.value is None or ast_node.value == "":
                    return pl.lit(0.0)
            if _is_computed_numeric_ast(ast_node):
                return e.cast(pl.Float64, strict=False)
            s = e.cast(pl.String, strict=False)
            is_blank = e.is_null() | (s.str.strip_chars().str.len_chars() == 0)
            parsed = pl.coalesce([e.cast(pl.Float64, strict=False), build_parse_float_expr(e)])
            return pl.when(is_blank).then(0.0).otherwise(parsed)

        def _str_expr(e: pl.Expr) -> pl.Expr:
            return e.cast(pl.String, strict=False).fill_null("")

        def _compile(node: ast.AST) -> pl.Expr | None:
            if isinstance(node, ast.Expression):
                return _compile(node.body)
            if isinstance(node, ast.Constant):
                return pl.lit(node.value)
            if isinstance(node, ast.Name):
                up = node.id.upper()
                if up in ("TRUE", "WAHR"):
                    return pl.lit(True)
                if up in ("FALSE", "FALSCH"):
                    return pl.lit(False)
                return None
            if isinstance(node, ast.UnaryOp):
                inner = _compile(node.operand)
                if inner is None:
                    return None
                if isinstance(node.op, ast.UAdd):
                    return _arith_num_expr(node.operand, inner)
                if isinstance(node.op, ast.USub):
                    return -_arith_num_expr(node.operand, inner)
                if isinstance(node.op, ast.Not):
                    return ~inner.cast(pl.Boolean, strict=False)
                return None
            if isinstance(node, ast.BinOp):
                left = _compile(node.left)
                right = _compile(node.right)
                if left is None or right is None:
                    return None
                if isinstance(node.op, ast.BitAnd):
                    return pl.concat_str([_str_expr(left), _str_expr(right)])
                ln = _arith_num_expr(node.left, left)
                rn = _arith_num_expr(node.right, right)
                if isinstance(node.op, ast.Add):
                    return ln + rn
                if isinstance(node.op, ast.Sub):
                    return ln - rn
                if isinstance(node.op, ast.Mult):
                    return ln * rn
                if isinstance(node.op, ast.Div):
                    return pl.when(rn != 0).then(ln / rn).otherwise(None)
                if isinstance(node.op, ast.Pow):
                    return ln.pow(rn)
                return None
            if isinstance(node, ast.Compare):
                if len(node.ops) != 1:
                    return None
                left = _compile(node.left)
                right = _compile(node.comparators[0])
                if left is None or right is None:
                    return None
                op = node.ops[0]
                is_str_cmp = (
                    isinstance(node.left, ast.Constant) and isinstance(node.left.value, str)
                ) or (
                    isinstance(node.comparators[0], ast.Constant)
                    and isinstance(node.comparators[0].value, str)
                )
                a, b = (_str_expr(left), _str_expr(right)) if is_str_cmp else (
                    _cmp_num_expr(node.left, left),
                    _cmp_num_expr(node.comparators[0], right),
                )
                if isinstance(op, ast.Eq):
                    return a == b
                if isinstance(op, ast.NotEq):
                    return a != b
                if isinstance(op, ast.Lt):
                    return a < b
                if isinstance(op, ast.LtE):
                    return a <= b
                if isinstance(op, ast.Gt):
                    return a > b
                if isinstance(op, ast.GtE):
                    return a >= b
                return None
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                fname = node.func.id
                if fname == "__CELL__":
                    col_l = str(ast.literal_eval(node.args[0]))
                    row_num = int(ast.literal_eval(node.args[1]))
                    abs_r = bool(ast.literal_eval(node.args[3]))
                    c_idx = parse_excel_col_name(col_l)
                    if c_idx < 0 or c_idx >= len(self._snapshot.columns):
                        return None
                    if abs_r:
                        scalar = _read_single_cell(
                            c_idx,
                            row_num - 1,
                            self._snapshot,
                            self._overlay,
                            self._temp_store,
                        )
                        return pl.lit(scalar)
                    if source_row is not None and (row_num - 1) != source_row:
                        return None
                    cid = self._snapshot.columns[c_idx].col_id
                    if cid not in seen_cols:
                        seen_cols.add(cid)
                        referenced.append(cid)
                    return pl.col(cid)

                if fname == "__RANGE__":
                    # Range aggregates inside a row formula fall back to batch evaluation
                    return None

                canon = _FUNC_ALIASES.get(fname.upper())
                if canon is None:
                    return None

                compiled_args: list[pl.Expr] = []
                for arg in node.args:
                    ce = _compile(arg)
                    if ce is None:
                        return None
                    compiled_args.append(ce)

                if canon == "IF" and len(compiled_args) >= 2:
                    otherwise_expr = compiled_args[2] if len(compiled_args) > 2 else pl.lit(None)
                    return (
                        pl.when(compiled_args[0].fill_null(False))
                        .then(compiled_args[1])
                        .otherwise(otherwise_expr)
                    )
                if canon == "ROUND" and compiled_args:
                    digits = (
                        int(ast.literal_eval(node.args[1]))
                        if len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
                        else 0
                    )
                    return _arith_num_expr(node.args[0], compiled_args[0]).round(digits)
                if canon == "ABS" and compiled_args:
                    return _arith_num_expr(node.args[0], compiled_args[0]).abs()
                if canon == "LEFT" and len(compiled_args) >= 1:
                    n = (
                        int(ast.literal_eval(node.args[1]))
                        if len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
                        else 1
                    )
                    return _str_expr(compiled_args[0]).str.slice(0, max(0, n))
                if canon == "RIGHT" and len(compiled_args) >= 1:
                    n = (
                        int(ast.literal_eval(node.args[1]))
                        if len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
                        else 1
                    )
                    return _str_expr(compiled_args[0]).str.tail(max(0, n))
                if canon == "MID" and len(compiled_args) >= 3:
                    if not (
                        isinstance(node.args[1], ast.Constant)
                        and isinstance(node.args[2], ast.Constant)
                    ):
                        return None
                    start = max(1, int(ast.literal_eval(node.args[1]))) - 1
                    length = max(0, int(ast.literal_eval(node.args[2])))
                    return _str_expr(compiled_args[0]).str.slice(start, length)
                if canon == "LEN" and compiled_args:
                    return _str_expr(compiled_args[0]).str.len_chars()
                if canon == "TRIM" and compiled_args:
                    return _str_expr(compiled_args[0]).str.strip_chars()
                if canon == "UPPER" and compiled_args:
                    return _str_expr(compiled_args[0]).str.to_uppercase()
                if canon == "LOWER" and compiled_args:
                    return _str_expr(compiled_args[0]).str.to_lowercase()
                if canon == "CONCAT" and compiled_args:
                    return pl.concat_str([_str_expr(e) for e in compiled_args])
                if canon == "REPLACE" and len(node.args) == 3:
                    if isinstance(node.args[1], ast.Constant) and isinstance(
                        node.args[2], ast.Constant
                    ):
                        old_s = str(node.args[1].value)
                        new_s = str(node.args[2].value)
                        return _str_expr(compiled_args[0]).str.replace_all(
                            old_s, new_s, literal=True
                        )
                if canon == "AND" and compiled_args:
                    res = compiled_args[0].cast(pl.Boolean, strict=False)
                    for e in compiled_args[1:]:
                        res = res & e.cast(pl.Boolean, strict=False)
                    return res
                if canon == "OR" and compiled_args:
                    res = compiled_args[0].cast(pl.Boolean, strict=False)
                    for e in compiled_args[1:]:
                        res = res | e.cast(pl.Boolean, strict=False)
                    return res
                if canon == "NOT" and compiled_args:
                    return ~compiled_args[0].cast(pl.Boolean, strict=False)
                return None

            return None

        expr = _compile(tree)
        if expr is None:
            return None
        return CompiledFormula(expr=expr, referenced_col_ids=tuple(referenced))


# ---------------------------------------------------------------------------
# Polars & Python Column Expression Evaluators (Preview + Streaming Apply)
# ---------------------------------------------------------------------------


def _build_polars_expr_from_text(
    expr_text: str,
    columns: Sequence[ColumnRef],
) -> tuple[pl.Expr, tuple[str, ...]]:
    """Evaluate a user Polars expression string with `c("Name")` & `col_A` helpers."""
    by_name = {col.name: col.col_id for col in columns}
    by_id = {col.col_id: col.col_id for col in columns}
    by_letter = {excel_col_name(i): col.col_id for i, col in enumerate(columns)}
    used_ids: list[str] = []
    seen: set[str] = set()

    def _track(cid: str) -> pl.Expr:
        if cid not in seen:
            seen.add(cid)
            used_ids.append(cid)
        return pl.col(cid)

    def c(name_or_id: str) -> pl.Expr:
        if name_or_id in by_name:
            return _track(by_name[name_or_id])
        if name_or_id in by_id:
            return _track(by_id[name_or_id])
        upper = name_or_id.upper()
        if upper in by_letter:
            return _track(by_letter[upper])
        raise KeyError(t("engine.formulas.unknown_column", col=repr(name_or_id)))

    env: dict[str, Any] = {"pl": pl, "c": c, "math": math}
    for idx, col in enumerate(columns):
        letter = excel_col_name(idx)
        key = f"col_{letter}"
        env[key] = _track(col.col_id) if key in expr_text else pl.col(col.col_id)

    result = eval(expr_text, {"__builtins__": {}}, env)  # noqa: S307
    if not isinstance(result, pl.Expr):
        result = pl.lit(result)

    # Also ensure any col_X used via env is tracked
    for idx, col in enumerate(columns):
        if f"col_{excel_col_name(idx)}" in expr_text and col.col_id not in seen:
            seen.add(col.col_id)
            used_ids.append(col.col_id)

    return result, tuple(used_ids)


def _eval_python_batch(
    code_obj: Any,
    columns: Sequence[ColumnRef],
    col_data: dict[str, list[Any]],
    source_col_id: str | None,
    row_count: int,
    error_value: Any = "#FEHLER",
) -> list[Any]:
    """Evaluate a compiled Python row expression across a 65k batch safely."""
    col_names = [col.name for col in columns]
    col_letters = [excel_col_name(i) for i in range(len(columns))]
    col_lists = [col_data[col.col_id] for col in columns]
    src_vals = col_data.get(source_col_id) if source_col_id is not None else None

    safe_globals: dict[str, Any] = {
        "__builtins__": __builtins__,
        "math": math,
        "re": re,
        "datetime": datetime,
    }
    out: list[Any] = [None] * row_count
    for r in range(row_count):
        row_dict: dict[str, Any] = {}
        local_ns: dict[str, Any] = {"row": row_dict}
        for i, cname in enumerate(col_names):
            v = col_lists[i][r]
            row_dict[cname] = v
            local_ns[col_letters[i]] = v
        default_val = col_lists[0][r] if col_lists else None
        local_ns["val"] = src_vals[r] if src_vals is not None else default_val
        try:
            out[r] = eval(code_obj, safe_globals, local_ns)  # noqa: S307
        except Exception:  # noqa: BLE001
            out[r] = error_value
    return out


def _eval_batch_polars_expr(
    expr: pl.Expr,
    ref_cols: Sequence[ColumnRef],
    phys_ids: Sequence[int],
    overlay: EditOverlay,
    temp_store: TempStore,
) -> list[Any]:
    if not phys_ids:
        return []
    if ref_cols:
        col_data = read_columns_for_physical_ids(ref_cols, phys_ids, temp_store, overlay=overlay)
        series = [
            _make_polars_series(col.col_id, col_data[col.col_id], col.dtype)
            for col in ref_cols
        ]
        df = pl.DataFrame(series)
    else:
        df = pl.DataFrame({"__dummy__": pl.Series("__dummy__", [0] * len(phys_ids))})

    res_series = df.select(expr.alias("__out__"))["__out__"]
    return res_series.to_list()


def preview_expression_op(
    snapshot: TableSnapshot,
    expr_text: str,
    mode: ExpressionMode,
    source_col_id: str | None,
    sample_rows: int,
    overlay: EditOverlay,
    temp_store: TempStore,
) -> list[tuple[Any, Any]]:
    """Evaluate `expr_text` on the first `sample_rows` visible rows -> `[(before, after), ...]`."""
    n_rows = min(max(0, sample_rows), snapshot.visible_rows)
    if n_rows == 0 or not snapshot.columns:
        return []

    row_ids_path = (
        snapshot.view_row_ids_path
        if snapshot.view_row_ids_path is not None
        else snapshot.base_row_ids_path
    )
    if row_ids_path is not None:
        pids: Sequence[int] = read_row_ids_slice(row_ids_path, 0, n_rows, temp_store)
    else:
        pids = range(0, n_rows)

    before_col = (
        next((c for c in snapshot.columns if c.col_id == source_col_id), snapshot.columns[0])
        if source_col_id is not None
        else snapshot.columns[0]
    )
    before_vals = read_columns_for_physical_ids(
        (before_col,), pids, temp_store, overlay=overlay
    )[before_col.col_id]

    if mode == "calc":
        compiler = FormulaCompiler(snapshot, overlay, temp_store)
        compiled = compiler.try_compile(expr_text, source_row=None)
        if compiled is not None:
            col_map = {c.col_id: c for c in snapshot.columns}
            ref_cols = tuple(col_map[cid] for cid in compiled.referenced_col_ids)
            after_vals = _eval_batch_polars_expr(
                compiled.expr, ref_cols, pids, overlay, temp_store
            )
        else:
            after_vals = [
                evaluate_calc_formula(expr_text, snapshot, overlay, temp_store, row_shift=r)
                for r in range(n_rows)
            ]
    elif mode == "polars":
        pl_expr, ref_ids = _build_polars_expr_from_text(expr_text, snapshot.columns)
        col_map = {c.col_id: c for c in snapshot.columns}
        ref_cols = tuple(col_map[cid] for cid in ref_ids)
        after_vals = _eval_batch_polars_expr(pl_expr, ref_cols, pids, overlay, temp_store)
    elif mode == "python":
        code_obj = compile(expr_text, "<python_expr>", "eval")
        col_data = read_columns_for_physical_ids(
            snapshot.columns, pids, temp_store, overlay=overlay
        )
        after_vals = _eval_python_batch(
            code_obj,
            snapshot.columns,
            col_data,
            source_col_id=before_col.col_id,
            row_count=len(pids),
        )
    else:
        raise ValueError(f"Unsupported expression mode: {mode!r}")

    return list(zip(before_vals, after_vals, strict=True))


def _infer_arrow_type_from_sample(values: Sequence[Any]) -> pa.DataType:
    saw_int = False
    saw_float = False
    saw_bool = False
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            saw_bool = True
        elif isinstance(v, int):
            saw_int = True
        elif isinstance(v, float):
            saw_float = True
        else:
            return pa.string()
    if saw_bool and not (saw_int or saw_float):
        return pa.bool_()
    if saw_float:
        return pa.float64()
    if saw_int:
        return pa.int64()
    return pa.string()


def _arrow_to_polars(arrow_type: pa.DataType) -> pl.DataType:
    if pa.types.is_int64(arrow_type):
        return pl.Int64()
    if pa.types.is_float64(arrow_type):
        return pl.Float64()
    if pa.types.is_boolean(arrow_type):
        return pl.Boolean()
    return pl.String()


def _values_to_arrow_array(values: Sequence[Any], arrow_type: pa.DataType) -> pa.Array:
    if pa.types.is_string(arrow_type):
        coerced = [None if v is None else (v if isinstance(v, str) else str(v)) for v in values]
        return pa.array(coerced, type=pa.string())
    if pa.types.is_float64(arrow_type):
        coerced = [None if v is None else float(v) for v in values]
        return pa.array(coerced, type=pa.float64())
    if pa.types.is_int64(arrow_type):
        coerced = [None if v is None else int(v) for v in values]
        return pa.array(coerced, type=pa.int64())
    if pa.types.is_boolean(arrow_type):
        coerced = [None if v is None else bool(v) for v in values]
        return pa.array(coerced, type=pa.bool_())
    return pa.array(values, type=arrow_type)


def apply_expression_column_op(
    snapshot: TableSnapshot,
    target_col_name: str,
    overwrite_col_id: str | None,
    expr_text: str,
    mode: ExpressionMode,
    only_visible: bool,
    overlay: EditOverlay,
    temp_store: TempStore,
    cancel: CancelToken | None = None,
    progress: ProgressCallback = noop_progress,
) -> tuple[tuple[ColumnRef, ...], EditOverlay]:
    """Compute a new or overwritten column in 65k-row batches into a new sidecar Arrow file."""
    col_map = {c.col_id: c for c in snapshot.columns}
    if overwrite_col_id is not None and overwrite_col_id not in col_map:
        raise KeyError(f"Unknown column id: {overwrite_col_id!r}")

    overwrite_col = col_map[overwrite_col_id] if overwrite_col_id is not None else None
    target_col_id = (
        overwrite_col.col_id if overwrite_col is not None else f"col_{uuid.uuid4().hex[:12]}"
    )
    physical_name = overwrite_col.physical_name if overwrite_col is not None else target_col_id

    # Compile expression once up front
    pl_expr: pl.Expr | None = None
    ref_cols: tuple[ColumnRef, ...] = ()
    py_code: Any = None

    if mode == "calc":
        compiler = FormulaCompiler(snapshot, overlay, temp_store)
        compiled = compiler.try_compile(expr_text, source_row=None)
        if compiled is not None:
            pl_expr = compiled.expr
            ref_cols = tuple(col_map[cid] for cid in compiled.referenced_col_ids)
    elif mode == "polars":
        pl_expr, ref_ids = _build_polars_expr_from_text(expr_text, snapshot.columns)
        ref_cols = tuple(col_map[cid] for cid in ref_ids)
    elif mode == "python":
        py_code = compile(expr_text, "<python_expr>", "eval")
    else:
        raise ValueError(f"Unsupported expression mode: {mode!r}")

    # Optional visible-row mask when `only_visible=True` and filter is active
    vis_mask: np.ndarray | None = None
    if only_visible and snapshot.view_row_ids_path is not None and snapshot.physical_row_count > 0:
        from csv_editor.engine.operations import _build_pid_membership

        vis_mask, _ = _build_pid_membership(
            snapshot.view_row_ids_path,
            snapshot.visible_rows,
            snapshot.physical_row_count,
            temp_store,
            cancel=cancel,
        )

    phys_count = snapshot.physical_row_count
    num_batches = (phys_count + BATCH_SIZE - 1) // BATCH_SIZE if phys_count > 0 else 0
    sidecar_path: Path | None = None
    target_arrow_type: pa.DataType = pa.string()

    # Build visual-row mapping for non-vectorizable Calc formulas & collect synthetic inserted rows
    from csv_editor.engine.operations import _iter_row_id_chunks

    phys_to_vis_vrow: np.ndarray | None = None
    phys_to_base_vrow: np.ndarray | None = None
    unfiltered_snap: TableSnapshot | None = None
    inserted_vis_entries: list[tuple[int, int]] = []
    inserted_base_only_entries: list[tuple[int, int]] = []

    active_ids_path = (
        snapshot.view_row_ids_path
        if snapshot.view_row_ids_path is not None
        else snapshot.base_row_ids_path
    )
    active_row_total = (
        snapshot.visible_rows
        if snapshot.view_row_ids_path is not None
        else snapshot.total_rows
    )

    need_calc_map = mode == "calc" and pl_expr is None
    if need_calc_map and phys_count > 0 and active_ids_path is not None:
        phys_to_vis_vrow = np.full(phys_count, -1, dtype=np.int32)

    if active_ids_path is not None and active_row_total > 0:
        vpos = 0
        for chunk in _iter_row_id_chunks(active_ids_path, active_row_total, temp_store):
            if cancel is not None:
                cancel.raise_if_cancelled()
            for off_i, raw_pid in enumerate(chunk.tolist()):
                pid_i = int(raw_pid)
                vrow_i = vpos + off_i
                if pid_i >= INSERTED_ROW_BIT:
                    inserted_vis_entries.append((vrow_i, pid_i))
                elif phys_to_vis_vrow is not None and 0 <= pid_i < phys_count:
                    phys_to_vis_vrow[pid_i] = vrow_i
            vpos += int(chunk.size)

    if not only_visible and snapshot.view_row_ids_path is not None:
        vis_ins_set = {pid_i for _, pid_i in inserted_vis_entries}
        unfiltered_snap = replace(
            snapshot, view_row_ids_path=None, visible_rows=snapshot.total_rows
        )
        if need_calc_map and phys_count > 0:
            phys_to_base_vrow = np.full(phys_count, -1, dtype=np.int32)
        if snapshot.base_row_ids_path is not None or need_calc_map:
            bpos = 0
            for chunk in _iter_row_id_chunks(
                snapshot.base_row_ids_path, snapshot.total_rows, temp_store
            ):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                for off_i, raw_pid in enumerate(chunk.tolist()):
                    pid_i = int(raw_pid)
                    brow_i = bpos + off_i
                    if pid_i >= INSERTED_ROW_BIT:
                        if pid_i not in vis_ins_set:
                            inserted_base_only_entries.append((brow_i, pid_i))
                    elif phys_to_base_vrow is not None and 0 <= pid_i < phys_count:
                        phys_to_base_vrow[pid_i] = brow_i
                bpos += int(chunk.size)

    progress(0, t("engine.formulas.start", name=target_col_name))

    if phys_count > 0:
        sidecar_path = temp_store.next_path(prefix="sidecar", suffix=".arrow")
        writer: ManagedIpcWriter | None = None
        schema: pa.Schema | None = None
        try:
            for b_idx in range(num_batches):
                if cancel is not None:
                    cancel.raise_if_cancelled()

                b_start = b_idx * BATCH_SIZE
                expected = min(BATCH_SIZE, phys_count - b_start)
                pids = range(b_start, b_start + expected)

                if pl_expr is not None:
                    vals = _eval_batch_polars_expr(pl_expr, ref_cols, pids, overlay, temp_store)
                elif mode == "python":
                    col_data = read_columns_for_physical_ids(
                        snapshot.columns, pids, temp_store, overlay=overlay
                    )
                    vals = _eval_python_batch(
                        py_code,
                        snapshot.columns,
                        col_data,
                        source_col_id=overwrite_col_id,
                        row_count=expected,
                    )
                else:
                    if phys_to_vis_vrow is None:
                        vals = [
                            evaluate_calc_formula(
                                expr_text, snapshot, overlay, temp_store, row_shift=r
                            )
                            for r in range(b_start, b_start + expected)
                        ]
                    else:
                        vals = [None] * expected
                        orig_fallback: list[Any] | None = None
                        for i in range(expected):
                            pid_i = b_start + i
                            vrow_i = int(phys_to_vis_vrow[pid_i])
                            if vrow_i >= 0:
                                vals[i] = evaluate_calc_formula(
                                    expr_text, snapshot, overlay, temp_store, row_shift=vrow_i
                                )
                            elif (
                                not only_visible
                                and phys_to_base_vrow is not None
                                and unfiltered_snap is not None
                                and int(phys_to_base_vrow[pid_i]) >= 0
                            ):
                                vals[i] = evaluate_calc_formula(
                                    expr_text,
                                    unfiltered_snap,
                                    overlay,
                                    temp_store,
                                    row_shift=int(phys_to_base_vrow[pid_i]),
                                )
                            elif overwrite_col is not None:
                                if orig_fallback is None:
                                    orig_fallback = read_columns_for_physical_ids(
                                        (overwrite_col,), pids, temp_store, overlay=overlay
                                    )[overwrite_col.col_id]
                                vals[i] = orig_fallback[i]

                # Preserve non-visible rows if `only_visible=True`
                if vis_mask is not None:
                    sub_mask = vis_mask[b_start : b_start + expected]
                    if not np.all(sub_mask):
                        if overwrite_col is not None:
                            orig_vals = read_columns_for_physical_ids(
                                (overwrite_col,), pids, temp_store, overlay=overlay
                            )[overwrite_col.col_id]
                        else:
                            orig_vals = [None] * expected
                        for i in range(expected):
                            if not sub_mask[i]:
                                vals[i] = orig_vals[i]

                if writer is None:
                    target_arrow_type = _infer_arrow_type_from_sample(vals)
                    schema = pa.schema([pa.field(physical_name, target_arrow_type)])
                    writer = temp_store.create_writer(sidecar_path, schema)

                assert schema is not None
                sidecar_path, schema, writer, target_arrow_type = safe_values_to_sidecar_batch(
                    vals,
                    physical_name,
                    sidecar_path,
                    schema,
                    writer,
                    target_arrow_type,
                    temp_store,
                    cancel=cancel,
                )

                pct = min(99, int(((b_idx + 1) * 100) // max(num_batches, 1)))
                progress(pct, t("engine.formulas.progress", name=target_col_name, pct=pct))
        except BaseException:
            if writer is not None:
                writer.abort()
            else:
                temp_store.remove_file(sidecar_path)
            raise
        else:
            if writer is not None:
                writer.close()

    # Evaluate synthetic inserted rows (`pid >= INSERTED_ROW_BIT`) into `cur_overlay`
    inserted_updates: dict[int, Any] = {}

    def _eval_inserted_group(
        entries: list[tuple[int, int]],
        eval_snap: TableSnapshot,
    ) -> None:
        if not entries:
            return
        for start_i in range(0, len(entries), BATCH_SIZE):
            if cancel is not None:
                cancel.raise_if_cancelled()
            sub = entries[start_i : start_i + BATCH_SIZE]
            ins_pids = [pid_i for _, pid_i in sub]
            if pl_expr is not None:
                ins_vals = _eval_batch_polars_expr(
                    pl_expr, ref_cols, ins_pids, overlay, temp_store
                )
            elif mode == "python":
                col_data = read_columns_for_physical_ids(
                    snapshot.columns, ins_pids, temp_store, overlay=overlay
                )
                ins_vals = _eval_python_batch(
                    py_code,
                    snapshot.columns,
                    col_data,
                    source_col_id=overwrite_col_id,
                    row_count=len(ins_pids),
                )
            else:
                ins_vals = [
                    evaluate_calc_formula(
                        expr_text, eval_snap, overlay, temp_store, row_shift=vrow_i
                    )
                    for vrow_i, _ in sub
                ]
            for (_, pid_i), val_i in zip(sub, ins_vals, strict=True):
                inserted_updates[pid_i] = val_i

    _eval_inserted_group(inserted_vis_entries, snapshot)
    if not only_visible and inserted_base_only_entries and unfiltered_snap is not None:
        _eval_inserted_group(inserted_base_only_entries, unfiltered_snap)

    if phys_count == 0 and inserted_updates:
        target_arrow_type = _infer_arrow_type_from_sample(list(inserted_updates.values()))

    cur_overlay = overlay
    if overwrite_col is not None:
        if only_visible:
            cur_overlay = cur_overlay.without_physical_edits(overwrite_col.col_id, phys_count)
        else:
            cur_overlay = cur_overlay.without_columns([overwrite_col.col_id])
        if inserted_updates:
            cur_overlay = cur_overlay.with_edits({overwrite_col.col_id: inserted_updates})
        new_ref = replace(
            overwrite_col,
            name=target_col_name or overwrite_col.name,
            ipc_path=sidecar_path,
            physical_name=physical_name,
            dtype=_arrow_to_polars(target_arrow_type),
            is_date=False,
        )
        new_cols = tuple(
            new_ref if c.col_id == overwrite_col.col_id else c for c in snapshot.columns
        )
    else:
        if inserted_updates:
            cur_overlay = cur_overlay.with_edits({target_col_id: inserted_updates})
        new_ref = ColumnRef(
            col_id=target_col_id,
            name=target_col_name,
            ipc_path=sidecar_path,
            physical_name=physical_name,
            dtype=_arrow_to_polars(target_arrow_type),
        )
        new_cols = (*snapshot.columns, new_ref)

    progress(100, t("engine.formulas.done", name=new_ref.name))
    return new_cols, cur_overlay
