# PolarsGrid — High-Performance CSV Editor

A fast desktop CSV editor (**Python + PySide6 + Polars + PyArrow**) inspired by LibreOffice Calc, built for large files (**1M–10M+ rows, up to 5 GB**) on **Windows and Linux**.

## Key Features

- **Adaptive Memory Engine (Eco / Auto / Turbo):** Processes data in fixed `65,536`-row Arrow batches with O(1) 60 FPS scrolling. Uses RAM-first caching within the configured budget and automatically spills to LZ4-compressed temporary Arrow IPC files when needed (Eco mode stays `< 750 MB` RSS).
- **Fault-Tolerant Import, Export & Mojibake Repair:** Auto-detects encoding (`UTF-8`, `UTF-8-SIG`, `CP1252`, `UTF-16`, fault-tolerant `errors="replace"`), delimiter, quote char, mixed line endings, and jagged rows. Supports per-column type overrides, whitespace trimming, leading-zero preservation, mojibake repair, atomic saving (`Ctrl+S` / `Ctrl+Shift+S`), and new CSV creation (`Ctrl+N`).
- **Spreadsheet Editing & Formulas:** Phantom grid expansion, RFC-4180 TSV clipboard (including multi-line cells), multi-cell fill, drag/double-click autofill series, frozen columns, number/date formatting, O(1) Undo/Redo, Calc-style formula bar, and Polars/Python calculated columns (`Ctrl+E`).
- **Filtering, Sorting, Search & Bulk Ops:** Cascading column autofilter with regex (native Polars/Rust regex with automatic Python `re` fallback for lookarounds/backreferences), multi-column sorting, non-modal Find & Replace (`Ctrl+F` / `Ctrl+H`, whole table or selection only), deduplication, text transforms, text-to-columns, and live selection stats.
- **Automation, Settings & Localization:** 1-click recipe recorder (`.csvrecipe.json`) with headless CLI (`csv-editor run`), persistent user defaults, and switchable **German / English** UI via extensible `locales/*.json` files.

## Quick Start

```bash
# With uv (recommended)
uv sync --extra dev
uv run csv-editor
uv run csv-editor path/to/file.csv   # optional direct open (or drag & drop)
```

Or with `pip`:

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
csv-editor
```

## Key Shortcuts

| Shortcut | Action |
| :--- | :--- |
| `Ctrl+N` / `Ctrl+O` | New CSV / Open CSV (Import Wizard) |
| `Ctrl+S` / `Ctrl+Shift+S` | Save (original dialect) / Export & Save As… |
| `Ctrl+Z` / `Ctrl+Y` | Undo / Redo |
| `Ctrl+C` / `Ctrl+X` / `Ctrl+V` | RFC-4180 TSV Copy / Cut / Paste |
| `F2` / `Ctrl+Enter` / `Alt+Enter` | Edit cell / Fill selection / Insert newline in cell |
| `Del` / `Ctrl+-` / `Ctrl++` | Clear selection / Delete rows / Insert rows |
| `Ctrl+D` / `Ctrl+R` | Fill Down / Fill Right |
| `Alt+Down` | Open column AutoFilter dialog |
| `Ctrl+F` / `Ctrl+H` | Find / Replace (table or selection) |
| `Ctrl+G` / `Ctrl+E` | Go to Row/Cell / Calculated Column (Polars & Python) |
| `Ctrl+Arrows` / `Home` / `End` | Jump to block or table bounds (add `Shift` to extend selection) |

## Testing & Linting

```bash
uv run pytest
TORTURE_ROWS=5000000 uv run pytest tests/test_memory_and_scale.py -v
uv run ruff check .
```

## Standalone Build (PyInstaller)

```powershell
# Windows
uv run pyinstaller --noconfirm --windowed --name csv-editor --collect-all polars --collect-all pyarrow --add-data "src/csv_editor/locales;csv_editor/locales" src/csv_editor/main.py
```

```bash
# Linux
uv run pyinstaller --noconfirm --windowed --name csv-editor --collect-all polars --collect-all pyarrow --add-data "src/csv_editor/locales:csv_editor/locales" src/csv_editor/main.py
```
