# Architektur- & Implementierungs-Fahrplan: High-Performance CSV-Editor (1M–10M+ Zeilen)

> **Zielsystem & harte Rahmenbedingungen (Dual-Target-Architektur)**
> - **Dateigrößen:** Typisch < 2 GB, Spitze bis **5 GB** (1M bis 10M+ Zeilen, 10–50+ Spalten).
> - **Profil A – 8 GB System-RAM (`"eco"`):** Eigenes RAM-Budget der App: **Ziel < 400 MB im Normalbetrieb, striktes Maximum < 750 MB unter Volllast** durch enges Block-Budget (`128 MB`) und sofortiges LZ4-Disk-Spilling.
> - **Profil B – 16–32 GB Workstations & Amazon WorkSpaces mit langsamer Disk (`"auto"` / `"turbo"`):** **RAM-First (Write-Back)** – innerhalb des freien RAM-Budgets entstehen **0 Bytes Temp-Disk-Writes**; erst bei Überlauf lagert `TempStore` kalte Blöcke automatisch LZ4-komprimiert auf Disk aus (**Spill-to-Disk**).
> - **Plattformen:** **Windows & Linux** (identische Codebasis, strikte Vermeidung von Windows-`mmap`-Dateisperren `[WinError 32]`, atomares Speichern per Temp-Datei + `os.replace()`).
> - **Bedienreferenz:** LibreOffice Calc (Import-Assistent, intensives Zell-/Bereichs-Editieren, Auto-Fill-Kästchen, Copy/Paste, Autofilter, Massen-Löschen, Formelleiste `=A2*B2` + Python/Polars-Ausdrücke).
> - **Entwicklungsmodus:** Phasenweise KI-gestützte Umsetzung über stabile Schnittstellen-Verträge.

---

## 0. Dauerhafter System-Kontext für ausführende KI-Modelle (`AGENTS.md`)

> **Status im Workspace:** Die verbindlichen Projekt-Regeln liegen stets aktuell in [AGENTS.md](file:///home/luis/Documents/csv_editor/AGENTS.md) im Projekt-Root und werden automatisch geladen (siehe dort für die Dual-Target-Regeln zu `TempStore`-Kapselung, `65.536`-Zeilen-Block-Architektur, LZ4-Spillover und atomarem CSV-Export).

---

## 1. Architektur-Review & Hybride Speicherschicht

### 1.1 Stack-Bewertung: Ein Tool für „5 GB auf 8 GB RAM“ UND „Amazon WorkSpaces mit langsamer Disk“
Der Stack (**Python 3.11+ / PySide6 / Polars / PyArrow**) löst zwei gegensätzliche Praxis-Engpässe in **einer einzigen gemeinsamen Engine**:

* **Warum naives Polars (`pl.read_csv` / monolithisches `.collect()`) scheitert:** Auf einem 8-GB-PC sprengt eine 5-GB-Text-CSV sofort den Arbeitsspeicher; selbst auf 16-GB-Maschinen erzeugt monolithisches Laden mit anschließender Typkonvertierung unnötige doppelte RAM-Spitzen (3,5–5× Dateigröße).
* **Warum reines Disk-Write-Through auf Amazon WorkSpaces / VDI ausbremst:** Standard-Cloud-Volumes (z. B. gedrosseltes EBS mit ~125 MB/s / 3.000 IOPS plus Windows-Defender-Echtzeitscan auf `%TEMP%`) machen unnötiges Schreiben unkomprimierter Multi-GB-Temp-Dateien zum Hauptflaschenhals, obwohl oft 6–20 GB schneller RAM frei sind.
* **Die Lösung – Hybrider Spillable `TempStore` (`RecordBatch` = 65.536 Zeilen, RAM-First + LZ4-Spillover):**
  Alle Datenströme (Basis-Import, `UInt32`-RowIndex, berechnete Sidecar-Spalten) laufen durch `TempStore.create_writer()` in festen Blöcken à `65_536` Zeilen:
  * **Im `"auto"`/`"turbo"`-Modus (viel freier RAM):** Blöcke bleiben direkt im byte-budgetierten RAM-Store (`0 Bytes` Schreibzugriff auf `%TEMP%`!). Erst wenn das Budget überschritten wird, lagert der Store die ältesten Datenblöcke automatisch mit **`LZ4`-Kompression** (~60–80 % kleiner, > 2 GB/s C++-Durchsatz) auf Disk aus.
  * **Im `"eco"`-Modus (8-GB-Laptop, 128 MB Budget):** Blöcke jenseits des 128-MB-Puffers fließen sofort LZ4-komprimiert in `.arrow`-Dateien auf Disk -> Gesamt-RSS bleibt garantiert **< 750 MB**, selbst bei 5-GB-Dateien!
  * **O(1)-Zufallszugriff für das Scrollen:** Sowohl im RAM als auch in LZ4-komprimierten Arrow-IPC-Dateien liefert `get_batch(9_500_000 // 65_536)` in **O(1) (~0,1–2 ms)** exakt den angeforderten 65k-Block.

```mermaid
flowchart LR
    CSV["Roh-CSV (bis 5 GB, kaputtes Encoding, Mixed EOL)"] -->|"65k-Batch Stream (Polars collect_batches / C-csv)"| STORE["Spillable TempStore (RAM-First innerhalb Budget)"]
    STORE <-->|"Nur bei Budget-Überlauf: LZ4 .arrow"| DISK["Session-Temp-Disk (LZ4 Arrow IPC)"]
    STORE -->|"O(1) Batch-Zugriff + Projektion"| ENGINE["CsvEngine (Snapshot + RowIndex + Sidecars)"]
    ENGINE -->|"1.024-Zeilen-Seiten (reine Python-Listen)"| CACHE["LRU PageCache (8–64 Seiten)"]
    OVERLAY["EditOverlay (Zell-Edits im RAM < 100k Zellen)"] --> MODEL["VirtualCsvTableModel (QAbstractTableModel)"]
    CACHE --> MODEL
    MODEL -->|"60 FPS (< 1 µs / Zelle)"| VIEW["SpreadsheetTableView (QTableView + FillHandle)"]
```

### 1.2 Speicherschonende Undo/Redo-Strategie bei 10M+ Zeilen
Vollkopien auf Disk (5 GB pro Klick) wären zu langsam und würden die SSD füllen; Vollkopien im RAM sprengen 8 GB sofort. Stattdessen nutzen wir eine **dreistufige unveränderliche `TableSnapshot`-Architektur**:

1. **Stufe 1 – `EditOverlay` (In-Memory Copy-on-Write für manuelles Editieren):**
   Einzelzell-Edits, Bereichs-Überschreiben, kurzes Auto-Fill und Copy/Paste (< 100.000 geänderte Zellen) landen in einer schlanken Overlay-Struktur `dict[col_id, dict[physical_row_id, value]]`.
   * *Kosten:* **0 ms Disk-I/O**, wenige KB bis wenige MB RAM, sofortiges Undo/Redo in **< 1 ms**.
   * Überschreitet ein Paste/Auto-Fill `100_000` Zellen, wird die betroffene Spalte automatisch in Stufe 3 (Spalten-Sidecar) überführt.
2. **Stufe 2 – `RowIndex` (`UInt32`-Zeilenvektor für Lösch-, Filter- & Sortier-Operationen):**
   Jede physische Zeile hat eine implizite `UInt32`-ID (`0 .. N-1`; bis 2,14 Mrd. Zeilen; neu eingefügte Leerzeilen erhalten IDs ab `0x8000_0000`).
   * Werden bei 10M Zeilen z. B. **4 Millionen gefilterte Zeilen gelöscht**, jede n-te Zeile entfernt oder Duplikate gelöscht, wird **keine einzige String-Spalte neu geschrieben**!
   * Es wird lediglich der Vektor der verbleibenden `UInt32`-Zeilen-IDs (`6M × 4 Byte = 24 MB`) als kompakte Datei `rows_0004.arrow` abgelegt.
   * *Kosten:* Löschen von Millionen Zeilen dauert **< 0,5 s**, Undo stellt in **0,1 ms** den Zeiger auf den vorherigen `TableSnapshot` wieder her!
3. **Stufe 3 – Spalten-Sidecar-IPC (`ColumnRef` für Berechnungen & Spalten-Transformationen):**
   Jede Spalte im `TableSnapshot` verweist über ein `ColumnRef(col_id, display_name, ipc_path, physical_name, dtype)` auf genau die `.arrow`-Datei, in der ihre Daten liegen.
   * **Spalte umbenennen / verschieben / löschen:** Reines Metadaten-Update im `TableSnapshot` (**0 Bytes I/O, 0,01 ms**).
   * **Neue berechnete Spalte / Formel auf 10M Zeilen / Trimmen / Suchen & Ersetzen in Spalte B:** Es wird **nur diese eine geänderte Spalte** (~80–150 MB statt 5 GB!) in eine neue Sidecar-Datei `sidecar_0005.arrow` geschrieben (identische 65.536er Batch-Teilung wie `base_0000.arrow`).
4. **Ref-Counted Temp Garbage Collector:**
   Der `UndoManager` hält maximal `MAX_UNDO = 25` Snapshots. Fällt ein alter Snapshot unten aus dem Stack (oder wird bei neuem Edit der Redo-Zweig verworfen), prüft der `TempStore`, auf welche `.arrow`-Dateien noch mindestens ein aktiver Snapshot verweist, schließt deren Reader und löscht verwaiste Dateien sofort von der Platte.

### 1.3 Thread-Sicherheit (Qt <-> Polars/PyArrow) & Windows-Spezifika
* **Unveränderliche Snapshots (Copy-on-Write):** Die GUI liest immer einen eingefrorenen `ViewState`. Hintergrund-Worker (`QRunnable` im `QThreadPool`) mutieren niemals Strukturen, auf die die GUI zugreift, sondern erzeugen im Hintergrund neue `.arrow`-Sidecars / `RowIndex`-Dateien und übergeben am Ende per `Qt.QueuedConnection`-Signal ein fertiges neues `TableSnapshot`-Objekt an den Main-Thread.
* **Viewport-Nachladen ohne Ruckler:** Bei einem Cache-Miss in `TableModel.data()` (z. B. schnelles Ziehen des Scrollbalkens von Zeile 0 auf Zeile 8.000.000) gibt `data()` sofort `""` zurück und reiht einen entprellten (`15 ms` Debounce, LIFO – nur die aktuell sichtbare Zielseite zählt!) `PageFetchJob` ein. Sobald die 1.024 Zeilen (~2 ms von SSD) als Python-Listen vorliegen, feuert `dataChanged(topLeft, bottomRight)`. Der UI-Thread blockiert **0,0 ms** – selbst auf langsamen Netzlaufwerken.
* **Windows `[WinError 32]` Vermeidung:** Unter Windows sperrt `mmap` Dateien hart gegen Löschen. Unser `BatchStore` kapselt Dateizugriffe hinter einem kleinen Pool normaler Datei-Reader (`pa.OSFile(str(path), "rb")` + `pa.ipc.open_file`), die im `TempStore.release_unused()` deterministisch per `.close()` geschlossen werden, bevor `Path.unlink(missing_ok=True)` aufgerufen wird.

### 1.4 Fehlertolerantes CSV-Einlesen (Zwei-Gang-Architektur)
Polars’ nativer Rust-CSV-Parser ist extrem schnell, unterstützt aber **nur UTF-8 / UTF-8-lossy**, nur **einzelne EOL-Bytes** (`\n` inkl. `\r\n`, aber **kein** klassisches `\r` oder gemischte `\r` + `\n`) und bricht bei **unescaped Quotes** (`24" Monitor`) häufig mit `ComputeError` ab. Deshalb nutzt der Importer zwei Gänge:

1. **Sniffer (`sniff_csv`, erste 256 KB):**
   * **Encoding:** Prüft BOM (`UTF-8-SIG`, `UTF-16LE/BE`), testet inkrementelles UTF-8 (`codecs.getincrementaldecoder("utf-8")().decode(sample, final=False)` – wichtig, damit ein genau an der 256-KB-Grenze abgeschnittener Umlaut nicht fälschlich als kaputtes UTF-8 gewertet wird!) und nutzt sonst `charset-normalizer` mit Vorzug für `cp1252` bei westeuropäischen Sonderzeichen (`€`, `–`, `äöüß`).
   * **Zeilenenden (`\r\n`, `\n`, `\r`, `mixed`):** Quote-bewusste Zählung außerhalb von Anführungszeichen.
   * **Trennzeichen & Quote-Char:** Bewertet Kandidaten (`[";", ",", "\t", "|"]` × `['"', "'", None]`) anhand minimaler Spaltenanzahl-Varianz über die ersten 150 logischen Zeilen.
2. **Gang 1 – Turbo-Pfad (Polars nativ):**
   Nur aktiv, wenn Encoding kompatibel zu UTF-8 ist, Zeilenenden `\n` oder `\r\n` sind und Quote-Char Standard ist. Falls Polars mitten in Zeile 4.200.000 auf ein kaputtes Quote stößt, fängt der Importer den Fehler ab und schaltet nahtlos auf Gang 2 um.
3. **Gang 2 – Universeller Fehlertoleranz-Pfad (Streaming C-`_csv` -> PyArrow IPC):**
   * Streamt die Datei über einen gepufferten Binär-Wrapper (entfernt `\x00`-NUL-Bytes bzw. ersetzt sie, zählt exakte gelesene Bytes für `0–100 %` Fortschrittsanzeige!) durch `io.TextIOWrapper(..., encoding=enc, errors="replace", newline="")`.
   * `errors="replace"` wandelt jedes defekte Byte verlustfrei und absturzsicher in das Unicode-Ersatzzeichen `\ufffd` (`U+FFFD`, „Fragezeichen in Raute“) um – exakt wie LibreOffice.
   * `newline=""` (bzw. ein benutzerdefinierter EOL-Splitter bei explizitem Override im Dialog) verarbeitet `\r`, `\n`, `\r\n` **gemischt in derselben Datei** und erhält echte Zeilenumbrüche innerhalb gequoteter mehrzeiliger Zellen!
   * `csv.reader(..., strict=False)` akzeptiert unescaped Quotes mitten im Text (`24" Monitor`), füllt zu kurze Zeilen mit `None` auf und schneidet überlange Zeilen entweder ab oder legt automatisch Zusatzspalten (`Spalte_N+1`) an.
   * Sammelt je `65_536` Zeilen, inferiert Datentypen (oder lässt bei **„Alles als Text laden“** alles strikt als `pa.string()` / `pl.String`, sodass führende Nullen wie `00123` garantiert erhalten bleiben!) und schreibt direkt in `base_0000.arrow`.

### 1.5 Duale Formel- & Python-Engine (ohne Speicherpflicht, Wert-Export)
Da beim Speichern nur der berechnete Ergebniswert in der CSV landen muss, speichern wir Ergebnisse direkt als Werte (kein schwerer Abhängigkeits-Graph über 10M Zellen nötig!), bieten aber exakt den Calc-Bedienkomfort:
1. **Calc-Modus (`=...` in Zelle / Formelleiste + Auto-Fill):**
   * Spaltenköpfe zeigen `A: Spaltenname`, `B: Preis` usw.
   * Unterstützt Zellbezüge (`A2`, `$B$1`), Bereiche (`SUM(B2:B5000)` / `SUMME(B:B)`) sowie englische **und deutsche** Calc-Funktionsnamen (`IF`/`WENN`, `SUM`/`SUMME`, `AVG`/`MITTELWERT`, `ROUND`/`RUNDEN`, `LEFT`/`LINKS`, `RIGHT`/`RECHTS`, `MID`/`TEIL`, `LEN`/`LÄNGE`, `TRIM`/`GLÄTTEN`, `UPPER`/`GROSS`, `LOWER`/`KLEIN`, `CONCAT`/`VERKETTEN`, `;` oder `,` als Argumenttrenner!).
   * **Der Auto-Fill-Trick für 10M Zeilen (`FormulaCompiler`):** Zieht der Nutzer das Ausfüllkästchen (oder macht einen **Doppelklick auf das kleine Quadrat unten rechts an der Zelle**), übersetzt ein kleiner `ast`-Compiler die Zellformel `=WENN(B2>100; RUNDEN(B2*1.19; 2); 0)` automatisch in einen nativen Polars-Ausdruck `pl.when(pl.col("c1") > 100).then((pl.col("c1") * 1.19).round(2)).otherwise(0)`. Damit werden **10 Millionen Zeilen in < 0,5 Sekunden** berechnet statt in 30 Sekunden Python-Schleife!
2. **Python-/Polars-Modus (Spalten-Transformation & Skript-Ausdruck):**
   * Dialog/Leiste mit Live-Vorschau auf den ersten 20 Zeilen (`Alt -> Neu` inkl. sofortiger Fehleranzeige).
   * Akzeptiert sowohl schnelle **Polars-Ausdrücke** (`c("Preis") * 1.19`, `c("PLZ").str.zfill(5)`) als auch **reinen Python-Code** (`val.strip().split("-")[0]` oder `f"{row['Vorname']} {row['Nachname']}"`), der sicher in 65k-Blöcken mit Fortschrittsbalken und Abbruch-Button ausgeführt wird.

---

## 2. Projekt- & Modulstruktur + Schnittstellen-Verträge

> **Status im Workspace (Contract-First Scaffolding bereits angelegt):**
> `AGENTS.md`, `pyproject.toml`, die Paketstruktur unter `src/csv_editor/`, die Dataclasses in `src/csv_editor/engine/types.py`, das Methodensignatur-Skelett `src/csv_editor/engine/csv_engine.py` sowie `tools/generate_torture_csv.py` existieren bereits fertig auf der Platte. Alle nachfolgenden Phasen füllen diese stabilen Verträge aus, ohne öffentliche Signaturen umzubenennen.

### 2.1 Verzeichnisstruktur
```text
csv_editor/
├── AGENTS.md                        # Dauerhafte Architektur-Regeln für KI-Modelle
├── IMPLEMENTATION_PLAN.md           # Dieser Fahrplan
├── pyproject.toml                   # Abhängigkeiten & Tooling (uv / pip)
├── tools/
│   └── generate_torture_csv.py      # Schneller Generator für 5–10M Zeilen Test-CSVs
├── src/
│   └── csv_editor/
│       ├── __init__.py
│       ├── main.py                  # QApplication Entrypoint, Theme, Exception-Hook
│       ├── engine/                  # KEINE Qt-Abhängigkeit (100 % headless testbar!)
│       │   ├── __init__.py
│       │   ├── types.py             # Dataclasses: CsvImportConfig, ColumnRef, TableSnapshot, FilterSpec, SortSpec
│       │   ├── sniffer.py           # Auto-Erkennung: Encoding, Delimiter, EOL (\r,\n,\r\n), Quote-Char
│       │   ├── importer.py          # Zwei-Gang Streaming-CSV -> 65k-Batch Arrow IPC Writer
│       │   ├── exporter.py          # Streaming IPC + Overlay + RowIndex -> CSV Writer
│       │   ├── temp_store.py        # Session-Temp-Ordner, Windows-sicherer Reader-Pool & RefCount-GC
│       │   ├── overlay.py           # Sparse In-Memory EditOverlay + Promotion zu Sidecar ab 100k Edits
│       │   ├── formulas.py          # Calc-Formelparser (=A2*B2, WENN/SUMME), Polars-Vektorisierer & Python-Eval
│       │   ├── operations.py        # Filter, Sort, Massen-Löschen, Dedup, Text-in-Spalten, Suchen/Ersetzen
│       │   └── csv_engine.py        # Zentrale Fassade: CsvEngine inkl. Undo/Redo-Stack & Page-Fetching
│       └── ui/                      # PySide6 GUI-Schicht
│           ├── __init__.py
│           ├── workers.py           # CancelToken, TaskWorker (QRunnable), ProgressDialog, DebouncedPageFetcher
│           ├── table_model.py       # VirtualCsvTableModel (QAbstractTableModel) + LRU PageCache
│           ├── table_view.py        # SpreadsheetTableView (Fill-Handle, Multi-Overwrite, Calc TSV Copy/Paste, Freeze)
│           ├── formula_bar.py       # Calc-Formelleiste ([Zelladresse] [fx | py] [Eingabe])
│           ├── dialogs/
│           │   ├── import_wizard.py # LibreOffice-artiger CSV-Import-Dialog mit Live-Vorschau
│           │   ├── export_dialog.py # CSV-Export-Optionen (Delimiter, Encoding, EOL, Quote)
│           │   ├── autofilter.py    # Spalten-Filter-Popup (Werte-Liste, Text-/Zahlen-/Leer-Filter)
│           │   ├── sort_dialog.py   # Multi-Spalten-Sortierdialog
│           │   ├── find_replace.py  # Suchen & Ersetzen (Ctrl+F / Ctrl+H)
│           │   ├── text_to_cols.py  # „Text in Spalten“-Assistent mit Vorschau
│           │   └── python_calc.py   # Berechnete Spalte / Python-Transformation mit 20-Zeilen-Live-Vorschau
│           └── main_window.py       # MainWindow: Menüs, Toolbar, Formelleiste, Frozen-Table-Container, Statusbar
└── tests/
    ├── conftest.py
    ├── test_sniffer_and_importer.py
    ├── test_engine_editoops_undo.py
    ├── test_filter_sort_mass_ops.py
    ├── test_formulas_and_python.py
    ├── test_ui_table_and_clipboard.py
    └── test_memory_and_scale.py     # Prüft < 750 MB RSS Limit via psutil
```

### 2.2 Abhängigkeiten (`pyproject.toml`)
```toml
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "csv-editor"
version = "0.1.0"
description = "High-Performance CSV Editor (LibreOffice Calc Alternative for 10M+ Rows)"
readme = "IMPLEMENTATION_PLAN.md"
requires-python = ">=3.11"
dependencies = [
    "PySide6>=6.7.0",
    "polars>=1.20.0",
    "pyarrow>=17.0.0",
    "numpy>=1.26.0",
    "charset-normalizer>=3.3.0",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.2.0",
    "pytest-qt>=4.4.0",
    "psutil>=6.0.0",
    "ruff>=0.6.0",
    "pyinstaller>=6.10.0",
]

[project.scripts]
csv-editor = "csv_editor.main:main"

[tool.hatch.build.targets.wheel]
packages = ["src/csv_editor"]

[tool.pytest.ini_options]
testpaths = ["tests"]
qt_api = "pyside6"

[tool.ruff]
line-length = 100
target-version = "py311"
```

### 2.3 Zentrale Schnittstellen-Verträge (`src/csv_editor/engine/types.py` & `csv_engine.py`)
> **Wichtig für KI-gestützte Entwicklung:** Wenn diese Datentypen und Methodensignaturen in Phase 1 & 2 exakt so angelegt werden, passen alle späteren Dialoge und UI-Komponenten ohne Refactoring zusammen.

```python
from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal
import threading
import polars as pl

BATCH_SIZE: int = 65_536          # Feste RecordBatch-Größe aller .arrow Dateien
INSERTED_ROW_BIT: int = 1 << 31   # Physische IDs >= 2^31 kennzeichnen manuell eingefügte Zeilen
ProgressCallback = Callable[[int, str], None]  # (percent: 0..100, status_text: str) -> None


@dataclass(slots=True)
class CancelToken:
    _event: threading.Event = field(default_factory=threading.Event)
    def cancel(self) -> None: self._event.set()
    @property
    def is_cancelled(self) -> bool: return self._event.is_set()
    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise OperationCancelledError("Operation abgebrochen.")


class OperationCancelledError(Exception):
    """Wird geworfen, wenn der Nutzer eine laufende Hintergrundoperation abbricht."""


@dataclass(slots=True)
class CsvImportConfig:
    path: Path
    encoding: str = "utf-8"                              # z.B. 'utf-8', 'utf-8-sig', 'cp1252', 'iso-8859-1', 'utf-16'
    delimiter: str = ";"                                 # ',', ';', '\t', '|', oder Einzelzeichen
    quote_char: str | None = '"'                         # '"', "'", oder None (Quoting deaktiviert)
    line_terminator: Literal["auto", "\r\n", "\n", "\r"] = "auto"
    has_header: bool = True
    skip_rows: int = 0
    all_as_text: bool = False                            # True => alle Spalten strikt pl.String (erhält führende Nullen!)


@dataclass(slots=True)
class CsvExportConfig:
    path: Path
    encoding: str = "utf-8"
    delimiter: str = ";"
    quote_char: str = '"'
    line_terminator: Literal["\r\n", "\n", "\r"] = "\r\n"
    include_header: bool = True


@dataclass(slots=True)
class SniffResult:
    detected_config: CsvImportConfig
    detected_eol_display: str                            # z.B. 'CRLF (\\r\\n)', 'LF (\\n)', 'CR (\\r)', 'Gemischt'
    preview_headers: list[str]
    preview_rows: list[list[str]]                        # Erste ~100 Zeilen für den Import-Assistenten
    had_encoding_replacements: bool                      # True, falls '\ufffd' (U+FFFD) im Sample auftrat


@dataclass(frozen=True, slots=True)
class SelectionStats:
    cell_count: int
    non_empty_count: int
    numeric_count: int
    sum_val: float | None = None
    avg_val: float | None = None
    min_val: float | None = None
    max_val: float | None = None


@dataclass(frozen=True, slots=True)
class ColumnRef:
    col_id: str                 # Stabile interne UUID/ID (bleibt bei Umbenennung gleich!)
    name: str                   # Sichtbarer Spaltenname im Header
    ipc_path: Path | None       # Pfad zur .arrow Datei (None bei rein leerer neu eingefügter Spalte)
    physical_name: str          # Spaltenname innerhalb der .arrow Datei
    dtype: pl.DataType          # pl.String, pl.Int64, pl.Float64, pl.Boolean


@dataclass(frozen=True, slots=True)
class FilterCondition:
    col_id: str
    op: Literal[
        "contains", "not_contains", "equals", "not_equals", "starts_with", "ends_with", "regex",
        "gt", "gte", "lt", "lte", "between", "is_empty", "not_empty", "in_set"
    ]
    value: Any = None
    value2: Any = None
    case_sensitive: bool = False


@dataclass(frozen=True, slots=True)
class SortSpec:
    col_id: str
    descending: bool = False
    nulls_last: bool = True


@dataclass(frozen=True, slots=True)
class TableSnapshot:
    """Unveränderlicher Dokumentzustand für O(1) Undo/Redo."""
    description: str                          # Beschreibung für 'Rückgängig: <description>'
    physical_row_count: int                   # Zeilenanzahl der Basis-/Sidecar-Batches
    columns: tuple[ColumnRef, ...]            # Aktive Spalten in Anzeigereihenfolge
    base_row_ids_path: Path | None            # None => 0..physical_row_count-1; sonst Pfad zu UInt32 .arrow
    total_rows: int                           # Anzahl existierender Zeilen (vor aktivem UI-Filter)
    view_row_ids_path: Path | None            # None => identisch zu base_row_ids; sonst gefilterte/sortierte UInt32 .arrow
    visible_rows: int                         # Aktuell im Grid sichtbare Zeilenanzahl
    active_filters: tuple[FilterCondition, ...] = ()
    active_sorts: tuple[SortSpec, ...] = ()
    overlay_version: int = 0                  # Verweist auf unveränderlichen EditOverlay-Snapshot
```

**Zentrale Fassade `CsvEngine` (Methoden-Signatur-Vertrag):**
```python
class CsvEngine:
    """Thread-sichere Backend-Fassade. Alle schweren Methoden akzeptieren CancelToken & ProgressCallback."""

    # Lifecycle & I/O
    def sniff(self, path: Path, override: CsvImportConfig | None = None) -> SniffResult: ...
    def load_csv(self, cfg: CsvImportConfig, cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def export_csv(self, cfg: CsvExportConfig, only_visible: bool, cancel: CancelToken, progress: ProgressCallback) -> None: ...
    def close(self) -> None: ...  # Räumt alle Reader & Session-Temp-Dateien restlos ab

    # Schneller Viewport-Zugriff für VirtualCsvTableModel
    @property
    def current_snapshot(self) -> TableSnapshot: ...
    def fetch_page(self, start_visual_row: int, count: int, col_ids: list[str] | None = None) -> dict[str, list[Any]]: ...
    def get_cell_formula(self, visual_row: int, col_id: str) -> str | None: ...

    # Undo / Redo
    def can_undo(self) -> bool: ...
    def can_redo(self) -> bool: ...
    def undo(self) -> TableSnapshot: ...
    def redo(self) -> TableSnapshot: ...

    # Manuelles Grid-Editing (synchron < 10 ms bei kleinen Bereichen, Worker ab > 50k Zellen)
    def set_cells(self, edits: list[tuple[int, str, Any]], description: str = "Zellen bearbeiten") -> TableSnapshot: ...
    def fill_selection(self, row_slice: slice, col_ids: list[str], value_or_formula: str,
                       cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def auto_fill(self, source_rows: slice, target_rows: slice, col_ids: list[str],
                  cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def paste_tsv_block(self, start_row: int, start_col_idx: int, tsv_text: str,
                        cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def insert_rows(self, visual_row: int, count: int) -> TableSnapshot: ...
    def delete_visual_rows(self, row_ranges: list[slice], cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def rename_column(self, col_id: str, new_name: str) -> TableSnapshot: ...
    def insert_column(self, at_idx: int, name: str) -> TableSnapshot: ...
    def delete_columns(self, col_ids: list[str]) -> TableSnapshot: ...

    # Filtern, Sortieren, Suchen & Statistik
    def apply_filters_and_sort(self, filters: list[FilterCondition], sorts: list[SortSpec],
                               cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def distinct_column_sample(self, col_id: str, limit: int = 1_000, cancel: CancelToken | None = None) -> tuple[list[str], bool]: ...
    def find_next(self, query: str, start_row: int, start_col: int, col_ids: list[str] | None,
                  regex: bool, case_sensitive: bool, cancel: CancelToken) -> tuple[int, str] | None: ...
    def replace_all(self, query: str, replacement: str, col_ids: list[str] | None,
                    regex: bool, case_sensitive: bool, cancel: CancelToken, progress: ProgressCallback) -> tuple[TableSnapshot, int]: ...
    def compute_selection_stats(self, row_ranges: list[slice], col_ids: list[str], cancel: CancelToken) -> SelectionStats: ...

    # Massen-Operationen & Berechnungen
    def delete_filtered_rows(self, keep_instead_of_delete: bool, cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def delete_every_nth_row(self, n: int, offset: int, on_visible_only: bool, cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def deduplicate(self, subset_col_ids: list[str], keep: Literal["first", "last"], cancel: CancelToken, progress: ProgressCallback) -> tuple[TableSnapshot, int]: ...
    def transform_text(self, col_ids: list[str], mode: Literal["trim", "upper", "lower", "title"], cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def split_text_to_columns(self, col_id: str, delimiter: str, max_splits: int, cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
    def preview_expression(self, expr_text: str, mode: Literal["calc", "polars", "python"], sample_rows: int = 20) -> list[tuple[Any, Any]]: ...
    def apply_expression_column(self, target_col_name: str, overwrite_col_id: str | None,
                                expr_text: str, mode: Literal["calc", "polars", "python"],
                                only_visible: bool, cancel: CancelToken, progress: ProgressCallback) -> TableSnapshot: ...
```

---

## 3. Phasenplan (~40 Stunden in 7 einzeln testbaren Arbeitspaketen)

| Phase | Fokus | Zeitbudget | Haupt-Artefakte |
| :--- | :--- | :---: | :--- |
| **Phase 1** | Setup, Torture-CSV-Generator, Sniffer & Streaming-Importer | **6 h** | `pyproject.toml`, `sniffer.py`, `importer.py`, `temp_store.py`, Generator |
| **Phase 2** | `CsvEngine`, Undo/Redo, 10M-Zeilen-Grid, Import-Assistent & Export | **6 h** | `csv_engine.py`, `table_model.py`, `import_wizard.py`, `exporter.py`, `workers.py` |
| **Phase 3** | Intensives Grid-Editing, Copy/Paste (Calc/Excel) & Spalten-Freeze | **6 h** | `overlay.py`, `table_view.py`, Spalten-Kontextmenüs, Dual-View-Freeze |
| **Phase 4** | Autofilter, Multi-Sortierung, Suchen/Ersetzen & Live-Statusleiste | **6 h** | `operations.py` (Teil 1), `autofilter.py`, `sort_dialog.py`, `find_replace.py` |
| **Phase 5** | Massen-Operationen (Gefilterte/n-te löschen, Dedup, Text-in-Spalten) | **5 h** | `operations.py` (Teil 2), `text_to_cols.py`, Aktions-Dialoge |
| **Phase 6** | Duale Formel- & Python-Engine + Calc-Auto-Fill (Ziehen/Doppelklick) | **7 h** | `formulas.py`, `formula_bar.py`, `python_calc.py`, Fill-Handle in `table_view.py` |
| **Phase 7** | 5-GB/8-GB-RAM-Härtetest, Windows-Lock-Audit, Shortcuts & Packaging | **4 h** | `test_memory_and_scale.py`, Startup-Crash-Cleanup, PyInstaller-Konfiguration |
| **Gesamt** | | **40 h** | |

---

### Phase 1 (6 h): Projekt-Fundament, Sniffer & Fehlertolerante Streaming-CSV-Ingestion

* **Ziel:** Beliebig defekte CSV-Dateien (bis 5 GB) werden rein im Backend (noch ohne GUI) zuverlässig analysiert (Encoding, Delimiter, EOL, Quote) und mit minimalem RAM-Bedarf (< 250 MB) in 65.536er Arrow-IPC-Batches überführt.
* **Akzeptanzkriterien:**
  1. `sniff_csv()` erkennt auf synthetischen Testdateien automatisch `,`, `;`, `\t`, `|`, Encodings (`UTF-8`, `UTF-8-SIG`, `CP1252`, `UTF-16LE`), Zeilenenden (`\r\n`, `\n`, `\r`, gemischt) und Quote-Zeichen (`"`, `'`, deaktiviert). Jede Option lässt sich per `CsvImportConfig` übersteuern.
  2. Ungültige Bytes in UTF-8/CP1252 werfen **niemals** eine Exception, sondern erscheinen als Unicode-Ersatzzeichen `\ufffd` (`U+FFFD`).
  3. „Alles als Text laden“ (`all_as_text=True`) erhält `"000123"` exakt als String `"000123"`.
  4. Jagged Rows (zu wenige oder zu viele Spalten in einzelnen Zeilen), unescaped Quotes (`24" Monitor`) und mehrzeilige gequotete Zellen werden fehlerfrei in `base_0000.arrow` (`BATCH_SIZE = 65_536`, `compression=None`) importiert.
  5. Import einer 5M-Zeilen-Testdatei bricht bei gesetztem `CancelToken` innerhalb von < 100 ms sauber ab und räumt seine Temp-Datei weg.
* **Worauf beim Prompten zu achten ist:**
  * Bestehe darauf, dass `csv.field_size_limit(min(sys.maxsize, 2_147_483_647))` gesetzt wird (sonst `OverflowError` unter Windows!).
  * Bestehe beim Encoding-Sniffing auf `codecs.getincrementaldecoder("utf-8")().decode(sample, final=False)`, damit ein am Ende des 256-KB-Samples halbierter Mehrbyte-Umlaut nicht als defektes UTF-8 fehlinterpretiert wird.
  * Verlange einen Binär-Stream-Wrapper, der `\x00`-Bytes entfernt/ersetzt und über die gelesene Dateiposition (`raw_stream.tell()`) den echten Fortschritt in Prozent meldet.

#### Copy-Paste-Prompt für Phase 1
```text
Kontext: Lies zuerst `AGENTS.md`, `src/csv_editor/engine/types.py`, `src/csv_editor/engine/csv_engine.py` und `tools/generate_torture_csv.py` (dieses Projekt-Skelett liegt bereits im Workspace – verändere KEINE bestehenden öffentlichen Klassennamen, Felder oder Methodensignaturen!).
Aufgabe – Implementiere Phase 1 (Backend-Ingestion & Sniffer, noch KEIN Qt-Code):

1. Richte falls nötig die virtuelle Umgebung gemäß `pyproject.toml` ein (`uv sync --extra dev` bzw. `pip install -e ".[dev]"`).
2. Implementiere `src/csv_editor/engine/temp_store.py`:
   - Verwaltet ein eindeutiges Session-Verzeichnis unter `tempfile.gettempdir() / f"csv_editor_{pid}_{uuid}"`.
   - Vergibt streng monoton steigende, unveränderliche Dateinamen (`base_0000.arrow`, `sidecar_0001.arrow`, `rows_0002.arrow`).
   - Verwaltet geöffnete `pyarrow.ipc.RecordBatchFileReader` über `pa.OSFile(str(path), "rb")` (KEIN dauerhaftes `mmap`, damit Windows keine `[WinError 32]`-Locks beim Löschen wirft!) mit deterministischem `release_unreferenced(referenced_paths: set[Path])` und `close_all()`.
3. Implementiere `src/csv_editor/engine/sniffer.py` (`sniff_csv`):
   - Liest maximal die ersten 256 KB binär.
   - Erkennt BOMs (`utf-8-sig`, `utf-16-le`, `utf-16-be`), prüft UTF-8 über `getincrementaldecoder("utf-8")().decode(sample, final=False)` und nutzt sonst `charset-normalizer` (bevorzuge `cp1252` gegenüber exotischen Codepages bei westeuropäischen Bytes 0x80–0x9F).
   - Erkennt quote-bewusst das Zeilenende (`\r\n`, `\n`, `\r` oder `Gemischt`).
   - Bewertet Delimiter `[";", ",", "\t", "|"]` und Quote-Chars `['"', "'", None]` über Konsistenz der Spaltenanzahl in den ersten 150 Zeilen.
   - Unterstützt das Übersteuern jedes einzelnen Parameters über ein übergebenes `CsvImportConfig` und liefert `SniffResult` mit 100 Vorschauzeilen.
4. Implementiere `src/csv_editor/engine/importer.py` (`import_csv_to_ipc`):
   - Nutzt `csv.field_size_limit(min(sys.maxsize, 2_147_483_647))`.
   - Streamt über einen Byte-Counting-Wrapper (ersetzt `\x00` durch `\ufffd`, meldet `progress(pct, msg)` und prüft `cancel.raise_if_cancelled()`) + `io.TextIOWrapper(..., encoding=cfg.encoding, errors="replace", newline="" if cfg.line_terminator == "auto" else cfg.line_terminator)`.
   - Liest Zeilen fehlertolerant (`strict=False`), behandelt `skip_rows` und `has_header=False` (generiert `Spalte_1..N`), füllt kürzere Jagged Rows mit `None` auf und erweitert/kappt längere Jagged Rows sauber auf die Header-Breite (bzw. legt bei längeren Zeilen im ersten Batch `Spalte_k` an).
   - Bei `all_as_text=True` werden alle Spalten strikt als `pa.string()` gespeichert (führende Nullen bleiben erhalten!). Bei `all_as_text=False` erfolgt saubere Typ-Inferenz (`Int64`/`Float64`/`String`) ohne Datenverlust bei gemischten Spalten.
   - Schreibt feste `RecordBatch`-Blöcke von exakt `BATCH_SIZE = 65_536` Zeilen unkomprimiert nach Arrow IPC.
5. Nutze das vorhandene `tools/generate_torture_csv.py` und erstelle `tests/test_sniffer_and_importer.py` mit umfassenden Pytest-Tests für alle genannten Edge-Cases. Führe `pytest` und `ruff check` aus, bis alles grün ist.
```

---

### Phase 2 (6 h): Core-Engine, Undo/Redo, 10M-Zeilen-Viewport-GUI, Import-Assistent & Export

* **Ziel:** Ein vollständiger vertikaler Durchstich: Eine 5M–10M-Zeilen-CSV im LibreOffice-artigen Import-Assistenten konfigurieren, öffnen, butterweich mit 60 FPS bis Zeile 10.000.000 scrollen und als CSV mit wählbarem Format wieder exportieren.
* **Akzeptanzkriterien:**
  1. Import-Assistent zeigt Dateivorschau (erste 100 Zeilen), erkannte Werte für Encoding, Trennzeichen, Zeilenende, Quote-Char sowie Checkboxen „Erste Zeile als Spaltenköpfe“, „Zeilen überspringen (N)“ und **„Alles als Text laden“**; jede Änderung aktualisiert sofort (< 100 ms) die Vorschautabelle.
  2. Scrollbar direkt von Zeile 1 auf Zeile 10.000.000 ziehen friert das Fenster **0 ms** ein; Anzeige erscheint innerhalb weniger Millisekunden.
  3. Fortschrittsdialog mit echtem Prozentbalken und funktionierendem „Abbrechen“-Button beim Laden und Exportieren.
  4. CSV-Export schreibt korrekte CSVs mit frei wählbarem Trennzeichen, Encoding, Quote-Char und Zeilenende (`\r\n` oder `\n`).
* **Worauf beim Prompten zu achten ist:**
  * `QTableView` **muss** `verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)` und `verticalHeader().setDefaultSectionSize(22)` setzen! Wenn das Modell `ResizeToContents` verwendet, friert Qt bei 10M Zeilen sofort komplett ein.
  * `VirtualCsvTableModel.data()` darf bei Cache-Miss **nicht** synchron im UI-Thread von Disk lesen, wenn das Lesen länger als 1 ms dauern könnte – nutze einen `LRU-PageCache` (8 Seiten à 1.024 Zeilen als Python-`dict[col_id, list]`) mit asynchronem Nachladen + Prefetch der Nachbarseite (`page - 1`, `page + 1`) und `dataChanged`-Signal.
  * Achte beim Schema-Upgrade aus Phase 1 darauf: Falls Batch 0 einer Spalte `Int64` war, aber Batch 50 plötzlich `"N/A"` enthält, speichere beim Import ohne `all_as_text` entweder nach Schema-Inferenz der ersten 2 Batches mit lossem Cast oder halte Rohwerte konsistent kompatibel (am saubersten: Typ-Inferenz über die ersten 131.072 Zeilen; tritt später ein unparsbarer String in einer Zahlenspalte auf, konvertiert der Importer die bisherigen Batches einmalig oder speichert gemischte Spalten direkt als `String`).

#### Copy-Paste-Prompt für Phase 2
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md. Phase 1 ist abgeschlossen und getestet.
Aufgabe – Implementiere Phase 2 (CsvEngine Basis, Exporter, Worker-Infrastruktur & Viewport-GUI):

1. Implementiere `src/csv_editor/engine/exporter.py`:
   - Streamt den aktuellen `TableSnapshot` (unter Berücksichtigung von `base_row_ids_path` bzw. `view_row_ids_path` bei `only_visible=True` sowie dem `EditOverlay`) in 65.536-Zeilen-Blöcken in eine Ziel-CSV mit konfigurierbarem Delimiter, Quote-Char, Encoding (`errors="replace"`) und Zeilenende (`\r\n`, `\n`, `\r`), inkl. `ProgressCallback` und `CancelToken`.
2. Fülle in der bestehenden `src/csv_editor/engine/csv_engine.py` die Methoden für Phase 2 aus (behalte alle vorhandenen Methodensignaturen unverändert bei!):
   - Verwaltet `TempStore`, aktuellen `TableSnapshot`, `undo_stack` und `redo_stack` (max. `MAX_UNDO_STEPS = 25`; ruft nach Push/Trim `temp_store.release_unreferenced(...)` auf).
   - Implementiert `sniff`, `load_csv`, `export_csv`, `fetch_page(start_visual_row, count, col_ids)` -> `dict[str, list[Any]]` (reine Python-Listen, KEINE lebenden PyArrow-Buffer zurückgeben!), `get_cell_formula` (gibt vorläufig `None` zurück), `can_undo()`, `can_redo()`, `undo()`, `redo()`, `close()`.
3. Implementiere `src/csv_editor/ui/workers.py`:
   - `TaskWorker(QRunnable)` für Hintergrundjobs mit Signalen `progress(int, str)`, `finished(object)`, `cancelled()`, `failed(str)`.
   - Modaler/nicht-modaler Fortschrittsbalken mit sofort wirksamem „Abbrechen“-Button (`CancelToken.cancel()`).
4. Implementiere `src/csv_editor/ui/table_model.py` (`VirtualCsvTableModel(QAbstractTableModel)`):
   - Hält einen `OrderedDict` LRU-`PageCache` von max. 8 Seiten (`PAGE_SIZE = 1024` Zeilen).
   - Header zeigt Calc-Stil `A: Name`, `B: Name` ... (`excel_col_name(idx)`).
   - Bei Cache-Hit in `data(index, Qt.DisplayRole)` reiner Listen-Lookup in < 1 µs. Bei Cache-Miss Rückgabe von `""` und Start eines entprellten Hintergrund-PageFetchers (LIFO, lädt Zielseite + benachbarte Seite) mit anschließendem `dataChanged.emit(...)`.
5. Implementiere `src/csv_editor/ui/dialogs/import_wizard.py`, `export_dialog.py`, `main_window.py` und `main.py`:
   - LibreOffice-inspirierter Import-Dialog mit Live-Vorschautabelle und Übersteuerungsmöglichkeit für Encoding, Delimiter (inkl. Freitextfeld), Quote-Char, Zeilenende (`Auto`, `CRLF \r\n`, `LF \n`, `CR \r`), Skip-Rows, Header-Checkbox und „Alles als Text laden“.
   - `MainWindow` mit Menü (Datei Öffnen, Speichern/Exportieren, Rückgängig, Wiederholen, Beenden), Toolbar, `QTableView` (`setUniformRowHeights(True)`, fixe Zeilenhöhe 22 px!) und Statusleiste (Zeilenanzahl + aktueller Prozess-RAM).
6. Schreibe Tests für Export, `fetch_page` am Dateiende und Undo/Redo-GC. Prüfe mit `pytest`.
```

---

### Phase 3 (6 h): Intensives Grid-Editing, Calc/Excel Copy-Paste & Spalten-Management

* **Ziel:** Echtes Tabellenkalkulations-Gefühl wie in LibreOffice Calc bei Einzelzellen, großen Mehrfachselektionen, Copy/Paste aus Calc/Excel und fixierten Spalten – ohne bei 10M Zeilen RAM zu verschwenden.
* **Akzeptanzkriterien:**
  1. Doppelklick oder `F2` / direktes Tippen editiert eine Zelle sofort; `Ctrl+Z` / `Ctrl+Y` macht den Edit in < 5 ms rückgängig/wiederherstellbar.
  2. Mehrfachselektion (z. B. 5.000 Zellen oder ganze Spalte): `Entf`/`Backspace` leert alle gewählten Zellen; Wert eingeben + `Ctrl+Enter` (oder Kontextmenü „Auswahl füllen“) schreibt den Wert in alle gewählten Zellen (ab > 100.000 Zellen automatische Promotion in eine Sidecar-`.arrow`-Datei im Worker!).
  3. `Ctrl+C` / `Ctrl+V` kompatibel mit LibreOffice Calc & Excel (RFC-4180 TSV mit `\t` und Anführungszeichen für mehrzeilige Zellen!). Paste von 50.000 Zeilen läuft stabil mit Undo-Support.
  4. Zeilen und Spalten manuell einfügen/löschen, Spalten umbenennen, ausblenden/einblenden und **erste N Spalten links fixieren („Spalten fixieren“)**.
* **Worauf beim Prompten zu achten ist:**
  * **Niemals** `text.split("\n")` für die Zwischenablage nutzen! Kopiert man aus LibreOffice Calc eine Zelle mit Zeilenumbruch, steht sie in `"..."`. Immer `csv.reader(io.StringIO(text), delimiter="\t")` und `csv.writer(..., delimiter="\t", lineterminator="\n")` verwenden!
  * Schutz bei `Ctrl+A` + `Ctrl+C` auf 10M Zeilen: Bei > 200.000 ausgewählten Zeilen Rückfrage-Dialog zeigen („Wirklich X Zeilen in die Zwischenablage kopieren?“), damit das Betriebssystem-Clipboard nicht einfriert.
  * Für „Spalten fixieren“ das bewährte Qt-Muster mit einer überlagerten linken `QTableView` (gleiches `TableModel`, gekoppelte vertikale `verticalScrollBar()`) verwenden.

#### Copy-Paste-Prompt für Phase 3
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md. Phasen 1–2 sind abgeschlossen.
Aufgabe – Implementiere Phase 3 (EditOverlay, Intensives Grid-Editing, TSV Copy/Paste & Spalten-Features):

1. Implementiere `src/csv_editor/engine/overlay.py` (`EditOverlay`):
   - Unveränderliche/Copy-on-Write Struktur `dict[col_id, dict[int, Any]]` (gekeyt über `physical_row_id`, NICHT `visual_row`, damit Edits auch nach späterem Filtern/Sortieren an der richtigen Zeile haften!).
   - Überschreitet eine Spalte im Overlay `100_000` Einträge, materialisiert eine Hilfsfunktion diese Spalte automatisch als neue Sidecar-`.arrow`-Datei (`BATCH_SIZE = 65_536`) und leert das Overlay dieser Spalte.
2. Erweitere `CsvEngine` um:
   - `set_cells`, `fill_selection`, `paste_tsv_block` (parst RFC-4180 TSV via `csv.reader(..., delimiter="\t")`; wächst über das Tabellenende hinaus automatisch per `insert_rows`), `insert_rows` (nutzt synthetische Row-IDs `INSERTED_ROW_BIT | idx`), `delete_visual_rows` (schreibt aktualisierten `UInt32` `base_row_ids_path`), `rename_column`, `insert_column`, `delete_columns`.
3. Implementiere `src/csv_editor/ui/table_view.py` (`SpreadsheetTableView(QTableView)`):
   - Flüssige Tastaturnavigation (`Tab`, `Enter`, `F2`, direktes Lostippen).
   - `Delete`/`Backspace` leert die gesamte Selektion; `Ctrl+Enter` im Editor schreibt den Wert in alle aktuell selektierten Zellen.
   - `Ctrl+C` / `Ctrl+V` / `Ctrl+X` im RFC-4180-TSV-Format (exakt kompatibel mit LibreOffice Calc & Excel inkl. mehrzeiliger Zellen; Warnung bei Copy > 200.000 Zeilen).
   - Spaltenkopf-Kontextmenü: Spalte umbenennen, Spalte links/rechts einfügen, Spalte löschen, Spalte ausblenden, „Alle Spalten einblenden“, **„Spalten bis hierher fixieren / Fixierung aufheben“** (sauberes Qt Frozen-Column-Overlay-View mit synchronisierter `verticalScrollBar`).
   - Zeilenkopf-Kontextmenü: N Zeilen oberhalb/unterhalb einfügen, ausgewählte Zeilen löschen.
4. Schreibe Unit- und `pytest-qt`-Tests in `tests/test_engine_editoops_undo.py` und `tests/test_ui_table_and_clipboard.py` (inkl. Multi-Line-Calc-Paste, Promotion > 100k Zellen und Undo/Redo über Zeilenlöschung + Zell-Edit hinweg).
```

---

### Phase 4 (6 h): Autofilter, Multi-Spalten-Sortierung, Suchen/Ersetzen & Live-Statusleiste

* **Ziel:** Millionen Zeilen blitzschnell wie in LibreOffice Calc filtern, mehrstufig sortieren, durchsuchen/ersetzen und in der Statusleiste sofort Auswertungen zur aktuellen Markierung sehen.
* **Akzeptanzkriterien:**
  1. Klick auf das Filter-Symbol im Spaltenkopf öffnet ein **Autofilter-Popup** mit Suchfeld, Checkbox-Werteliste (erste 1.000 eindeutige Werte + Hinweis bei mehr Werten), „(Leer)“ / „(Nicht leer)“ sowie Bedingungsfilter (`enthält`, `beginnt mit`, `=`, `!=`, `>`, `<`, `zwischen`, `Regex`). Aktive Filterspalten sind im Header visuell markiert (Trichter-Icon).
  2. Multi-Spalten-Sortierung (z. B. `Land ASC`, `Umsatz DESC`, numerisch korrekt statt lexikografisch bei Zahlenspalten, leere Zellen am Ende) sortiert 10M Zeilen in wenigen Sekunden rein über die benötigten Schlüsselspalten + `UInt32`-RowIndex (`<= 40 MB`).
  3. `Ctrl+F` / `Ctrl+H` (Suchen & Ersetzen): „Weitersuchen“ springt zur nächsten Fundstelle und scrollt das Grid dorthin; „Alle ersetzen“ (auf gesamter Tabelle oder gewählten Spalten, inkl. Regex-Option) erzeugt Sidecar-Spalten und ist voll Undo-fähig.
  4. **Statusleiste unten rechts (wie Calc):** Zeigt `Zeilen: 142.300 von 10.000.000 (gefiltert)` sowie für die aktuelle Zellmarkierung live `Anzahl`, `Numerisch`, `Summe`, `Mittelwert`, `Min`, `Max` (bei großen Selektionen > 50k Zellen asynchron im Hintergrund berechnet, sodass Spaltenklicks nie ruckeln!).
* **Worauf beim Prompten zu achten ist:**
  * **Kritischer Unterschied `base_row_ids` vs. `view_row_ids`:** Ein Filter verändert **nur** `view_row_ids_path` (`visible_rows`), löscht aber natürlich keine Daten! Editiert der Nutzer im gefilterten Zustand Zeile 3, muss `VirtualCsvTableModel` über `view_row_ids[3]` die echte `physical_row_id` nachschlagen, damit der Edit beim Aufheben des Filters erhalten bleibt!
  * Beim Sortieren von 10M Zeilen **nur** die 1–3 Sortierspalten + `__row_id__` (`UInt32`) in Polars laden (`projection pushdown`), niemals alle 50 Spalten!

#### Copy-Paste-Prompt für Phase 4
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md. Phasen 1–3 sind abgeschlossen.
Aufgabe – Implementiere Phase 4 (Autofilter, Multi-Sortierung, Suchen/Ersetzen & Statusbar-Schnellstatistik):

1. Implementiere in `src/csv_editor/engine/operations.py` (Teil 1) und binde in `CsvEngine` ein:
   - `apply_filters_and_sort(filters, sorts, cancel, progress)`: Streamt in 65.536er Batches NUR die in `filters` und `sorts` referenzierten Spalten (inkl. Merge von `EditOverlay` für diese Spalten!), wertet alle `FilterCondition`-Regeln vektorisiert mit Polars aus, sortiert falls `sorts` aktiv nur das kompakte Schlüssel-DataFrame + `__row_id__` (`pl.UInt32`) und schreibt das Ergebnis nach `view_row_ids_XXXX.arrow`.
   - `distinct_column_sample(col_id, limit=1000)`: Sammelt schnell bis zu `limit` eindeutige Werte für das Autofilter-Popup.
   - `find_next(...)` und `replace_all(...)`: Batch-basierte Suche ab `(start_row, start_col)` mit Wrap-Around sowie vektorisiertes `str.replace_all` (Literal & Regex) in neue Sidecar-`.arrow`-Spalten, inkl. Rückgabe der Trefferanzahl und vollem Undo.
   - `compute_selection_stats(...)`: Berechnet Anzahl, Numerische Anzahl, Summe, Mittelwert, Min, Max für beliebige Selektionsbereiche (versucht auch numerisch aussehende Textzellen inkl. deutschem Komma optional oder Punkt-Dezimalzahlen zu summieren).
2. Implementiere die UI-Dialoge `autofilter.py` (Header-Filter-Button pro Spalte + Popup), `sort_dialog.py` (beliebig viele Sortierebenen hinzufügen/entfernen + Direkt-Sortierung per Header-Klick), `find_replace.py` (`Ctrl+F` / `Ctrl+H`, nicht-modal).
3. Erweitere die Statusleiste in `MainWindow` um die entprellte (`100 ms`), asynchrone Auswahl-Schnellstatistik + Anzeige „X von Y Zeilen“ + Button „Alle Filter zurücksetzen“.
4. Ergänze umfassende Tests in `tests/test_filter_sort_mass_ops.py` (insbesondere: Filtern -> Zelle editieren -> Filter aufheben -> Edit sitzt an der korrekten Originalzeile!).
```

---

### Phase 5 (5 h): LibreOffice Massen-Operationen

* **Ziel:** Genau die Operationen, bei denen LibreOffice Calc im Alltag abstürzt („Gefilterte Zeilen löschen“, „Jede n-te Zeile löschen“, Duplikate entfernen, Textbereinigung, Text-in-Spalten), laufen auf 10M Zeilen stabil in Sekundenbruchteilen bis wenigen Sekunden.
* **Akzeptanzkriterien:**
  1. **„Gefilterte Zeilen löschen“** UND **„Nur gefilterte Zeilen behalten (Rest löschen)“** funktionieren auf 10M Zeilen in **< 1 Sekunde** über reines `UInt32`-RowIndex-Rechnen (`base_row_ids` abzüglich bzw. gleich `view_row_ids`, danach Filter zurücksetzen) und sind sofort per `Ctrl+Z` umkehrbar!
  2. **„Jede n-te Zeile löschen“** (mit einstellbarem `n >= 2`, Start-Offset z. B. ab Zeile 1 oder 2, wahlweise auf allen Zeilen oder nur auf aktuell sichtbaren/gefilterten Zeilen).
  3. **„Duplikate entfernen“** (Auswahl einer oder mehrerer Schlüsselspalten, Option „Erste behalten“ / „Letzte behalten“, Anzeige „X Duplikate entfernt“).
  4. **Text-Massenpflege:** Leerzeichen trimmen (`strip`), GROSSBUCHSTABEN, kleinbuchstaben, Titel-Schreibweise auf einer oder mehreren Spalten.
  5. **„Text in Spalten“:** Teilt eine Spalte anhand eines Trennzeichens (z. B. `,`, `;`, `-`, Leerzeichen) mit Live-Vorschau in `K` neue Sidecar-Spalten rechts neben der Quellspalte auf.
* **Worauf beim Prompten zu achten ist:**
  * Prüfe genau die Semantik von **„Gefilterte Zeilen löschen“** (wie in LibreOffice, wenn man alle sichtbaren Zeilen eines Filters löscht): Der Nutzer filtert z. B. `Status == "FEHLER"` -> sieht 200.000 Fehlerzeilen -> klickt **„Sichtbare/gefilterte Zeilen löschen“** -> diese 200.000 Zeilen verschwinden aus `base_row_ids`, der Filter wird geleert und die 9.800.000 guten Zeilen werden wieder angezeigt! Biete im Menü unmissverständlich beide Aktionen mit klarem Text an:
    * *„Aktuell sichtbare (gefilterte) Zeilen löschen“*
    * *„Nicht sichtbare Zeilen löschen (nur gefilterte behalten)“*

#### Copy-Paste-Prompt für Phase 5
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md. Phasen 1–4 sind abgeschlossen.
Aufgabe – Implementiere Phase 5 (Massen-Operationen inkl. Dialogen & Undo):

1. Erweitere `src/csv_editor/engine/operations.py` (Teil 2) und `CsvEngine`:
   - `delete_filtered_rows(keep_instead_of_delete, cancel, progress)`: Arbeitet rein auf den `UInt32`-Row-ID-Vektoren (`base_row_ids` vs. `view_row_ids`), schreibt einen neuen `base_row_ids_XXXX.arrow` OHNE eine einzige String-Spalte neu zu schreiben, hebt den erledigten Filter auf und legt einen Undo-Snapshot an.
   - `delete_every_nth_row(n, offset, on_visible_only, cancel, progress)`: Entfernt jede `n`-te Zeile (0-basiert ab `offset`) über Vektor-Maskierung auf dem `UInt32`-RowIndex.
   - `deduplicate(subset_col_ids, keep, cancel, progress)`: Lädt/streamt nur `subset_col_ids` + `__row_id__`, bestimmt per Polars `.unique(subset=..., keep=keep, maintain_order=True)` die überlebenden `UInt32`-IDs und gibt `(new_snapshot, removed_count)` zurück.
   - `transform_text(col_ids, mode, cancel, progress)`: Streamt die gewählten Spalten in 65.536er Blöcken durch Polars String-Methoden (`strip_chars`, `to_uppercase`, `to_lowercase`, `to_titlecase`) in neue Sidecar-`.arrow`-Dateien.
   - `split_text_to_columns(col_id, delimiter, max_splits, cancel, progress)`: Bestimmt die Zielspaltenanzahl (oder nutzt `max_splits`), teilt batchweise per Polars `.str.split_exact` / `.str.splitn` auf und fügt die neuen `ColumnRef`s direkt rechts neben `col_id` in den `TableSnapshot` ein.
2. Erstelle in `src/csv_editor/ui/dialogs/` kompakte, selbsterklärende Dialoge für:
   - „Jede n-te Zeile löschen“ (inkl. Vorschau, welche Zeilennummern betroffen sind),
   - „Duplikate entfernen“ (Spalten-Checkboxen mit „Alle auswählen/abwählen“),
   - „Text in Spalten“ (`text_to_cols.py` mit 20-Zeilen-Live-Vorschau).
   Binde alle Operationen ins Menü „Daten“ und die Toolbar ein (inkl. unmissverständlicher Beschriftung für „Gefilterte Zeilen löschen“ vs. „Nur gefilterte Zeilen behalten“).
3. Erweitere `tests/test_filter_sort_mass_ops.py` um Tests für alle 5 Massen-Operationen inkl. Undo/Redo.
```

---

### Phase 6 (7 h): Duale Formel- & Python-Engine + Auto-Fill (Ziehen & Doppelklick)

* **Ziel:** Sowohl klassische LibreOffice-Formeln (`=A2*B2`, `=WENN(C2>0; B2/C2; 0)`, `=SUMME(B2:B1000)`) inkl. Auto-Fill-Quadrat auf 10M Zeilen als auch direkte Python-/Polars-Ausdrücke ausführen. Beim Export wird sauber das berechnete Endergebnis gespeichert.
* **Akzeptanzkriterien:**
  1. **Formelleiste oberhalb des Grids** (wie LibreOffice Calc): Zeigt aktuelle Zelladresse (`C2`), Modus-Umschalter (`fx Formel` / `py Python`) und Eingabefeld.
  2. Eingabe von `=A2+B2` oder `=VERKETTEN(A2; "-"; B2)` oder `=SUMME(B2:B50000)` direkt in eine Zelle oder die Formelleiste berechnet sofort den Ergebniswert und zeigt ihn in der Zelle an (die zuletzt eingegebene Formel der Zelle bleibt während der Session im Speicher für die Formelleiste und Auto-Fill abrufbar; beim CSV-Speichern zählt allein der Ergebniswert).
  3. **Calc Auto-Fill-Kästchen (kleines Quadrat unten rechts an der Auswahl):**
     * Ziehen mit der Maus oder **Doppelklick auf das Quadrat** füllt Werte, Zahlenreihen (`1, 2 -> 3, 4, ...`) oder Formeln (`=B2*1.19` -> `=B3*1.19` ... bis Zeile 10.000.000!) nach unten aus.
     * Auf 10M Zeilen kompiliert `FormulaCompiler` Standard-Zeilenformeln automatisch in einen nativen Polars-Ausdruck (`pl.Expr`) und berechnet 10M Zeilen in **< 1 Sekunde** in eine Sidecar-`.arrow`-Spalte!
  4. **Dialog / Leiste „Berechnete Spalte & Python-Transformation“ (`Ctrl+E`):**
     * Modus **Polars-Ausdruck**: z. B. `(c("Netto").cast(pl.Float64) * 1.19).round(2)` oder `c("PLZ").str.zfill(5)`.
     * Modus **Python-Ausdruck**: z. B. `val.strip()[:5]` oder `f"{row['A']}_{row['B']}"` oder ein kleiner `def transform(batch_df): ...`-Block.
     * Zeigt vor dem Start auf Millionen Zeilen eine **sofortige 20-Zeilen-Live-Vorschau (`Alt -> Neu`)** inkl. verständlicher Fehlermeldung bei Tippfehlern!
* **Worauf beim Prompten zu achten ist:**
  * **Deutsche + Englische Calc-Syntax unterstützen:** In Deutschland trennt man in LibreOffice Calc Funktionsargumente mit Semikolon (`=RUNDEN(A2*1,19; 2)` bzw. Punkt/Komma-Toleranz!). Ein 25-zeiliger Tokenizer vor `ast.parse`, der außerhalb von String-Literalen `;` in `,` übersetzt und deutsche Funktionsnamen (`SUMME`->`SUM`, `MITTELWERT`->`AVG`, `WENN`->`IF`, `RUNDEN`->`ROUND`, `VERKETTEN`->`CONCAT`, `LINKS`->`LEFT`, `RECHTS`->`RIGHT`, `TEIL`->`MID`, `LÄNGE`->`LEN`, `GLÄTTEN`->`TRIM`, `GROSS`->`UPPER`, `KLEIN`->`LOWER`) mappt, macht die Bedienung 10x natürlicher!
  * Kein `eval()` ohne klaren lokalen Scope; im Python-Modus laufen Benutzer-Snippets lokal auf der eigenen Maschine (gewünscht!), aber immer eingepackt in `try/except` mit Zeilenvorschau und `CancelToken` zwischen jedem 65.536-Zeilen-Batch, sodass Endlosschleifen oder `ZeroDivisionError`/`TypeError` die App niemals zum Absturz bringen (`Fehler -> None` oder `#WERT!`-Option).

#### Copy-Paste-Prompt für Phase 6
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md. Phasen 1–5 sind abgeschlossen.
Aufgabe – Implementiere Phase 6 (Duale Formel- & Python-Engine + Calc Auto-Fill):

1. Implementiere `src/csv_editor/engine/formulas.py`:
   - Calc-Formel-Parser für Ausdrücke beginnend mit `=`:
     - Unterstützt Zellreferenzen (`A2`, `$A$2`, `AA100` -> 0-basierter Spaltenindex + Zeilenindex) und Bereichsreferenzen (`B2:B1000`, `B:B`) für Aggregate (`SUM`/`SUMME`, `AVG`/`MITTELWERT`, `MIN`, `MAX`, `COUNT`/`ANZAHL`).
     - Normalisiert `;` außerhalb von Strings zu `,`, `&` (String-Verkettung wie in Calc) und mappt sowohl englische als auch deutsche Calc-Funktionsnamen (`IF/WENN`, `ROUND/RUNDEN`, `ABS`, `LEFT/LINKS`, `RIGHT/RECHTS`, `MID/TEIL`, `LEN/LÄNGE`, `TRIM/GLÄTTEN`, `UPPER/GROSS`, `LOWER/KLEIN`, `CONCAT/VERKETTEN`, `REPLACE/ERSETZEN`).
   - `FormulaCompiler`: Übersetzt relative Zeilenformeln (z. B. `=WENN(B2>100; RUNDEN(B2*1.19; 2); 0)`) beim Auto-Fill nach unten direkt in einen vektorisierten Polars `pl.Expr`! Falls eine Formel nicht direkt vektorisierbar ist, automatischer Fallback auf 65.536er Batch-Evaluation.
   - Python-/Polars-Evaluator für Spaltenberechnungen:
     - Modus `polars`: Evaluiert `pl.Expr` mit Komfort-Hilfsfunktion `c("Spaltenname")` / `col_A`, `col_B` ...
     - Modus `python`: Unterstützt Zeilenausdrücke (`row["Name"]`, `A`, `B`, `val`, `math`, `re`, `datetime`) chunkweise über 65k-Batches; fängt Zeilenfehler optional als `None` oder `"#FEHLER"` ab statt abzubrechen.
2. Erweitere `CsvEngine` um `get_cell_formula`, `auto_fill` (Formel-Fill, Konstanten-Fill und lineare Zahlenreihen `1, 2 -> 3, 4...`), `preview_expression` und `apply_expression_column`.
3. Erweitere `SpreadsheetTableView` um das **Calc-Ausfüllkästchen** (6x6 px Quadrat unten rechts an der Selektion):
   - Ziehen nach unten/rechts zeigt Zielrahmen und ruft `auto_fill` auf.
   - **Doppelklick auf das Quadrat** füllt automatisch bis zum Ende der angrenzenden nicht-leeren Nachbarspalte (bzw. `visible_rows`) aus!
4. Implementiere `src/csv_editor/ui/formula_bar.py` und `src/csv_editor/ui/dialogs/python_calc.py` (`Ctrl+E`, mit 20-Zeilen-Live-Vorschau `Vorher -> Nachher`, Zielwahl „Neue Spalte“ / „Spalte überschreiben“ / „Nur sichtbare Zeilen“).
5. Schreibe umfangreiche Tests in `tests/test_formulas_and_python.py` (Einzelzelle, Bereichs-SUMME, 1M-Zeilen vektorisiertes Auto-Fill, deutsche `WENN`-Syntax, Polars- & Python-Transformation + CSV-Export des Endwerts).
```

---

### Phase 7 (4 h): 8-GB-RAM-Härtetest, Windows/Linux-Audit, UX-Polishing & Packaging

* **Ziel:** Produktionsreife Stabilität unter Extrembedingungen (5-GB-CSV bei knappem RAM), sauberes Aufräumen veralteter Temp-Ordner nach Abstürzen/Stromausfall und optionaler Build als ausführbare Anwendung.
* **Akzeptanzkriterien:**
  1. Automatisierter Härtetest (`tests/test_memory_and_scale.py`) generiert eine **5M-Zeilen-CSV (~1,5–2 GB)** mit allen Defekten, führt nacheinander *Import -> Filter -> Sortierung -> Formel-Auto-Fill auf 5M Zeilen -> Gefilterte Zeilen löschen -> 3x Undo -> CSV-Export* aus und verifiziert per `psutil`, dass der **Peak-RSS-Speicher der Python-Prozessinstanz zu jedem Zeitpunkt < 750 MB** bleibt!
  2. Nach `engine.close()` existieren **0 offene Datei-Handles** und das Session-Temp-Verzeichnis ist vollständig gelöscht (entscheidend für Windows!). Beim App-Start werden zudem verwaiste `csv_editor_<tote_pid>_*`-Ordner älter als 24h automatisch bereinigt.
  3. Vollständige Tastaturkürzel-Übersicht (`Ctrl+O`, `Ctrl+S`, `Ctrl+Z`, `Ctrl+Y`, `Ctrl+F`, `Ctrl+H`, `Ctrl+C`, `Ctrl+V`, `Ctrl+E`, `Ctrl+Space` Spalte markieren, `Shift+Space` Zeile markieren, `Home`/`Ctrl+Home`/`Ctrl+End`).
* **Worauf beim Prompten zu achten ist:**
  * Lass das Modell explizit prüfen, ob irgendwo noch ein Polars `DataFrame` oder `Series` unnötig in einer Instanzvariable gehalten wird oder ob `gc.collect()` vor dem Löschen großer Temp-Dateien aufgerufen werden sollte.

#### Copy-Paste-Prompt für Phase 7
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md. Phasen 1–6 sind abgeschlossen.
Aufgabe – Implementiere Phase 7 (RAM-Härtetest, Windows-File-Lock-Prüfung, UX-Feinschliff & Packaging):

1. Schreibe `tests/test_memory_and_scale.py`:
   - Erzeugt über `generate_torture_csv` eine große Testdatei (konfigurierbar über Env-Var `TORTURE_ROWS`, Default im schnellen CI-Lauf `1_000_000`, im Stresstest `5_000_000`).
   - Führt die komplette Kette aus: `load_csv` -> `apply_filters_and_sort` -> `auto_fill` (`=WENN(B2>50; RUNDEN(B2*1.19; 2); 0)`) -> `delete_filtered_rows` -> `undo` -> `redo` -> `export_csv` -> `close`.
   - Misst nach jedem Schritt mit `psutil.Process().memory_info().rss` den RAM-Verbrauch und prüft strikt `rss_mb < 750`.
   - Prüft nach `engine.close()`, dass das Session-Temp-Verzeichnis physisch nicht mehr existiert (beweist, dass auch unter Windows kein Datei-Handle geleakt ist!).
2. Baue in `temp_store.py` beim Start eine sichere Bereinigung verwaister alter `csv_editor_*`-Temp-Ordner ein (prüft per `psutil.pid_exists(pid)`, ob der erzeugende Prozess noch lebt).
3. Vervollständige alle LibreOffice-typischen Shortcuts (`Ctrl+Home`, `Ctrl+End`, `Ctrl+Space`, `Shift+Space`, Drag-&-Drop einer `.csv`-Datei direkt ins Hauptfenster zum Öffnen des Import-Assistenten) sowie einen globalen `sys.excepthook`-Fehlerdialog, damit unerwartete Ausnahmen niemals zum kommentarlosen Schließen des Fensters führen.
4. Erstelle ein kurzes `README.md` mit Startanleitung (`uv run csv-editor`) und einem PyInstaller-Einzeiler für Windows (`.exe`) und Linux. Führe die gesamte Test-Suite inkl. `ruff check` aus.
```

---

## 4. Test-Strategie & Synthetischer Torture-CSV-Generator

### 4.1 Referenz-Generator für 5–10M Zeilen mit Praxis-Defekten (`tools/generate_torture_csv.py`)
Dieser Generator schreibt **5–10 Millionen Zeilen in wenigen Sekunden** mit minimalem Speicherverbrauch (~20 MB RAM) direkt als Binärstream, damit gezielt **kaputte Byte-Sequenzen, gemischte Zeilenenden (`\r`, `\n`, `\r\n`), unescaped Quotes, mehrzeilige Zellen, führende Nullen und Jagged Rows** reproduzierbar erzeugt werden können:

```python
#!/usr/bin/env python3
"""Schneller Generator für riesige synthetische Torture-CSVs (1M–10M+ Zeilen)."""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import time


def generate_torture_csv(
    out_path: Path,
    rows: int = 5_000_000,
    delimiter: bytes = b";",
    inject_chaos: bool = True,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    # Vorab gebaute Zeilen-Vorlagen für maximalen Durchsatz (~500 MB/s in reinem Python!)
    header = delimiter.join([
        b"id", b"artikel_nr", b"kunde", b"land", b"netto_preis", b"menge", b"status", b"kommentar"
    ]) + b"\r\n"

    # 10 realistische Basis-Muster, die zyklisch mit Zeilennummer kombiniert werden
    countries = [b"DE", b"AT", b"CH", b"NL", b"FR", b""]
    statuses = [b"OK", b"OK", b"OK", b"FEHLER", b"STORNO", b"   ungetrimmt   "]

    with open(out_path, "wb", buffering=8 * 1024 * 1024) as f:
        f.write(header)
        buf = bytearray()

        for i in range(1, rows + 1):
            id_b = str(i).encode("ascii")
            # Führende Nullen zum Testen von "Alles als Text laden"
            art_b = f"{i % 99999:08d}".encode("ascii")
            country = countries[i % len(countries)]
            price_b = f"{(i % 50000) * 0.37:.2f}".encode("ascii")
            qty_b = str((i % 25) + 1).encode("ascii")
            status = statuses[i % len(statuses)]

            # Wechselnde Zeilenenden (\r\n, \n, \r) in derselben Datei!
            if inject_chaos:
                eol = b"\r\n" if (i & 3) == 0 else (b"\n" if (i & 3) != 1 else b"\r")
            else:
                eol = b"\r\n"

            if inject_chaos and i % 97 == 0:
                # Fall A: Kaputtes UTF-8 Byte (0xFF, 0xFE) + CP1252 Euro (0x80) mitten im Namen
                kunde = b"M\xffller & S\xf6hne \x80 GmbH"
                note = b"Defektes Encoding muss als Platzhalter erscheinen"
                cols = [id_b, art_b, kunde, country, price_b, qty_b, status, note]
            elif inject_chaos and i % 131 == 0:
                # Fall B: Unescaped Quote mitten im Feld ("24" Monitor")
                kunde = b"TechCorp"
                note = b'24" Zoll Monitor ohne Escaping mitten im Satz'
                cols = [id_b, art_b, kunde, country, price_b, qty_b, status, note]
            elif inject_chaos and i % 257 == 0:
                # Fall C: Mehrzeilige gequotete Zelle inkl. eingebettetem Trennzeichen
                kunde = b'"Schmidt; Dr. Anna"'
                note = b'"Zeile 1 in Zelle\nZeile 2 mit ; Semikolon\r\nZeile 3"'
                cols = [id_b, art_b, kunde, country, price_b, qty_b, status, note]
            elif inject_chaos and i % 509 == 0:
                # Fall D: Jagged Row (zu WENIGE Spalten)
                cols = [id_b, art_b, b"KurzZeile"]
            elif inject_chaos and i % 997 == 0:
                # Fall E: Jagged Row (zu VIELE Spalten)
                cols = [id_b, art_b, b"LangZeile", country, price_b, qty_b, status, b"ok", b"EXTRA_1", b"EXTRA_2"]
            else:
                kunde = f"Kunde_{i % 250_000}".encode("ascii")
                note = b"" if (i % 5 == 0) else b"Standardauftrag"
                cols = [id_b, art_b, kunde, country, price_b, qty_b, status, note]

            buf.extend(delimiter.join(cols))
            buf.extend(eol)

            if len(buf) >= 4 * 1024 * 1024:
                f.write(buf)
                buf.clear()

        if buf:
            f.write(buf)

    dt = time.perf_counter() - t0
    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"Fertig: {rows:,} Zeilen ({size_mb:,.1f} MB) in {dt:.1f}s -> {out_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Erzeugt synthetische Groß-CSVs mit Edge-Cases.")
    parser.add_argument("--out", type=Path, default=Path("torture_5m.csv"))
    parser.add_argument("--rows", type=int, default=5_000_000)
    parser.add_argument("--clean", action="store_true", help="Deaktiviert defekte Bytes/Quotes/Jagged-Rows")
    args = parser.parse_args()
    generate_torture_csv(args.out, rows=args.rows, inject_chaos=not args.clean)
```

### 4.2 Test-Pyramide für die KI-Entwicklung

1. **Engine-Unit-Tests (schnell, < 3 Sekunden Laufzeit, nach jeder Phase Pflicht):**
   * **Encoding & EOL Matrix:** Testet alle Kombinationen aus `UTF-8`, `UTF-8-SIG`, `CP1252`, `ISO-8859-1`, `UTF-16LE` × `\r\n`, `\n`, `\r`, `mixed` × kaputte Bytes `\x81\xff\xfe` -> prüft, dass `load_csv` nie wirft und `\ufffd` im Zieltext steht.
   * **Führende Nullen:** Prüft `"00700"` mit `all_as_text=True` -> bleibt `"00700"` nach Import, Filter, Formel-Edit und Re-Export.
   * **Zeilen-Identität unter Filter & Sortierung:** Erzeugt 100.000 Zeilen, filtert auf 500 Zeilen, sortiert absteigend, editiert die erste sichtbare Zeile, löscht Zeile 2–10 der gefilterten Sicht, hebt Filter & Sortierung auf -> prüft exakt, dass die 9 Zeilen weg sind und der Edit auf der richtigen Ursprungs-ID liegt.
   * **Undo/Redo-Invarianz:** Für *jede* Engine-Methode gilt der generische Property-Test:
     `snap0 = engine.current_snapshot` -> Operation -> `snap1` -> `engine.undo()` -> Dateninhalt entspricht Bit-genau `snap0` -> `engine.redo()` -> Dateninhalt entspricht Bit-genau `snap1`.
2. **UI- & Integrations-Tests (`pytest-qt` im Offscreen-Modus `QT_QPA_PLATFORM=offscreen`):**
   * Prüft Viewport-Scrolling (`scrollToBottom()`, `scrollToTop()`), `Ctrl+C` / `Ctrl+V` mit mehrzeiligen LibreOffice-Zellen, `Ctrl+Enter` Mehrfach-Überschreiben und Ausfüllkästchen-Doppelklick.
3. **Speicher- & Skalierungs-Gate (`tests/test_memory_and_scale.py`):**
   * Harter Abnahmetest mit `psutil`: Öffnen, Filtern, Berechnen und Löschen auf 5M+ Zeilen darf **niemals mehr als 750 MB Prozess-RAM (RSS)** belegen und darf nach `.close()` keine offenen `.arrow`-Dateien hinterlassen.

---

## 5. Roadmap & Optionale Add-ons

### Phase 8 (Add-on, ~4–5 h): Anti-Mojibaker – Encoding-Reparatur mit Zielzeichensatz-Heuristik & visueller Vorschau

* **Motivation & Praxisnutzen:**
  Der normale Import-Sniffer (`sniffer.py`) erkennt fehlerhafte Encodings nur auf **Rohbytes** beim Öffnen. In der Praxis sind CSVs jedoch extrem häufig bereits **„eingebacken“ kaputt** (z. B. UTF-8 ohne BOM in Excel geöffnet und neu als UTF-8/CP1252 gespeichert: `fÃ¼r`, `MÃ¼ller`, `StraÃŸe`, Doppel-Mojibake `fÃƒÂ¼r`, oder Legacy-Exporte wie DOS `cp850` / `mac_roman` als `cp1252` gelesen) – oft sogar nur in einzelnen Spalten oder gemischt innerhalb derselben Spalte.
* **Funktionsprinzip:**
  1. **Zielzeichensatz-Erwartung (Top-3-Presets + Benutzerdefiniert):** Der Nutzer wählt den erwarteten Sonderzeichensatz über Presets für die **3 häufigsten Sonderzeichensätze**:
     * **Deutsch (`de`, Default):** `äöüßÄÖÜ€`
     * **Französisch (`fr`):** `éèêëàâçùûüîïôœæÉÈÊËÀÂÇÙÛÜÎÏÔŒÆ€`
     * **Spanisch (`es`):** `áéíóúüñ¿¡ÁÉÍÓÚÜÑ€`
     * sowie **Benutzerdefiniert** (freie Zeichenliste, z. B. für Polnisch, Italienisch, Skandinavisch, Türkisch).
  2. **Automatische Hypothesen-Rechnung auf Stichprobe:** Die Engine sammelt schnell eine Stichprobe von Zellen mit Nicht-ASCII-Zeichen aus der/den gewählten Spalte(n) (ohne Voll-Scan in den RAM). Finden sich kaum erwartete Ziel-Sonderzeichen, sondern überwiegend fremde Sonderzeichen (z. B. `Ã`, `¼`, `¶`, `Ÿ`, `„`, `‚`), probiert die Engine systematisch Rückumwandlungen (`text.encode(wrong_enc).decode(true_enc)` über relevante Codepages wie `cp1252`, `latin-1`, `iso-8859-15`, `cp850`, `mac_roman`, `utf-8`, inkl. 2-stufigem Doppel-Mojibake sowie optional `ftfy`-Fallback) und bewertet die Kandidaten nach Trefferquote auf erwartete Ziel-Sonderzeichen und Reduktion unerwarteter Zeichen.
  3. **Visuelle Vorher/Nachher-Vorschau:** Der Dialog zeigt die besten Kodierungs-Hypothesen (inkl. manueller Auswahl) samt Live-Vorschau betroffener Zellen (`fÃ¼r` -> `für`, `StraÃŸe` -> `Straße`, `espaÃ±ol` -> `español`, `cafÃ©` -> `café`), damit der Mensch vor dem Anwenden visuell prüfen kann.
  4. **Misch-Daten-Schutz & Out-of-Core-Ausführung:** Umschaltbarer Modus *„Nur verdächtige/reparierbare Zellen ändern“* (Standard, schützt bereits korrekte Umlaute in gemischten Dateien) vs. *„Alle Zellen der Spalte umwandeln“*. Die Ausführung läuft asynchron im `QThreadPool` über 65k-Batches mit Fortschrittsbalken, Abbruch-Token und schreibt das Ergebnis als **Spalten-Sidecar** (sofortiges Undo/Redo, RAM < 400 MB auch bei 10M Zeilen).
* **Akzeptanzkriterien:**
  1. Neues Engine-Modul `src/csv_editor/engine/mojibake.py` (100 % Qt-frei) mit `CHARSET_PRESETS` für die 3 häufigsten Sonderzeichensätze (`de`, `fr`, `es`) + benutzerdefinierte Zeichensätze, `analyze_column_mojibake(...)` (liefert gerankte `MojibakeCandidate`-Vorschläge inkl. Vorher/Nachher-Beispielen) und `repair_column_mojibake(...)` (Streaming über 65k-Batches -> neue Sidecar-Spalte + Undo-Snapshot).
  2. Erkennt und repariert zuverlässig:
     * UTF-8 als CP1252/Latin-1 gelesen (`fÃ¼r` -> `für`, `StraÃŸe` -> `Straße`, `â‚¬` -> `€`, `cafÃ©` -> `café`, `espaÃ±ol` -> `español`)
     * Doppel-Mojibake (`fÃƒÂ¼r` -> `für`)
     * Legacy-Codepage-Verwechslungen (z. B. `cp850` als `cp1252` gelesen, `mac_roman` als `cp1252` gelesen)
     * Gemischte Spalten (bereits korrektes `für` bleibt im Schutzmodus unverändert!).
  3. Neuer Dialog `src/csv_editor/ui/dialogs/mojibake_repair.py` erreichbar über Spalten-Kontextmenü (*„Encoding / Mojibake reparieren…“*) und Menü *Daten*, mit Preset-Auswahl (Deutsch / Französisch / Spanisch / Benutzerdefiniert), Kandidaten-Liste, Vorher/Nachher-Vorschautabelle und Option *„Neue Spalte anlegen“* vs. *„Spalte überschreiben“*.
  4. Unit-Tests in `tests/test_mojibake.py` für alle 3 Presets (`de`, `fr`, `es`), Doppel-Mojibake, Legacy-Codepages, Misch-Daten-Schutz sowie Undo/Redo-Invarianz.

#### Copy-Paste-Prompt für Phase 8 (Add-on)
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md (insbesondere Abschnitt 5, Phase 8).
Aufgabe – Implementiere das Add-on „Anti-Mojibaker“ (Encoding-/Mojibake-Reparatur mit Zielzeichensatz-Heuristik & Vorschau):

1. Erstelle `src/csv_editor/engine/mojibake.py` (streng ohne PySide6-Importe):
   - Definiere `CHARSET_PRESETS` für die 3 häufigsten Sonderzeichensätze:
     - `"de"` (Deutsch): `"äöüßÄÖÜ€"`
     - `"fr"` (Französisch): `"éèêëàâçùûüîïôœæÉÈÊËÀÂÇÙÛÜÎÏÔŒÆ€"`
     - `"es"` (Spanisch): `"áéíóúüñ¿¡ÁÉÍÓÚÜÑ€"`
   - Definiere Dataclasses `MojibakeCandidate(label, encode_as, decode_as, passes, score, sample_pairs)` und `MojibakeRepairConfig(col_ids, encode_as, decode_as, passes, only_suspicious, target_chars, in_place)`.
   - Implementiere `collect_non_ascii_sample(engine, col_id, max_samples=200, max_scan_batches=20)`: liest Batch-für-Batch nur die betroffene Spalte (Projektions-Pushdown!) und sammelt eindeutige Beispielwerte mit Nicht-ASCII-Zeichen.
   - Implementiere `detect_mojibake_candidates(samples, expected_chars=CHARSET_PRESETS["de"])`:
     - Prüft, ob erwartete Zielzeichen fehlen/selten sind und stattdessen unerwartete Sonderzeichen dominieren.
     - Testet systematisch Rückumwandlungen `(encode_as -> decode_as)` über `cp1252`, `latin-1`, `iso-8859-15`, `cp850`, `mac_roman`, `utf-8` (1-fach und 2-fach für Doppel-Mojibake).
     - Bewertet jede Hypothese über Zunahme der `expected_chars`, Abnahme unerwarteter Sonder-/Steuerzeichen und erfolgreiche fehlerfreie Rückkodierung; gibt die Top-Kandidaten mit `sample_pairs` (`[(original, repaired), ...]`) zurück.
   - Implementiere `repair_value(...)` mit Schutzmodus `only_suspicious=True` (lässt bereits saubere Werte mit erwarteten Zielzeichen unverändert und fällt bei `UnicodeEncodeError`/`UnicodeDecodeError` sicher auf den Originalwert zurück).
2. Erweitere `CsvEngine` (nur neue Methoden ergänzen, keine bestehenden Signaturen ändern!):
   - `analyze_mojibake(col_id, expected_chars=CHARSET_PRESETS["de"]) -> list[MojibakeCandidate]`
   - `apply_mojibake_repair(config, progress_cb=None, cancel_token=None) -> TableSnapshot` (Streaming in 65.536er Batches in neue Sidecar-`.arrow`-Datei, volle Undo/Redo-Integration).
3. Erstelle `src/csv_editor/ui/dialogs/mojibake_repair.py`:
   - Auswahl der Zielsprache/erwarteten Zeichen (Presets: „Deutsch“, „Französisch“, „Spanisch“ + „Benutzerdefiniert“).
   - Liste der erkannten Rückumwandlungs-Kandidaten (inkl. manueller Auswahl von `encode_as` / `decode_as` / Durchgänge).
   - Live-Vorschau-Tabelle (`Original` -> `Repariert`) mit Hervorhebung geänderter Werte.
   - Checkboxen: „Nur verdächtige Zellen umwandeln (Misch-Daten schützen)“ und „In neuer Spalte speichern“.
   - Integration ins Spalten-Kontextmenü und ins Menü „Daten“ (Ausführung asynchron über `TaskRunner` mit Fortschrittsdialog).
4. Schreibe Tests in `tests/test_mojibake.py` für alle 3 Presets (`de`, `fr`, `es`), UTF-8-als-CP1252, Doppel-Mojibake, CP850-als-CP1252, Misch-Daten-Schutz sowie Undo/Redo.
```

---

### Phase 9 (Add-on, ~5–6 h): Hintergrund-Rezept-Rekorder & 1-Klick-Vorlagen
> **Hinweis:** Der ursprünglich in Phase 9 enthaltene Python/Polars-String-Codegenerator (`export_recipe_to_polars_script`) wurde in **Phase 12** gezielt durch den fehlertoleranten Headless-CLI-Modus (`csv-editor run ...`) und `format_recipe_as_prompt()` ersetzt.

* **Motivation & Praxisnutzen:**
  Wiederkehrende CSV-Bereinigungen (z. B. wöchentliche 4-GB-Lieferanten-CSVs) erfordern oft exakt dieselbe Klickfolge: *Import mit CP1252 -> Spalte C filtern -> gefilterte Zeilen löschen -> Formel `=WENN(B2>100; B2*1.19; 0)` runterziehen -> Trimmen -> Mojibake reparieren -> Export*. Statt jedes Mal neu zu klicken oder manuell ein Skript zu schreiben, zeichnet der Editor die normale Arbeit im Hintergrund automatisch als lesbares **Rezept** auf.
* **Funktionsprinzip:**
  1. **Automatisches Hintergrund-Tracking (`RecipeRecorder`):**
     * Jede strukturierte Engine-Operation (Import-Config, Filter, Sortierung, Gefilterte Zeilen löschen, Duplikate entfernen, Spalte umbenennen/löschen/verschieben, Trimmen, Suchen & Ersetzen, Mojibake-Reparatur, Auto-Fill-Formel, Python-/Polars-Spaltenausdruck, Export-Config) wird als typisierter `RecipeStep` (JSON-serialisierbar, menschenlesbar) mitgeschnitten.
     * **Undo-Synchronisation:** Wird eine Aktion mit `Ctrl+Z` rückgängig gemacht, wird der zugehörige Schritt sauber aus dem aktiven Rezept entfernt (und bei `Ctrl+Y` wiederhergestellt).
  2. **Rezept-Panel / Dialog (Rezept-Ansicht):**
     * Zeigt die bisherigen Schritte als verständliche Liste (z. B. `1. Import (CP1252, ';')`, `2. Filter: Status == "STORNO"`, `3. Gefilterte Zeilen löschen`, `4. Formel-Spalte "Brutto": =WENN(B2>100; B2*1.19; 0)`, `5. Trimmen: Spalte "Kunde"`, `6. Export (UTF-8, ';')`).
     * Einzelne Schritte lassen sich vor dem Speichern deaktivieren oder löschen.
     * Unten zwei prominente Aktions-Buttons:
       * **„Als 1-Klick-Vorlage speichern“** (`.csvrecipe.json`):
         * Vorlagen können per **Drag-&-Drop** (neue 4-GB-CSV direkt auf eine Vorlage im Vorlagen-Drawer oder Startbildschirm ziehen) oder über *Datei -> Vorlage ausführen…* gestartet werden.
         * Führt alle Schritte vollautomatisch über `CsvEngine` im Hintergrund-Worker aus (Streaming, 65k-Batches, < 750 MB RAM, Fortschrittsbalken pro Schritt & Abbruch-Button) und schreibt direkt die fertige Zieldatei.
       * **„Als sauberes Python/Polars-Skript exportieren“** (`.py`):
         * Generiert ein **eigenständiges, gut lesbares und direkt lauffähiges Python-Skript** komplett **ohne GUI- und ohne `csv_editor`-Abhängigkeit** (nur Standardbibliothek + `polars`, z. B. für Linux-Server, Cronjobs, CI/CD).
         * Enthält CLI-Parameter (`argparse`: `--input`, `--output`), kommentierte Pipeline-Schritte, nutzt moderne Polars-Streaming-Syntax (`pl.scan_csv` / `collect(engine="streaming")` / `sink_csv`, `pl.String`) und übersetzt Calc-Formeln über den bestehenden `FormulaCompiler` direkt in sauberen Polars-Code (`pl.when(pl.col("Preis") > 100).then(...).otherwise(0)`).
* **Akzeptanzkriterien:**
  1. Neues Engine-Modul `src/csv_editor/engine/recipe.py` (100 % Qt-frei) mit:
     * Dataclasses `RecipeStep` und `Recipe` (JSON-Laden/Speichern mit Schema-Version `version: 1`).
     * `RecipeRunner`: Führt ein gespeichertes `Recipe` headless auf einer neuen Input-CSV aus und schreibt die Output-CSV (mit Schritt-Fortschritt und `CancelToken`).
     * `export_recipe_to_polars_script(recipe) -> str`: Erzeugt syntaktisch valides (`ast.parse`-geprüft!), PEP-8-sauberes Standalone-Python/Polars-Skript ohne `PySide6`- oder interne Paket-Imports.
  2. `CsvEngine` protokolliert alle unterstützten Transformationen im aktuellen `Recipe` (synchron zum `UndoManager`!).
  3. UI-Integration (`src/csv_editor/ui/dialogs/recipe_panel.py`):
     * Andockbares Panel oder Dialog *„Rezept & Automatisierung“* mit Schritt-Liste, Button **„Als 1-Klick-Vorlage speichern“**, Button **„Als sauberes Python/Polars-Skript exportieren“** (inkl. Code-Vorschau & Kopieren-Button) sowie **Vorlagen-Dropzone** (CSV auf Vorlage ziehen -> sofortige Ausführung mit Fortschrittsdialog).
  4. End-to-End-Tests in `tests/test_recipe_and_codegen.py`:
     * Zeichnet eine komplette Kette (*Import CP1252 -> Filter -> Gefilterte Zeilen löschen -> `=WENN(...)`-Formel -> Trimmen -> Export*) auf, speichert sie als `.csvrecipe.json`, wendet sie per `RecipeRunner` auf eine *zweite* CSV an und prüft das Ergebnis.
     * Exportiert dasselbe Rezept als Standalone-Python-Skript, führt das generierte `.py`-Skript per `subprocess.run([sys.executable, ...])` auf der zweiten CSV aus und verifiziert, dass die Ausgabe **identisch** zum `RecipeRunner`-Ergebnis ist!

#### Copy-Paste-Prompt für Phase 9 (Add-on)
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md (insbesondere Abschnitt 5, Phase 9).
Aufgabe – Implementiere das Add-on „Rezept-Rekorder, 1-Klick-Vorlagen & Standalone Python/Polars-Skript-Export“:

1. Erstelle `src/csv_editor/engine/recipe.py` (streng ohne PySide6-Importe):
   - Definiere `RecipeStep(kind, params, label, enabled=True)` und `Recipe(version=1, name, created_at, import_config, steps, export_config)` mit `to_json()` / `from_json()`.
   - Unterstützte Step-Typen: `filter`, `sort`, `delete_filtered_rows`, `deduplicate`, `rename_column`, `drop_column`, `reorder_columns`, `trim`, `find_replace`, `mojibake_repair`, `formula_column` (inkl. Calc-Formel & Polars-Ausdruck), `expression_column`.
   - Implementiere `RecipeRunner.run(recipe, input_path, output_path, progress_cb=None, cancel_token=None)`: führt das komplette Rezept über eine isolierte `CsvEngine`-Instanz aus (inkl. sauberem `engine.close()` im `finally`-Block, Streaming & RAM-Limit einhaltend).
   - Implementiere `export_recipe_to_polars_script(recipe) -> str`:
     - Erzeugt ein voll lauffähiges, sauber kommentiertes Standalone-Python-Skript mit `argparse` (`--input`, `--output`) und `polars` (moderne Syntax: `pl.String`, `sink_csv` / `collect(engine="streaming")`).
     - Nutzt den vorhandenen `FormulaCompiler` aus `formulas.py`, um Calc-Formeln wie `=WENN(B2>100; B2*1.19; 0)` direkt in lesbare Polars-Ausdrücke zu übersetzen.
     - Bei nicht-UTF-8-Encodings (z. B. `cp1252`) generiert das Skript eine saubere Streaming-Konvertierung bzw. `encoding`-Behandlung, damit es ohne `csv_editor`-Installation auf jedem Server/Cronjob läuft.
2. Integriere die automatische Rezept-Aufzeichnung in `CsvEngine`:
   - Halte den Rezept-Schritt synchron zu jedem `TableSnapshot` im `UndoManager`, sodass `undo()` / `redo()` automatisch auch das aktive Rezept synchron halten.
   - Ergänze `engine.get_active_recipe() -> Recipe`.
3. Erstelle `src/csv_editor/ui/dialogs/recipe_panel.py`:
   - Zeigt alle aufgezeichneten Schritte in Klartext (mit Checkbox zum Aktivieren/Deaktivieren einzelner Schritte).
   - Zwei klare Haupt-Buttons:
     1. „Als 1-Klick-Vorlage speichern“ (`.csvrecipe.json`) + Vorlagen-Manager/Dropzone im Hauptfenster (CSV per Drag-&-Drop auf Vorlage ziehen -> fragt optional nach Zieldatei oder speichert `<name>_processed.csv` und startet den Batch-Lauf im `TaskRunner`).
     2. „Als sauberes Python/Polars-Skript exportieren“ (mit Syntax-/Code-Vorschau, „Kopieren“ und „Als .py speichern“).
4. Schreibe End-to-End-Tests in `tests/test_recipe_and_codegen.py`:
   - Testet Aufzeichnung inkl. `undo()`/`redo()`-Synchronisation.
   - Testet `RecipeRunner` auf einer neuen CSV-Datei.
   - Führt das per `export_recipe_to_polars_script` generierte `.py`-Skript in einem echten Subprozess (`subprocess.run`) aus und prüft, dass das Ergebnis exakt mit dem `RecipeRunner`-Output übereinstimmt.
```


---

### Phase 10 (Add-on, ~1,5–2 h): Adaptiver RAM-Turbo-Modus (Vorstufe: Read-Cache & Speicherprofile)
> **Hinweis:** Die in Phase 10 eingeführten Profile (`"eco"`, `"auto"`, `"turbo"`) wurden in **Phase 14** von einem reinen Lese-Cache zu einem echten **Spillable RAM-First BlockStore (Write-Back mit 0 Bytes Temp-Disk-Write + automatischem LZ4-Disk-Spillover)** sowie chunked `collect_batches`-Import weiterentwickelt.

* **Motivation & Praxisnutzen:**
  In den Phasen 1–9 arbeitet die Engine bewusst im strengen **8-GB-Laptop-Sparmodus** (`< 400–750 MB RSS`), indem 65.536er Arrow-Batches konsequent von Disk gestreamt werden. Auf stärkeren Büro-PCs oder **AWS-VMs / WorkSpaces** (typisch 4 vCPUs / **16 GB RAM** bzw. 8 vCPUs / **32 GB RAM**) verschenkt reines Disk-Streaming jedoch enormes Tempo – insbesondere weil Standard-AWS-Festplatten (`EBS gp3`) auf **125 MB/s und 3.000 IOPS** gedrosselt sind. Gibt man dort kontrolliert mehr RAM frei, laufen wiederholtes Filtern, Suchen, Sortieren, Scrollen auf sortierten Sichten und Formel-Berechnungen **3x bis 10x schneller** komplett aus dem Arbeitsspeicher, ohne die Out-of-Core-Sicherheit bei übergroßen Dateien zu verlieren.
* **Funktionsprinzip:**
  1. **Drei Speicherprofile (`MemoryMode = Literal["eco", "auto", "turbo"]`):**
     * **`"eco"` (Sparmodus für 8-GB-Laptops):** Striktes Block-Cache-Budget von `256 MB` – garantiert weiterhin `< 750 MB` Prozess-RSS selbst bei 5-GB-Dateien (alle bestehenden Skalierungstests aus Phase 7 laufen in diesem Modus unverändert weiter!).
     * **`"auto"` (Standard auf Desktop & AWS):** Ermittelt beim Start und dynamisch über `psutil.virtual_memory().available` das sichere Cache-Budget (z. B. `50 %` des aktuell freien Systemspeichers, mindestens `256 MB`, gedeckelt auf max. `75 %` des freien RAMs). Auf einer 16-GB-AWS-Instanz stehen so automatisch **~5–6 GB RAM-Cache** bereit, auf einem knappen 8-GB-Laptop bleibt er automatisch klein.
     * **`"turbo"` / Manuelles Limit:** Frei einstellbares Budget in MB/GB über die Einstellungen.
  2. **Byte-budgetierter LRU-Spaltenblock-Cache im `TempStore`:**
     * `TempStore` kapselt ohnehin alle Batch-Lesezugriffe (`(ipc_path, batch_idx, col_name)`). Ein vorgeschaltetes `OrderedDict` hält einmal gelesene oder frisch berechnete PyArrow-/Polars-Spaltenblöcke direkt im RAM und führt exakt Buch über `sum(chunk.nbytes)`.
     * Passt eine 2–4 GB große CSV auf der 16-GB-AWS-Maschine ins Budget, wird die langsame EBS-Platte **nur ein einziges Mal** berührt – alle nachfolgenden Filter-, Such-, Sortier- und Formel-Läufe sowie das Scrollen nach komplexer Sortierung lesen in **0 ms Disk-I/O** mit voller RAM-Bandbreite (~30 GB/s).
     * Öffnet jemand trotzdem eine 12-GB-Datei, verdrängt der LRU-Cache die ältesten Blöcke nahtlos (`popitem(last=False)`), da jede Spalte weiterhin sicher als `.arrow`-Datei im Session-Temp-Ordner liegt (**kein Out-of-Memory-Absturz möglich**).
  3. **Polars Multi-Core Turbo-Import (Gang 1 aktivieren):**
     * Steht genügend freier RAM bereit (`available_ram >= 2.5 * file_size`, mindestens 2 GB frei) und erkennt `sniff_csv` kompatibles UTF-8 mit `\n`/`\r\n`, nutzt `importer.py` zuerst Polars’ parallelen Rust-Scanner über alle verfügbaren vCPUs (~5–10x schnellerer Erst-Import) und fällt bei `ComputeError` (z. B. unescaped Quotes mitten in der Datei) automatisch und verlustfrei auf den fehlertoleranten Streaming-Parser (Gang 2) zurück.
* **Akzeptanzkriterien:**
  1. `psutil` wird in `pyproject.toml` von `[project.optional-dependencies].dev` in die regulären `dependencies` verschoben.
  2. `TempStore` unterstützt ein zur Laufzeit änderbares `ram_budget_bytes`-Limit mit exaktem Byte-Accounting, LRU-Eviction und sofortiger Cache-Bereinigung bei `release_unreferenced(...)` sowie `close_all()`.
  3. Keine bestehenden öffentlichen Signaturen in `types.py` oder `csv_engine.py` werden gebrochen (nur optionale Parameter mit Default-Werten + neue Methode `engine.set_memory_mode(mode, custom_limit_mb=None)`).
  4. Menüpunkt unter *Ansicht / Einstellungen* (`Speichermodus: Automatisch | Sparsam (< 500 MB) | Turbo…`) + erweiterte Statusleisten-Anzeige (`RAM: 1.240 MB | Cache: 890 / 5.120 MB [Auto]`).
  5. Tests in `tests/test_adaptive_cache.py` prüfen:
     * Bei kleinem Budget (`64 MB`) greift die LRU-Verdrängung exakt und hält das Limit ein.
     * Bei großem Budget (`2 GB`) verursacht ein zweiter Filter-/Suchlauf auf denselben Spalten **0 physische Datei-Reads** im `TempStore` (100 % Cache-Hit-Rate).
     * `tests/test_memory_and_scale.py` bleibt im `"eco"`-Profil strikt unter `< 750 MB RSS`.

#### Copy-Paste-Prompt für Phase 10 (Add-on)
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md (insbesondere Abschnitt 5, Phase 10).
WICHTIG: Phasen 1–7 bleiben im "eco"-Profil weiterhin an das < 750 MB RSS Limit gebunden; in Phase 10 ergänzen wir ein konfigurierbares RAM-Budget für stärkere 16–32 GB Rechner / AWS-Instanzen, OHNE bestehende öffentliche Methodensignaturen in `types.py` oder `csv_engine.py` umzubenennen!

Aufgabe – Implementiere das Add-on „Adaptiver RAM-Turbo-Modus (LRU Arrow-Block-Cache & Multi-Core-Import)“:

1. Verschiebe `psutil>=6.0.0` in `pyproject.toml` in die regulären `dependencies`.
2. Erweitere `src/csv_editor/engine/types.py` rückwärtskompatibel um `MemoryMode = Literal["eco", "auto", "turbo"]` und `MemoryStatus(mode, rss_bytes, cache_used_bytes, cache_budget_bytes, hit_count, miss_count)`.
3. Erweitere `src/csv_editor/engine/temp_store.py` um einen Thread-sicheren, Byte-budgetierten `OrderedDict`-LRU-Cache für gelesene und neu geschriebene Spalten-Batches (`(path, batch_idx, col_name)`):
   - `"eco"`: festes Cache-Budget `256 * 1024 * 1024` Bytes (damit bleibt Gesamt-RSS sicher < 750 MB).
   - `"auto"`: berechnet das Budget über `psutil.virtual_memory().available` (50 % des aktuell freien RAMs, min. 256 MB).
   - `"turbo"`: nutzt ein benutzerdefiniertes Limit in MB (Default 70 % des freien RAMs).
   - Beim Verkleinern des Budgets zur Laufzeit sowie in `release_unreferenced` und `close_all` werden überzählige bzw. verwaiste Blöcke sofort aus dem Cache entfernt.
   - Vergrößere im `"auto"`/`"turbo"`-Modus ab >= 2 GB Budget auch die `VirtualCsvTableModel`-`PageCache`-Kapazität dynamisch von 8 auf 64 Seiten, damit schnelles Scrollen selbst auf komplett umsortierten 10M-Zeilen-Tabellen verzögerungsfrei bleibt.
4. Erweitere `src/csv_editor/engine/importer.py` um den optionalen Gang-1-Fastpath:
   - Wenn `memory_mode != "eco"`, genügend freier RAM vorhanden ist und `cfg.encoding` UTF-8-kompatibel sowie `line_terminator` in `("auto", "\n", "\r\n")` (ohne erkannte pure `\r`-Zeilen im Sniffer) ist, versuche den schnellen Multi-Core-Import über Polars (`pl.scan_csv` -> 65.536er unkomprimierte IPC-Batches). Fange `pl.exceptions.PolarsError` sauber ab und falle automatisch auf den fehlertoleranten Streaming-Importer (Gang 2) zurück.
5. Ergänze in `CsvEngine` `set_memory_mode(mode: MemoryMode, custom_budget_mb: int | None = None) -> MemoryStatus` und `get_memory_status() -> MemoryStatus` (Default im Konstruktor: `memory_mode: MemoryMode = "eco"` für deterministische Tests, in `MainWindow` beim App-Start auf `"auto"` umschaltbar und per `QSettings` speicherbar).
6. Ergänze im Menü „Ansicht“ / „Einstellungen“ die Auswahl des Speichermodus (`Automatisch (empfohlen)`, `Sparsam – 8 GB Laptop (< 500 MB)`, `Turbo – Workstation / AWS…`) und zeige Cache-Belegung + Modus kompakt in der Statusleiste an.
7. Schreibe `tests/test_adaptive_cache.py` (prüft LRU-Byte-Limit, 100 % Cache-Hits beim zweiten Scan ohne erneuten Disk-Read, sofortige Freigabe beim Wechsel von `"turbo"` auf `"eco"` sowie Fallback von Gang 1 auf Gang 2 bei kaputten Quotes) und stelle sicher, dass `tests/test_memory_and_scale.py` grün bleibt.
```

---

### Phase 11 (Add-on, ~1 h): Kaskadierender AutoFilter

* **Motivation & Praxisnutzen:**
  Sind bereits Filter auf *anderen* Spalten aktiv (z. B. `Land == "DE"`), soll das AutoFilter-Popup für `Stadt` wie in Excel / LibreOffice Calc kaskadierend nur noch die eindeutigen Werte der bereits durch die *übrigen* Spaltenfilter eingeschränkten Zeilen anzeigen. Für die aktuell geöffnete Spalte selbst bleiben deren bisherige Werte weiter sichtbar, damit man Häkchen problemlos wieder setzen kann.
* **Gestrichen:** Der ursprünglich hier vorgesehene Punkt *„Ausführbare `mode="python"`-Ausdrücke im Standalone-Polars-Skript-Export“* wurde bewusst gestrichen.
* **Akzeptanzkriterien:**
  1. `distinct_column_sample_op` / `CsvEngine.distinct_column_sample` unterstützt kaskadierendes Sampling (berücksichtigt aktive Filter aller *anderen* Spalten, schließt den eigenen Spaltenfilter aus; optionaler Parameter `cascade: bool = True` erhält volle Rückwärtskompatibilität).
  2. Test in `tests/test_filter_sort_mass_ops.py` für kaskadierendes 2-Spalten-AutoFilter-Verhalten (sowohl ohne als auch mit bereits aktivem Eigenfilter auf der Zielspalte sowie `cascade=False`).


---

### Phase 12 (Verschlankung / Refactoring, ~1–1,5 h): Polars-Codegenerator entfernen -> Headless-CLI (`csv-editor run`) & KI-Prompt-Export

* **Motivation & Praxisnutzen:**
  Der in Phase 9/11 gebaute String-Codegenerator (`export_recipe_to_polars_script`, > 600 Zeilen Template-Logik in `recipe.py`) hat in der Praxis zwei strukturelle Nachteile:
  1. **Fehlertoleranz-Lücke:** Ein generiertes Standard-Polars-Skript (`pl.scan_csv`) bricht genau an den kaputten Praxis-CSVs (CP1252-Sonderfälle, gemischte `\r`/`\n`-Zeilenenden, unescaped Quotes, Jagged Rows) ab, die unsere `CsvEngine` mühelos verarbeitet.
  2. **Unnötige Wartungslast im KI-Zeitalter:** Wer wirklich ein individuelles Server-Skript (Polars, DuckDB, SQL, S3-Upload) braucht, erhält aus einer sauberen Rezept-Beschreibung per KI in Sekunden besseren Code als aus einem starren Generator – und wer einfach nur die Vorlage automatisiert auf einem Server/Cronjob laufen lassen will, fährt mit einem **direkten Headless-CLI-Modus derselben Engine** zu 100 % konsistent und wartungsfrei.
* **Ziel der Verschlankung:**
  1. **Streichung des Polars-Skript-Generators:** Entfernt `export_recipe_to_polars_script` samt allen privaten Codegen-Hilfsfunktionen (~600 Zeilen Bloat) aus `src/csv_editor/engine/recipe.py`. `Recipe`, `RecipeStep` und `RecipeRunner` (die 1-Klick-Vorlagen-Ausführung) bleiben vollständig erhalten!
  2. **Headless-CLI für Server & Automatisierung (`csv-editor run`):**
     * Erweitert `src/csv_editor/main.py`, sodass neben dem normalen GUI-Start (`csv-editor` bzw. `csv-editor datei.csv`) der Subcommand
       `csv-editor run <vorlage.csvrecipe.json> --input <rein.csv> [--output <raus.csv>]`
       unterstützt wird.
     * **Wichtig:** Im `run`-Pfad wird **`PySide6` überhaupt nicht importiert**, sodass gespeicherte `.csvrecipe.json`-Vorlagen auch auf Headless-Linux-Servern / AWS-Instanzen ohne Grafikoberfläche mit exakt derselben fehlertoleranten Engine und Text-Fortschrittsanzeige durchlaufen!
  3. **Schlanker „Als KI-Prompt / Spezifikation kopieren“-Helfer (`format_recipe_as_prompt`):**
     * Statt 600 Zeilen Python-Codegenerator erzeugt eine ~30-zeilige Funktion `format_recipe_as_prompt(recipe: Recipe) -> str` eine präzise, menschen- und KI-lesbare Pipeline-Spezifikation (Import-Einstellungen, aktive Transformationsschritte in Klartext + JSON-Block, Export-Format).
  4. **Fokussierter Rezept-Dialog (`recipe_panel.py`):**
     * Behält Schritt-Checkliste, **„Als 1-Klick-Vorlage speichern (.csvrecipe.json)“**, **„Vorlage laden“** und die **Drag-&-Drop-Vorlagen-Dropzone** bei.
     * Ersetzt die rechte Polars-Codevorschau durch eine schlanke Vorschau von **CLI-Befehl (`csv-editor run ...`) + Rezept-Spezifikation** mit zwei Kopier-Buttons (*„CLI-Befehl kopieren“* & *„Als KI-Prompt / JSON kopieren“*).
* **Akzeptanzkriterien:**
  1. `src/csv_editor/engine/recipe.py` enthält keinen Polars-String-Codegenerator mehr (< 450 Zeilen statt > 1.000 Zeilen), exportiert dafür `format_recipe_as_prompt(recipe: Recipe) -> str`. Öffentliche Signaturen in `types.py` und `csv_engine.py` bleiben unangetastet.
  2. `csv-editor run vorlage.csvrecipe.json --input a.csv --output b.csv` läuft komplett ohne Qt/Display durch, gibt sauberen Fortschritt auf `stderr`/`stdout` aus und liefert Exit-Code `0` (bzw. `!= 0` bei Fehlern). `csv-editor` und `csv-editor datei.csv` starten weiterhin wie gewohnt die Desktop-GUI.
  3. `RecipePanelDialog` zeigt keine Polars-Skript-Export-Buttons mehr, sondern 1-Klick-Vorlagen, Dropzone, CLI-Einzeiler und KI-Prompt-Export.
  4. Alle Tests (inkl. aktualisierter `tests/test_recipe_and_codegen.py` für `RecipeRunner`, Undo/Redo-Sync, `format_recipe_as_prompt` und Headless-CLI `main(["run", ...])`) sowie `ruff check` laufen fehlerfrei durch.

#### Copy-Paste-Prompt für Phase 12 (Verschlankung)
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md (Abschnitt 5, Phase 12) sowie die bestehenden Dateien `src/csv_editor/engine/recipe.py`, `src/csv_editor/ui/dialogs/recipe_panel.py`, `src/csv_editor/main.py` und `tests/test_recipe_and_codegen.py`.
WICHTIG: Veränderte KEINE bestehenden öffentlichen Signaturen in `src/csv_editor/engine/types.py` oder `src/csv_editor/engine/csv_engine.py`!

Aufgabe – Implementiere Phase 12 (Verschlankung: Polars-Codegenerator entfernen -> Headless-CLI `csv-editor run` & KI-Prompt-Export):

1. Verschlanke `src/csv_editor/engine/recipe.py`:
   - Entferne `export_recipe_to_polars_script` und sämtliche nur für die Polars-Codegenerierung genutzten Hilfsfunktionen und ungenutzten Imports.
   - Behalte `RecipeStep`, `Recipe` und `RecipeRunner` unverändert funktionsfähig bei.
   - Implementiere `format_recipe_as_prompt(recipe: Recipe) -> str`: erzeugt eine kompakte, strukturierte Markdown-/Text-Spezifikation (Import-Parameter, nummerierte aktive Schritte in Klartext, Export-Parameter sowie den JSON-Block des Rezepts), ideal als Dokumentation oder direkter Prompt für beliebige KI-Modelle.
2. Erweitere `src/csv_editor/main.py` um den Headless-CLI-Modus:
   - Wenn `args[0] == "run"`: parse per `argparse` `<recipe_path>`, `--input` / `-i` (Pfad zur Quell-CSV) und optional `--output` / `-o` (Default: `<input_stem>_processed.csv`), OHNE `PySide6` oder `csv_editor.ui` auf Top-Level zu importieren (Lazy-Import von `run_app` nur im GUI-Zweig, damit `csv-editor run` auf Headless-Servern ohne Display läuft!).
   - Lade das `Recipe` aus der `.csvrecipe.json`-Datei, führe `RecipeRunner.run(...)` mit Konsolen-Fortschrittsausgabe aus und gib `0` bei Erfolg bzw. `1` mit klarer Fehlermeldung auf `stderr` zurück.
   - Alle anderen Aufrufe (`csv-editor` ohne Argumente oder `csv-editor pfad/zur/datei.csv`) starten weiterhin unverändert die GUI über `run_app(initial_file=...)`.
3. Passe `src/csv_editor/ui/dialogs/recipe_panel.py` an:
   - Entferne den Import und die Buttons für den Polars-Skript-Export.
   - Zeige im rechten Bereich eine schreibgeschützte Vorschau aus fertigem Headless-CLI-Befehl (`csv-editor run "<name>.csvrecipe.json" --input input.csv --output output.csv`) und `format_recipe_as_prompt(recipe)`.
   - Biete klare Buttons für „Als 1-Klick-Vorlage speichern (.csvrecipe.json)“, „CLI-Befehl kopieren“ und „Als KI-Prompt / Spezifikation kopieren“ sowie weiterhin die CSV-Drag-&-Drop-Dropzone.
4. Aktualisiere `tests/test_recipe_and_codegen.py`:
   - Entferne die alten Polars-Codegen-Tests und ersetze sie durch Tests für `format_recipe_as_prompt(recipe)` und den echten Headless-CLI-Aufruf `main(["run", str(recipe_file), "--input", str(in_csv), "--output", str(out_csv)])` (inkl. Prüfung, dass `out_csv` exakt dem erwarteten Ergebnis entspricht).
   - Führe `pytest` und `ruff check` über das gesamte Projekt aus, bis alles grün ist.
```

---

### Phase 13 (Stabilisierung & Datensicherheit, ~3 h): Atomarer Export, Echter Speicher-Workflow & UI-Bugfixes

* **Motivation & Praxisnutzen:**
  Für den produktiven Einsatz als Alltags-Alternative zu LibreOffice Calc müssen Überschreib-Vorgänge absturz- und abbruchsicher sein, das Dateiformat beim Speichern erhalten bleiben und subtile Interaktionsfehler in `SpreadsheetTableView` / `VirtualCsvTableModel` behoben werden.
* **Umfang & Akzeptanzkriterien:**
  1. **Atomarer CSV-Export (`exporter.py`):** Schreibt zunächst in eine versteckte `.part`-Datei im Zielordner (`flush` + `os.fsync`) und ersetzt die Zieldatei erst nach vollständigem Abschluss per `os.replace()`. Ein Abbruch (`OperationCancelledError`) oder Fehler löscht niemals eine bestehende Originaldatei.
  2. **Dialekt-Erhalt, Dirty-Tracking & `Strg+S` vs. `Strg+Umschalt+S` (`main_window.py`, `export_dialog.py`):**
     * Merkt sich beim Öffnen/Speichern Encoding, Trennzeichen, Quote-Char, Zeilenende und Header-Status.
     * Markiert ungespeicherte Änderungen mit `*` im Fenstertitel (synchron zu Undo/Redo) und warnt beim Schließen (`closeEvent`) oder Neu-Öffnen mit *Speichern / Verwerfen / Abbrechen*.
     * `Strg+S` speichert direkt atomar in die geöffnete Datei zurück (mit Sicherheitsrückfrage, falls aktive Filter Zeilen ausblenden); `Strg+Umschalt+S` öffnet den mit dem aktuellen Datei-Dialekt vorbelegten Export-Dialog.
  3. **Grid-, Formel- & Navigations-Korrekturen:**
     * **Frozen-Columns-Fix (`table_view.py`):** `_on_frozen_section_resized` ignoriert ausgeblendete Spalten `>= _frozen_column_count`, sodass Spalten `B..Z` beim Fixieren niemals auf `0 px` Breite kollabieren; `showEvent` synchronisiert die Overlay-Geometrie zuverlässig.
     * **Formel-Anzeige im `PageCache` (`table_model.py`):** `setData()` schreibt bei Formeln (`=...`) den berechneten Ergebniswert statt des Formeltexts in den `PageCache`.
     * **`Ctrl+R` (`fill_right_selection`):** Verschiebt relative Spaltenbezüge in Calc-Formeln (`=B2*1.19` -> `=C2*1.19`, `$B2` bleibt `$B2`) und verarbeitet große Bereiche ohne unbegrenzte Python-Tupel-Listen.
     * **Nicht-blockierendes `find_next` & `Ctrl+Pfeil`:** Weitersuche und Block-Sprünge auf großen Tabellen laufen asynchron über `TaskWorker` mit `CancelToken`.
     * **Spalten-Reihenfolge (`reorder_columns`):** In `CsvEngine` und `RecipeRunner` vollständig unterstützt; Qt-`&&`-Escaping in allen Dialog-Gruppentiteln bereinigt.

---

### Phase 14 (Kern-Upgrade, ~4 h): Spillable RAM-First `TempStore`, Chunked Polars-Import & LZ4-Disk-Spillover

* **Motivation & Praxisnutzen:**
  Auf **Amazon WorkSpaces / VDI / 16–32-GB-Workstations** mit gedrosselten EBS-/Netzwerk-Festplatten und aktivem Echtzeit-Virenscanner auf `%TEMP%` bremst unnötiges Durchschreiben unkomprimierter Multi-GB-`.arrow`-Dateien jede Aktion aus. Gleichzeitig muss dasselbe Tool im `"eco"`-Profil auf **8-GB-Laptops** weiterhin strikt unter `< 750 MB` Prozess-RSS bleiben.
* **Funktionsprinzip:**
  1. **Write-Back / Spillable `TempStore` (`temp_store.py`):**
     * Kapselt sämtliche Arrow-IPC-Schreib- und Lesezugriffe über `temp_store.create_writer(path, schema)` und `temp_store.open_reader(path)` (kein `pa.OSFile` außerhalb von `temp_store.py`!).
     * Solange die geschriebenen `65.536`-Zeilen-`RecordBatch`-Blöcke in `_cache_budget_bytes` passen (`"auto"` / `"turbo"`), verbleiben Basisdaten, `UInt32`-RowIndex-Dateien und Sidecar-Spalten **ausschließlich im RAM (`0 Bytes` Disk-Write, `0` angelegte `.arrow`-Dateien in `%TEMP%`)**.
     * Wird das Budget überschritten (z. B. im `"eco"`-Modus bei `128 MB`, bei sehr großen Dateien oder beim Herunterschalten des Speichermodus zur Laufzeit), lagert `TempStore` die ältesten Daten bzw. laufende Streams automatisch mit **`pa.ipc.IpcWriteOptions(compression="lz4")`** (~60–80 % kleiner bei vollem O(1)-Batch-Seeking) auf Disk aus.
  2. **Chunked Multi-Core Polars-Import (`importer.py`):**
     * Gang 1 nutzt `pl.scan_csv(...).collect_batches(chunk_size=65_536, lazy=True)` statt monolithischem `.collect()`. Dadurch entfällt der doppelte Voll-RAM-Peak, der Fortschritt und `CancelToken` greifen alle `65.536` Zeilen, und bei `PolarsError` (z. B. kaputtes Quote mitten in der Datei) wird der angefangene Stream verworfen und nahtlos auf Gang 2 umgeschaltet.
* **Akzeptanzkriterien:**
  1. Kein Engine-Modul außerhalb von `temp_store.py` ruft direkt `pa.OSFile` oder `pa.ipc.new_file` auf; alle Signaturen in `types.py` und `csv_engine.py` bleiben abwärtskompatibel (`MemoryStatus` ergänzt optionale Telemetrie-Felder mit Default `0`).
  2. Im `"turbo"`/`"auto"`-Modus mit ausreichendem Budget durchläuft eine komplette Sitzung (*Import -> Filter -> Sort -> Auto-Fill-Formel -> Mojibake-Reparatur -> Duplikate entfernen -> Undo/Redo*) mit **`disk_write_count == 0`** und **0 physischen `.arrow`-Dateien** auf Disk.
  3. Beim Überschreiten des Budgets oder Wechsel von `"turbo"` auf `"eco"` werden Daten verlustfrei LZ4-komprimiert auf Disk ausgelagert (`cache_used_bytes <= cache_budget_bytes`).
  4. `tests/test_memory_and_scale.py` bleibt im `"eco"`-Profil bei 1M–5M Zeilen strikt unter `< 750 MB RSS` und räumt beim Schließen alle Handles und Dateien restlos ab.


---

### Phase 15 (Add-on, ~3–4 h): Datumsformate umstellen & Spalten-Datumssteuerung wie in LibreOffice Calc

* **Motivation & Praxisnutzen:**
  Im CSV-Alltag treffen ständig unterschiedliche Datumsformate aufeinander: US-Exporte (`12/31/2026` bzw. mehrdeutiges `04/05/2026`), ISO-Zeitstempel (`2026-12-31T14:30:00`), deutsche Formate (`31.12.2026`, `31.12.26`), kompakte ERP-Daten (`20261231`) oder Excel-Serienzahlen (`46022`). In LibreOffice Calc löst man das an zwei Stellen:
  1. **Beim CSV-Import** über die Spaltentyp-Auswahl am Vorschau-Spaltenkopf (`Standard`, `Text`, `Datum (TMJ)`, `Datum (MTJ)`, `Datum (JMT)`), um mehrdeutige Tag/Monat-Dreher sofort richtig zu interpretieren.
  2. **In der geöffneten Tabelle** über *Zellen/Spalte formatieren (`Strg+1`)*, um eine Datumsspalte mit wenigen Klicks in jedes gewünschte Zielformat (z. B. `31.12.2026`, `2026-12-31`, `31.12.2026 14:30` oder ein eigenes Muster wie `TT.MM.JJJJ`) umzustellen – und chronologisch korrekt zu sortieren (`31.12.2025` vor `02.01.2026`!).
* **Funktionsprinzip:**
  1. **Engine-Modul `src/csv_editor/engine/dates.py` (100 % Qt-frei, vektorisiert über 65k-Batches):**
     * **Quellformat-Modi (Auto + explizite Reihenfolge wie in Calc):**
       * `"auto_dmy"` (Standard Europa: `TMJ` vor `MTJ`, erkennt ISO `YYYY-MM-DD`, `DD.MM.YYYY`, `DD/MM/YYYY`, `DD-MM-YYYY`, optionale Uhrzeit `HH:MM[:SS]`, ISO-8601 mit `T`/`Z`),
       * `"dmy"` (`Tag-Monat-Jahr / TMJ`),
       * `"mdy"` (`Monat-Tag-Jahr / MTJ` für US-CSVs wie `04/25/2026`),
       * `"ymd"` (`Jahr-Monat-Tag / JMT` inkl. `YYYYMMDD`),
       * `"excel_serial"` (Excel-Tageszahlen wie `45658`) & `"unix_ts"` (Sekunden/Millisekunden),
       * sowie benutzerdefiniertes Quellmuster.
     * **Zielformat-Bibliothek + LibreOffice-Formatcodes:**
       * Fertige Calc-Presets mit Beispielvorschau: `31.12.1999 (TT.MM.JJJJ)`, `31.12.99 (TT.MM.JJ)`, `1999-12-31 (JJJJ-MM-TT)`, `12/31/1999 (MM/TT/JJJJ)`, `31/12/1999 (TT/MM/JJJJ)`, `31.12.1999 13:37:00 (TT.MM.JJJJ HH:MM:SS)`, `1999-12-31 13:37:00`, `31. Dez 1999 (TT. MMM JJJJ)`, `Dezember 1999 (MMMM JJJJ)`, `Q4 1999 / KW`.
       * **Calc-Muster-Übersetzer:** Akzeptiert im Freitextfeld sowohl vertraute deutsche/englische Calc-Codes (`TT.MM.JJJJ`, `DD.MM.YYYY`, `JJJJ-MM-TT`, `HH:MM:SS`) als auch `strftime`-Codes (`%d.%m.%Y`) und übersetzt sie sauber für Polars `.dt.strftime(...)`.
     * **Fehlertoleranz (`keep_unparsed=True`):** Zellen mit Text wie `"offen"`, `"k.A."` oder ungültigen Daten werden **niemals** stillschweigend zu leeren Zellen gelöscht, sondern behalten ihren Originalwert!
     * **Out-of-Core-Ausführung:** Läuft Batch-für-Batch (`BATCH_SIZE = 65_536`) mit Polars-Vektorisierung über `TempStore` in eine neue Sidecar-Spalte (volles O(1)-Undo/Redo, RAM-First im `"auto"`/`"turbo"`-Modus, `< 750 MB` im `"eco"`-Modus).
  2. **Spaltentyp-Auswahl im Import-Assistenten (`import_wizard.py` & `importer.py`):**
     * Wie in LibreOffice Calc lässt sich im Import-Assistenten pro Vorschau-Spalte (per Klick auf den Spaltenkopf oder Dropdown über der ausgewählten Vorschau-Spalte) der Typ wählen: `Standard`, `Text`, `Datum (TMJ)`, `Datum (MTJ – US)`, `Datum (JMT)`.
     * Bei gewähltem Datumstyp normalisiert der Importer die Spalte direkt beim Einlesen verlustfrei ins gewählte Standard-Datumsformat (Default `JJJJ-MM-TT` oder `TT.MM.JJJJ` wählbar).
  3. **Dialog „Datumsformat umstellen…“ (`src/csv_editor/ui/dialogs/date_format_dialog.py`):**
     * Erreichbar per **`Strg+1`** (Calc-Standard!), Spaltenkopf-Kontextmenü (*„Datumsformat umstellen…“*) und Menü *Daten*.
     * Zeigt Quell-Interpretation (`Auto (TMJ)`, `TMJ`, `MTJ (US)`, `JMT`, …), Liste der LibreOffice-Zielformate, Eingabefeld für eigenen Formatcode (`TT.MM.JJJJ`), Zielwahl (*„Spalte überschreiben“* vs. *„Als neue Spalte einfügen“*) und eine **sofortige 20-Zeilen-Live-Vorschau (`Vorher -> Nachher`)**.
  4. **Chronologische Sortierung & Rezept-Integration (`operations.py` & `recipe.py`):**
     * Beim Sortieren erkennt `operations.py` deutsche und internationale Datumsspalten (`TT.MM.JJJJ`, `TT.MM.JJJJ HH:MM:SS`, `JJJJ-MM-TT`), sodass `"31.12.2025"` chronologisch korrekt **vor** `"02.01.2026"` sortiert wird!
     * Zeichnet Datums-Umstellungen automatisch als `RecipeStep` (`kind="convert_date_format"`) für 1-Klick-Vorlagen (`.csvrecipe.json`) und `csv-editor run` auf.
* **Akzeptanzkriterien:**
  1. Keine bestehenden öffentlichen Klassen-, Feld- oder Methodensignaturen in `types.py` und `csv_engine.py` werden umbenannt (`CsvImportConfig` erhält nur optionale Felder mit Default-Werten; `CsvEngine` ergänzt `preview_date_conversion` und `convert_date_format`).
  2. US-Datum `"04/05/2026"` wird mit Quelle `MTJ (US)` zu `"05.04.2026"` (`TT.MM.JJJJ`) und mit Quelle `TMJ` zu `"04.05.2026"`; unparsbare Werte (`"N/A"`) bleiben bei `keep_unparsed=True` erhalten.
  3. Sowohl LibreOffice-Formatcodes (`TT.MM.JJJJ`, `JJJJ-MM-TT HH:MM`) als auch `DD.MM.YYYY` und `%d.%m.%Y` funktionieren identisch.
  4. Eine auf `TT.MM.JJJJ` formatierte Spalte wird aufsteigend chronologisch sortiert (`02.01.2025`, `15.06.2025`, `01.01.2026` statt alphabetisch).
  5. Volle Unterstützung in Undo/Redo sowie in `RecipeRunner` / `csv-editor run`; alle Tests in `tests/test_dates.py` und bestehende Suiten laufen grün.

#### Copy-Paste-Prompt für Phase 15 (Add-on)
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md (Abschnitt 5, Phase 15) sowie `src/csv_editor/engine/types.py`, `src/csv_editor/engine/csv_engine.py`, `src/csv_editor/engine/importer.py`, `src/csv_editor/engine/operations.py`, `src/csv_editor/engine/recipe.py` und `src/csv_editor/ui/dialogs/import_wizard.py`.
WICHTIG: Benenne KEINE bestehenden Felder, Klassen oder Methodensignaturen um und halte dich strikt an die 65.536-Zeilen-Batch-Architektur über `TempStore` (kein `PySide6` unter `engine/`, kein `pyarrow` unter `ui/`).

Aufgabe – Implementiere Phase 15 („Datumsformate umstellen & Spalten-Datumssteuerung wie in LibreOffice Calc“):

1. Erweitere `src/csv_editor/engine/types.py` abwärtskompatibel (nur neue Typen bzw. optionale Felder mit Default am Ende bestehender Dataclasses):
   - `DateOrderMode = Literal["auto_dmy", "dmy", "mdy", "ymd", "excel_serial", "unix_ts", "custom"]`
   - `ImportColumnType = Literal["auto", "text", "date_dmy", "date_mdy", "date_ymd"]`
   - Ergänze auf `CsvImportConfig` optionale Felder mit Default: `column_types: dict[int, ImportColumnType] = field(default_factory=dict)` und `import_date_target_format: str = "YYYY-MM-DD"`.
   - Definiere `DateConversionConfig(col_ids, source_mode="auto_dmy", custom_source_format="", target_format="TT.MM.JJJJ", locale="de", keep_unparsed=True, in_place=True, new_col_name=None)`.

2. Erstelle `src/csv_editor/engine/dates.py` (100 % headless, ohne Qt):
   - Definiere `DATE_FORMAT_PRESETS` im LibreOffice-Calc-Stil (z. B. `TT.MM.JJJJ`, `TT.MM.JJ`, `JJJJ-MM-TT`, `MM/TT/JJJJ`, `TT/MM/JJJJ`, `TT.MM.JJJJ HH:MM`, `TT.MM.JJJJ HH:MM:SS`, `JJJJ-MM-TT HH:MM:SS`, `TT. MMM JJJJ`, `MMMM JJJJ`).
   - Implementiere `translate_calc_date_pattern(pattern: str) -> str`, das deutsche und englische Calc-Platzhalter (`JJJJ`/`YYYY` -> `%Y`, `JJ`/`YY` -> `%y`, `MMMM`, `MMM`, `MM` -> `%m`, `TT`/`DD` -> `%d`, `HH` -> `%H`, `mm`/Minuten nach `HH:` -> `%M`, `SS` -> `%S`, bei bereits vorhandenen `%`-Codes Durchreichung) inkl. deutschen/englischen Monatsnamen zuverlässig umsetzt.
   - Implementiere vektorisiertes Polars-Parsing pro `65_536`-Zeilen-Batch für alle `DateOrderMode`-Varianten (`auto_dmy`, `dmy`, `mdy`, `ymd`, `excel_serial`, `unix_ts`, `custom`). Nutze `pl.coalesce(...)` über gängige Trennzeichen-Varianten (`.`, `/`, `-`, ISO `T`), ohne unparsbare Strings zu verlieren (`keep_unparsed=True` fällt per `pl.coalesce([formatted, original])` auf den Originaltext zurück; leere Zellen bleiben leer).
   - Implementiere `preview_date_conversion(...) -> list[tuple[Any, Any]]` (erste 20 nicht-leere Beispielwerte `Vorher -> Nachher`) und `apply_date_conversion_op(...) -> tuple[TableSnapshot, int]` (schreibt geänderte/neue Spalten in 65.536er Batches über `temp_store.create_writer` als Sidecar-Spalten).

3. Binde die Datumsfunktionen sauber ein:
   - `importer.py` & `sniffer.py`: Wende gesetzte `cfg.column_types` (`text`, `date_dmy`, `date_mdy`, `date_ymd`) sowohl in der 100-Zeilen-Vorschau als auch beim Batch-Import an.
   - `operations.py`: Erweitere den Sortier-Schlüsselaufbau so, dass Textspalten, deren Werte überwiegend einem erkannten Datumsformat (`DD.MM.YYYY...`, `YYYY-MM-DD...`) entsprechen, chronologisch nach Zeitstempel statt alphabetisch sortiert werden!
   - `csv_engine.py` & `recipe.py`: Ergänze `preview_date_conversion` und `convert_date_format` in `CsvEngine`, zeichne den neuen `RecipeStep`-Typ `"convert_date_format"` synchron zum Undo-Stack auf und unterstütze ihn in `RecipeRunner` sowie `format_recipe_as_prompt`.

4. Implementiere die UI-Erweiterungen:
   - `import_wizard.py`: Ermögliche wie in LibreOffice Calc das Setzen des Spaltentyps pro Spalte in der Vorschautabelle (`Standard`, `Text`, `Datum (TMJ)`, `Datum (MTJ / US)`, `Datum (JMT)`) + Auswahl des Ziel-Datumsformats, mit sofortiger Aktualisierung der Vorschau.
   - `src/csv_editor/ui/dialogs/date_format_dialog.py`: Übersichtlich aufgebauter LibreOffice-artiger Dialog („Datumsformat umstellen“, Shortcut `Ctrl+1`, Spalten-Kontextmenü & Menü „Daten“) mit Quellformat-Wahl, Calc-Preset-Liste, Freitext-Formatcode (`TT.MM.JJJJ`), Checkbox „Nicht erkannte Texte unverändert lassen“, Auswahl „Spalte überschreiben / Neue Spalte“ und Live-20-Zeilen-Vorschau (`Original -> Formatiert`).

5. Schreibe umfassende Tests in `tests/test_dates.py`:
   - TMJ vs. MTJ (`"04/05/2026"` -> `"04.05.2026"` vs. `"05.04.2026"`), JMT, Zeitstempel mit Uhrzeit, Excel-Serienzahl, deutsche Monatsnamen, Calc-Formatcode-Translator (`TT.MM.JJJJ HH:MM:SS`).
   - Schutz unparsbarer Werte (`"k.A."` bleibt erhalten), Import-Spaltentyp `date_mdy` / `text`, chronologisches Sortieren auf `TT.MM.JJJJ`-Spalten, Undo/Redo sowie Rezept-Ausführung per `RecipeRunner` / `csv-editor run`.
   - Führe `pytest` und `ruff check` über das gesamte Projekt aus, bis alles grün ist.
```

---

### Phase 16 (Analyse & Schutz-Add-on, ~2,5–3 h): Mehr-Instanzen-Verhalten untersuchen & Dateisperren / Überschreib-Schutz wie in LibreOffice Calc

* **Motivation & Fragestellung:**
  Was passiert, wenn **zwei Instanzen des Programms** (auf demselben PC oder zwei Kollegen auf einem gemeinsamen Netzlaufwerk / AWS WorkSpaces Share) **dieselbe CSV-Datei gleichzeitig öffnen und speichern**?
  * **Aktueller Ist-Zustand der Architektur (Vorab-Befund):**
    1. *Temp-Daten (`TempStore`):* Jede Prozess-Instanz nutzt ein eigenes Verzeichnis `csv_editor_{pid}_{uuid}` -> **keine Kollision** bei Arrow-IPC- oder Undo-Dateien.
    2. *Gefahr 1 – Stiller Datenverlust („Lost Update“):* Da die Quell-CSV nach dem Streaming-Import geschlossen wird, können Instanz A und Instanz B dieselbe Datei gleichzeitig bearbeiten. Speichert A per `Strg+S` und kurz darauf B per `Strg+S`, **überschreibt B stillschweigend alle Änderungen von A**.
    3. *Gefahr 2 – Gleichzeitiges Lesen & Speichern unter Windows (`[WinError 32]`):* Während Linux `os.replace(part, target)` atomar über Inodes löst, wirft Windows `PermissionError: [WinError 32]`, falls Instanz B genau im Moment des Speicherns von Instanz A noch im mehrsekündigen Import-Stream auf derselben Datei liest (oder Excel/ein Virenscanner die Datei offen hält).
    4. *Gefahr 3 – Externe Änderungen ohne Lockfile:* Überschreibt ein externes ERP-Skript oder ein Texteditor die CSV im Hintergrund, merkt eine offene Editor-Instanz das beim nächsten `Strg+S` bisher nicht.
* **Ziel & Lösungsdesign (nach LibreOffice-Calc-Vorbild):**
  1. **Systematische Untersuchung & Mehr-Prozess-Reproduktionstest:**
     * Prüft mit zwei echten `CsvEngine`-Instanzen / Subprozessen alle 4 Überschneidungsfälle: (a) paralleles Öffnen & Lesen, (b) konkurrierendes Speichern (Lost-Update-Erkennung), (c) Speichern während laufendem Lese-Stream / gesperrter Zieldatei unter Windows-Semantik, (d) abgestürzte Instanz (tote PID) mit liegengebliebener Lockdatei.
  2. **Kooperatives Lockfile (`src/csv_editor/engine/file_lock.py`, 100 % Qt-frei):**
     * Legt beim regulären Öffnen atomar (`os.open(..., os.O_CREAT | os.O_EXCL | os.O_WRONLY)`) eine versteckte Nachbardatei `.~csv_editor.<dateiname>.lock#` mit JSON-Metadaten (`user`, `hostname`, `pid`, `opened_at`, `heartbeat_ts`) an (falls der Zielordner schreibgeschützt ist, automatischer Fallback in den Schreibgeschützt-Modus ohne Absturz).
     * **Absturz-Toleranz (kein „ewiges Lock“):** Liegt bereits ein Lockfile vor, prüft die neue Instanz bei identischem `hostname` per `psutil.pid_exists(pid)`, ob der Prozess überhaupt noch lebt. Ist die PID tot (oder auf Netzlaufwerken der Heartbeat abgelaufen), wird das verwaiste Lockfile automatisch übernommen!
     * Beim Schließen der Datei, Dateiwechsel oder Programmende (`closeEvent` / `atexit`) wird das eigene Lockfile zuverlässig entfernt.
  3. **LibreOffice-artiger Dialog beim Öffnen bereits gesperrter Dateien (`main_window.py`):**
     * Zeigt klar an: *„Die Datei ‚<Name>‘ wird bereits von <Benutzer> auf <Rechner> (seit HH:MM) bearbeitet.“*
     * Drei Optionen genau wie in LibreOffice Calc:
       * **„Schreibgeschützt öffnen“** (öffnet die Datei normal zum Ansehen/Filtern/Kopieren; Titel zeigt `[Schreibgeschützt]`, `Strg+S` öffnet automatisch *„Speichern unter…“* statt die gesperrte Datei zu überschreiben),
       * **„Arbeitskopie öffnen“** (lädt alle Daten editierbar ohne Zielpfad-Bindung, erstes `Strg+S` fragt nach neuem Dateinamen),
       * **„Abbrechen“**.
  4. **Fingerprint-Prüfung vor `Strg+S` + Windows-`os.replace`-Härtung (`exporter.py` & `main_window.py`):**
     * Speichert beim Laden/Speichern den Datei-Fingerprint (`st_mtime_ns`, `st_size`). Hat ein externes Programm (ohne Lockfile) die Datei auf Disk zwischenzeitlich verändert, warnt `Strg+S` vor dem Überschreiben (*„Datei wurde extern geändert – Überschreiben / Speichern unter… / Abbrechen“*).
     * In `exporter.py` erhält `os.replace(part_path, cfg.path)` einen kurzen Retry-Backoff (z. B. 5 Versuche über ~250 ms gegen kurzzeitige Windows-Defender-/Indexer-Handles) und räumt bei dauerhafter Dateisperre (z. B. Datei offen in Excel) die `.part`-Datei sauber auf, inklusive verständlicher deutscher Fehlermeldung.
* **Akzeptanzkriterien:**
  1. Keine bestehenden öffentlichen Signaturen in `types.py` oder `csv_engine.py` werden gebrochen.
  2. Öffnet Instanz 2 eine bereits in Instanz 1 geöffnete CSV, erkennt sie den aktiven Lock präzise mit Benutzer/Host/PID und bietet *Schreibgeschützt / Arbeitskopie / Abbrechen* an.
  3. Stammt ein Lockfile von einer nicht mehr existierenden PID auf demselben Rechner, wird es automatisch bereinigt und blockiert das Öffnen **nicht**.
  4. Wird die CSV außerhalb des Editors verändert, verhindert der Fingerprint-Check bei `Strg+S` ein unbeabsichtigtes blindes Überschreiben.
  5. Automatisierte Tests in `tests/test_concurrent_access.py` decken Lock-Erwerb, Konflikterkennung zwischen 2 Instanzen, Stale-PID-Übernahme, Read-Only-/Kopie-Verhalten, externen `mtime`-Konflikt sowie Windows-`PermissionError`-Cleanup bei `os.replace` ab.

#### Copy-Paste-Prompt für Phase 16 (Add-on)
```text
Kontext: Lies AGENTS.md und IMPLEMENTATION_PLAN.md (Abschnitt 5, Phase 16) sowie `src/csv_editor/engine/exporter.py`, `src/csv_editor/engine/temp_store.py`, `src/csv_editor/engine/csv_engine.py` und `src/csv_editor/ui/main_window.py`.
WICHTIG: Benenne KEINE bestehenden öffentlichen Felder, Klassen oder Methodensignaturen in `types.py` oder `csv_engine.py` um und halte `src/csv_editor/engine/` komplett frei von `PySide6`.

Aufgabe – Untersuche das Verhalten bei 2 gleichzeitigen Programm-Instanzen auf derselben CSV-Datei und implementiere den LibreOffice-artigen Lockfile- & Überschreib-Schutz (Phase 16):

1. Prüfe zunächst im bestehenden Code alle Berührungspunkte bei konkurrierendem Zugriff zweier Instanzen (Import-Handles, `TempStore`-Isolation, `exporter.py` `.part`-Dateinamen & `os.replace`, `MainWindow` `Strg+S`-Pfad) und stelle sicher, dass `.part`-Dateien im Exporter pro Prozess eindeutig benannt sind (z. B. `.{filename}.{pid}.{uuid}.part`), damit selbst gleichzeitige Exporte niemals dieselbe `.part`-Datei teilen.

2. Erstelle `src/csv_editor/engine/file_lock.py` (100 % headless, ohne Qt):
   - Dataclasses `FileLockInfo(owner_user, hostname, pid, acquired_at, heartbeat_at, lock_path)` und `FileFingerprint(mtime_ns, size_bytes)`.
   - `DocumentLockManager`:
     - Erzeugt Lockdatei `.~csv_editor.<filename>.lock#` atomar via `os.open(..., os.O_CREAT | os.O_EXCL | os.O_WRONLY)`.
     - Falls bereits vorhanden: liest `FileLockInfo`; prüft bei gleichem Host über `psutil.pid_exists(pid)` (sowie Heartbeat-Alter für Netzlaufwerke), ob der haltende Prozess tot ist -> übernimmt verwaiste Locks automatisch! Ist der Prozess aktiv, gibt `acquire(...)` den Konflikt samt `FileLockInfo` zurück.
     - Falls das Verzeichnis der CSV keine Schreibrechte hat (`PermissionError` / Read-Only-Share), kein Absturz, sondern sauberer Hinweis für Read-Only-Modus.
     - `release()` löscht nur das eigene Lockfile (Prüfung auf eigene `pid`/Token) und wird zusätzlich per `atexit` abgesichert.
   - Hilfsfunktionen `capture_file_fingerprint(path) -> FileFingerprint | None` und `has_external_modification(path, expected_fp) -> bool`.

3. Härte `src/csv_editor/engine/exporter.py`:
   - Eindeutiger `.part`-Dateiname pro Exportvorgang.
   - Kurzer Retry-Backoff um `os.replace(part_path, target_path)` bei transientem `PermissionError` (Windows Virenscanner / kurzer Lese-Handle einer zweiten Instanz); bei endgültigem Fehlschlag zuverlässiges Löschen der `.part`-Datei und klare Fehlermeldung (z. B. falls die Datei in Excel exklusiv gesperrt ist).

4. Integriere den Mehr-Instanzen- & Überschreib-Schutz in `MainWindow` (`src/csv_editor/ui/main_window.py`):
   - Beim Öffnen einer CSV Lock prüfen: Bei aktivem Fremd-Lock LibreOffice-artigen Dialog anzeigen mit **„Schreibgeschützt öffnen“**, **„Arbeitskopie öffnen“** und **„Abbrechen“**.
   - Im Modus „Schreibgeschützt“ (`[Schreibgeschützt]` im Fenstertitel) leitet `Strg+S` sicher auf „Speichern unter…“ um; im Modus „Arbeitskopie“ hat das Dokument keinen gebundenen Zielpfad, sodass `Strg+S` ebenfalls nach einem neuen Dateinamen fragt.
   - Beim regulären Speichern (`Strg+S`) vor dem Export `has_external_modification(...)` prüfen: Wurde die Datei seit dem Öffnen/letzten Speichern extern verändert, Rückfrage-Dialog zeigen („Trotzdem überschreiben“, „Speichern unter…“, „Abbrechen“). Nach erfolgreichem Speichern Fingerprint & Lock-Heartbeat aktualisieren.
   - Beim Öffnen einer anderen Datei oder Schließen des Fensters bestehenden Lock zuverlässig freigeben.

5. Schreibe umfassende Tests in `tests/test_concurrent_access.py`:
   - Zwei parallele Instanzen / Engines öffnen dieselbe CSV: Instanz 1 hält Lock, Instanz 2 erkennt Konflikt mit User/PID; nach Release durch Instanz 1 kann Instanz 2 den Lock erwerben.
   - Verwaistes Lockfile mit nicht existierender PID wird automatisch bereinigt und übernommen.
   - Paralleler Lese-Import in Instanz 2 während Export in Instanz 1 kollidiert weder im `TempStore` noch bei `.part`-Dateien.
   - Externe Dateiänderung zwischen Laden und Speichern wird durch `has_external_modification` erkannt.
   - Simulierter `PermissionError` bei `os.replace` führt zu Retries und hinterlässt bei Fehlschlag keine verwaiste `.part`-Datei, während die Originaldatei intakt bleibt.
   - Führe `pytest` und `ruff check` aus, bis alles grün ist.
```

---

### Phase 17 (Stabilisierung & Datentyp-Ausbau, ~6–8 h): Bugfixes and Numerals (Numerische Spaltentypen vor & nach Import + Audit-Fehlerbehebung)

* **Motivation & Ausgangslage:**
  1. **Numerals (Zahlen als Spaltentyp beim Import, nachträglicher Spaltentyp-Wechsel & numerische Sortierung):**
     * Aktuell bietet der Import-Assistent pro Spalte nur `Standard`, `Text` und `Datum (TMJ/MTJ/JMT)` an — **keinen expliziten Zahlentyp** (`Zahl` / `Ganzzahl` / `Dezimalzahl`). Zudem übersteuert die standardmäßig gesetzte Option *„Alles als Text laden“* (`all_as_text=True`) pauschal alle `Standard`-Spalten zu `pl.String`, und deutsche Komma-Dezimalzahlen (`12,50`, `1.234,56`) werden selbst bei `all_as_text=False` nicht als `Float64` erkannt.
     * Ist eine CSV einmal geladen, existiert bisher **keine Möglichkeit**, den Datentyp einer Spalte nachträglich zwischen `Text` (`pl.String`) und `Zahl` (`pl.Float64` / `pl.Int64`) umzustellen.
     * **Gewünschte Semantik:** Lässt der Nutzer *„Alles als Text laden“* aktiv (oder stellt eine Spalte bewusst auf `Text`), bleibt sie `pl.String` und darf **alphabetisch** sortiert werden. Wählt der Nutzer jedoch **beim Import** oder **nachträglich in der geöffneten Tabelle** für eine Spalte einen Zahlentyp (`Zahl / Dezimal` bzw. `Ganzzahl`), wird sie als echter numerischer Arrow-/Polars-Typ (`Float64` / `Int64`) geführt und **numerisch korrekt** sortiert (`2` vor `10` vor `100`, inkl. negativer Werte und Dezimalstellen) — und lässt sich jederzeit wieder zurück auf `Text` stellen.
  2. **Systematische Behebung aller im Code-Audit gefundenen Bugs:**
     * Beseitigt sämtliche im Projekt-Audit identifizierten Fehler aus den Bereichen Dateisperren/Speicher-Sicherheit, Zeilen-Löschlogik, Sidecar-Typkoerzierung, Calc-Formel-Vektorisierung, Rezept-Aufzeichnung, Gang-1/Gang-2-Importparität und Qt-Tabellenansicht.

* **Lösungsdesign & Teilpakete:**

  1. **Numerals — Spaltentypen beim Import, nachträglicher Typwechsel & numerisches Sortieren (`types.py`, `numbers.py` / `operations.py`, `sniffer.py`, `importer.py`, `import_wizard.py`, `table_view.py`, `main_window.py`, `recipe.py`):**
     * **Vertrags-Erweiterung (`types.py`, 100 % abwärtskompatibel):**
       * Erweitere `ImportColumnType` um `"number"`, `"integer"`, `"float"` (bestehende Literale `"auto"`, `"text"`, `"date_dmy"`, `"date_mdy"`, `"date_ymd"` bleiben unverändert).
       * Definiere `ColumnTargetType = Literal["text", "number", "integer", "float"]`, `DecimalSeparatorMode = Literal["auto", "dot", "comma"]` und `ColumnTypeConversionConfig(col_ids, target_type, decimal_separator="auto", on_unparsable="null", in_place=True, new_col_name=None)`.
     * **Beim CSV-Import (`sniffer.py`, `importer.py`, `import_wizard.py`):**
       * Ergänze `IMPORT_COLUMN_TYPE_OPTIONS` im Import-Assistenten um `Zahl (Auto: Ganz-/Dezimalzahl)`, `Ganzzahl (Int64)` und `Dezimalzahl (Float64)` inkl. Vorschau-Badge (`[Zahl]`, `[Ganzzahl]`, `[Dezimal]`).
       * **Vorrangregel:** Ein explizit gesetzter Spaltentyp in `cfg.column_types[col_idx]` hat immer Vorrang vor dem globalen `cfg.all_as_text`-Häkchen (sodass z. B. PLZ/IDs per *„Alles als Text laden“* geschützt bleiben, während `Umsatz` gezielt als `Zahl` importiert wird — und umgekehrt). Unveränderte `Standard`-Spalten folgen `cfg.all_as_text` (bei `True` -> `pl.String` mit alphabetischer Sortierung; bei `False` -> automatische Typ-Inferenz).
       * Unterstütze beim numerischen Parsen sowohl Punkt-Dezimalzahlen (`1234.56`) als auch deutsche Komma-Dezimalzahlen (`12,50` sowie Tausenderpunkte `1.234,56`), konsistent in Gang 1 und Gang 2 sowie in der 100-Zeilen-Importvorschau.
     * **Nachträglicher Spaltentyp-Wechsel in der geöffneten Tabelle (`CsvEngine.convert_column_type` & `preview_column_type_conversion`):**
       * Streamt eine oder mehrere Spalten in festen `65.536`-Zeilen-Blöcken über `TempStore.create_writer()` in neue Sidecar-Spalten vom Typ `pl.String()` (`"text"`), `pl.Float64()` (`"float"` / `"number"`) oder `pl.Int64()` (`"integer"` — fällt bei `"number"` automatisch auf `Float64` zurück, sobald Nachkommastellen auftreten).
       * Nicht parsbare Textzellen beim Wechsel nach `Zahl` werden in der 20-Zeilen-Live-Vorschau samt Anzahl angezeigt und gemäß `on_unparsable` behandelt (`"null"` -> leere Zelle, mit vollem O(1)-Undo über den unveränderlichen Vorgänger-Snapshot).
       * Erreichbar über das Spaltenkopf-Kontextmenü (*„Spaltentyp ändern (Text / Zahl)…“*), das Menü *Daten* sowie als aufgezeichneter `RecipeStep` (`kind="convert_column_type"`) inkl. `RecipeRunner`-Unterstützung.
     * **Numerische Sortier- & Edit-Konsistenz (`operations.py`, `csv_engine.py`):**
       * Spalten mit `dtype in (pl.Int64, pl.Float64)` sortieren numerisch (`combined.sort(...)`), leere/`null`-Zellen gemäß `nulls_last`. Spalten mit `dtype == pl.String` (z. B. nach *„Alles als Text laden“* oder explizitem Wechsel auf `Text`) sortieren alphabetisch (bzw. chronologisch bei erkannten Datumsspalten).
       * **Schutz gegen Typ-Degradierung durch `EditOverlay`:** Werden in einer `Int64`/`Float64`-Spalte einzelne Zellen im Grid editiert, eingefügt oder geleert (`set_cells`, `fill_selection`, `paste_tsv_block`), werden numerische Eingaben (`"42"`, `"12,5"`, `"" -> None`) passend zum Spaltentyp koerziert; selbst falls ein Nutzer einen Freitext in eine numerische Spalte tippt, sortiert `apply_filters_and_sort_op` numerische Spalten weiterhin über `_numeric_expr(...)` numerisch statt das gesamte Sortier-Schema auf `pl.String` zurückzustufen.
       * Exakter `Int64`-Vergleich in `_build_filter_expr` (`equals` / `not_equals`): Vergleiche ganzzahlige Filterwerte auf `Int64`-Spalten direkt als `Int64` statt über `.cast(pl.Float64)`, um Präzisionsverlust bei großen IDs `> 2^53` zu vermeiden.

  2. **Kritische Datei-, Speicher- & Lockfile-Fixes (`main_window.py`, `file_lock.py`):**
     * **Kein Überschreiben fremder Dateien nach abgebrochenem Import (`load_csv_config`):** Ändere `_current_file`, `_doc_open_mode`, `_file_fingerprint` und `_active_export_template` **erst in `_on_loaded`** nach erfolgreichem Abschluss von `load_csv`. Merke vor dem Öffnen von Import-Assistent / Hintergrund-Import den vorherigen Lock-Zustand (`previous_file`, `previous_mode`) und stelle das Lockfile der weiterhin geöffneten Datei wieder her, falls der Nutzer im `ImportWizardDialog` oder im Import-`ProgressDialog` abbricht bzw. ein Importfehler auftritt.
     * **Lock-Prüfung vor „Speichern unter / Exportieren“ (`export_csv_config`):** Prüfe vor dem Start von `export_csv`, ob `cfg.path` bereits durch eine andere aktive Instanz gesperrt ist (`DocumentLockManager`), und verhindere bzw. warne vor dem Überschreiben gesperrter Zieldateien. Schlägt nach dem Export ein Lock-Erwerb wegen Fremd-Lock fehl, setze `_doc_open_mode = "read_only"` statt `"normal"`.
     * **Sicheres Drag-&-Drop von `.json`-Dateien (`dropEvent`):** Fange Fehler in `Recipe.load(p)` innerhalb des `QTimer.singleShot`-Callbacks sauber mit `try/except` und `QMessageBox.critical` ab.

  3. **Engine-Fixes: Löschlogik, Sidecar-Schema-Widening, Gelöschte-Zeilen-Maskierung & GC-Thread-Sicherheit (`operations.py`, `csv_engine.py`, `formulas.py`, `mojibake.py`, `dates.py`):**
     * **`delete_filtered_rows_op` auf nur sortierten Tabellen (`operations.py`):** Prüfe `if not snapshot.active_filters: return snapshot` statt nur `snapshot.view_row_ids_path is None`, damit *„Gefilterte Zeilen löschen“* auf einer ungefilterten, lediglich sortierten Tabelle niemals alle Zeilen löscht.
     * **Verlustfreies Schema-Widening bei Batch-Typkonflikten (`formulas.py`, `csv_engine.py`):** Ersetze den fehlerhaften `except Exception:`-Block in `apply_expression_column_op`, `_stream_compiled_formula_to_sidecar` und `_fill_right_columns` (der bei `target_arrow_type = pa.int64()` nach String-Umwandlung erneut mit `ValueError` auf `"#FEHLER"` abstürzt bzw. Floats per `int(1.5)` abschneidet). Tritt in einem späteren Batch ein `float` (bei `int64`) oder `str`/`"#FEHLER"` auf, erweitere die bisher geschriebenen Sidecar-Batches analog zu `_widen_existing_ipc_file` über `TempStore` auf `pa.float64()` bzw. `pa.string()`.
     * **`delete_cells_shift` Overlay-Typprüfung (`csv_engine.py`):** Prüfe in `delete_cells_shift` alle Werte in `col_edits.values()` (ohne `[:1024]`-Abschnitt), damit Text-Edits jenseits des 1.024. Overlay-Eintrags keinen `ValueError` beim Schreiben des `int64`/`float64`-Sidecars werfen.
     * **Ausschluss gelöschter physischer Zeilen bei Trefferzählung (`operations.py`, `mojibake.py`, `dates.py`):** Maskiere in `replace_all_op`, `repair_column_mojibake_op`, `apply_date_conversion_op` und `collect_non_ascii_sample_from_snapshot` gegen aktive `base_row_ids`, sodass Treffer in bereits gelöschten Zeilen weder gezählt noch als leere Undo-Schritte angelegt werden.
     * **Ref-Pinning für nebenläufige Hintergrund-Reader (`csv_engine.py`):** Schütze Snapshots, auf denen nicht-modale Worker (`compute_selection_stats`, `find_next`, `distinct_column_sample`, `export_csv`) außerhalb von `self._lock` lesen, über ein aktives Snapshot-Pin-Set in `_collect_referenced_paths()`, damit `_gc_temp_store()` deren `.arrow`-Dateien niemals während eines laufenden Lesevorgangs schließt oder löscht.

  4. **Formel-Engine, `FormulaCompiler`, Stale-Formulas & `apply_expression_column` (`formulas.py`, `csv_engine.py`):**
     * **`FormulaCompiler` Parität zu `evaluate_calc_formula` (`formulas.py`):** Nutze in `_num_expr` deutsche Komma-Dezimal-Erkennung (analog `_numeric_expr`) sowie `.fill_null(0.0)` für leere Zellen in arithmetischen Operationen (`+`, `-`, `*`, `/`, `**`). Konvertiere in `preprocess_calc_formula` deutsche Dezimalkommas (`1,19` -> `1.19`) außerhalb von Funktionsklammern auch dann, wenn kein `;` in der Formel vorkommt (`=A1*1,19`).
     * **Relative Bereichsreferenzen (`A1:B1`) beim Auto-Fill (`formulas.py`):** Übergebe in `_repl_range` die `$`-Absolutheitsflags für Start-/Endzeile und Start-/Endspalte an `__RANGE__` und wende `row_shift` (und `col_shift`) in `evaluate_calc_formula` auf relative Bereichsgrenzen an.
     * **`apply_expression_column_op` auf gefilterten/sortierten Sichten & eingefügten Zeilen (`formulas.py`):** Korrigiere den nicht-vektorisierten Calc-Fallback so, dass für jede Zeile über die korrekte Zuordnung `visual_row <-> physical_row_id` gerechnet wird (statt `physical_row_id` als `visual_row` zu übergeben), und berechne auch manuell eingefügte Zeilen (`pid >= INSERTED_ROW_BIT`) im `EditOverlay` für alle Modi (`polars`, `calc`, `python`) unter Beachtung von `only_visible`.
     * **Bereinigung veralteter Formeln & Formel-Support in `fill_selection` (`csv_engine.py`):** Entferne überschriebene `(col_id, pid)`-Einträge zuverlässig aus `self._formulas` bei `fill_selection` (inkl. `Delete`/`Backspace`), `paste_tsv_block`, `delete_cells_shift`, nicht-formelbasiertem `auto_fill` sowie allen spaltenweiten Transformationen (`replace_all`, `transform_text`, `apply_expression_column`, `apply_mojibake_repair`, `convert_date_format`, `convert_column_type`). Werte in `fill_selection` Ausdrücke beginnend mit `=` analog zu `auto_fill` / `set_cells` als echte Calc-Formeln aus.

  5. **Importer-Parität, Rezept-Recorder, Mojibake, Datum & Tabellen-UI (`importer.py`, `recipe.py`, `mojibake.py`, `mojibake_repair.py`, `dates.py`, `autofilter.py`, `table_view.py`):**
     * **Gang-1 vs. Gang-2 Parität (`importer.py`):** Nutze Gang 1 nur bei `cfg.line_terminator == "auto"`, damit explizit gewähltes `\r\n` oder `\n` eingebettete fremde Zeilenumbrüche exakt wie Gang 2 erhält; lese die rohen Header-Namen bei `has_header=True` direkt über `csv.reader` aus der ersten Kopfzeile statt aus `pl_schema`, damit leere und doppelte Spaltenköpfe identisch zu Gang 2 (`Spalte_k` bzw. Originalname statt `_duplicated_0`) benannt werden.
     * **Vollständige Rezept-Aufzeichnung (`csv_engine.py`, `recipe.py`):** Zeichne `insert_column` und `convert_column_type` (sowie reproduzierbares `auto_fill`) als `RecipeStep`s auf und unterstütze sie in `RecipeRunner._apply_step` sowie `format_recipe_as_prompt`.
     * **Mojibake-Fixes (`mojibake.py`, `mojibake_repair.py`):** Gib in `repair_value` bei `only_suspicious=False` und `passes > 1` nach erfolgreichem erstem Durchgang `best` statt des unreparierten Ausgangswerts zurück, falls ein weiterer Durchgang `UnicodeError` wirft. Werte in `MojibakeRepairDialog` `initial_col_idx` beim Öffnen über ein Spalten-Kontextmenü aus (nur diese Spalte vorauswählen bzw. fokussieren) und gib in `selected_col_ids()` niemals den Sentinel `"__all__"` zurück (Button *Reparieren* deaktivieren, wenn keine Spalte angehakt ist).
     * **Datums-Kleinigkeiten (`dates.py`):** Entferne bzw. verarbeite numerische ISO-8601-Zeitzonen-Offsets (`+01:00`, `-05:00`, `+0200`) in `_clean_date_string_expr` und instanziiere `ColumnRef.dtype = pl.String()` konsistent als Instanz.
     * **`AutoFilterDialog` (`autofilter.py`):** Verhindere bei `has_more=True` (> 1.000 eindeutige Werte), dass das Abwählen einzelner Werte über ein verkürztes `in_set` alle nicht geladenen Werte `> 1.000` verschluckt (nutze eine Ausschluss-Bedingung für abgewählte Einträge, solange keine Teilmenge explizit gefiltert wurde); validiere unvollständige `between`-Eingaben statt den Filter stillschweigend zu löschen.
     * **`SpreadsheetTableView` (`table_view.py`):** Speichere ausgeblendete Spalten über stabile `col_id`s (`set[str]`) statt über Positionsindizes, damit Einfügen/Löschen/Verschieben/Duplizieren von Spalten die richtige Spalte ausgeblendet lässt; korrigiere `scrollTo()` bei aktiven fixierten Spalten durch Wahl der ersten sichtbaren nicht-fixierten Spalte bzw. direktes vertikales Scrollen, wenn alle sichtbaren Spalten fixiert sind; zeichne und bediene das 6×6-Auto-Fill-Quadrat sowie den Zeilen-Vorschub nach `Enter` auch innerhalb von `_FrozenOverlayTableView`.

* **Akzeptanzkriterien:**
  1. Keine bestehenden öffentlichen Klassen-, Feld- oder Methodensignaturen in `types.py` und `csv_engine.py` werden umbenannt oder gebrochen; `engine/` bleibt komplett Qt-frei, `ui/` komplett `pyarrow`-frei, alle großen Operationen laufen in `65.536`-Zeilen-Batches über `TempStore`.
  2. Beim Import lässt sich pro Spalte `Zahl` (`number` / `integer` / `float`) wählen (auch bei aktivem *„Alles als Text laden“* für die übrigen Spalten); in der geöffneten Tabelle lässt sich jede Spalte nachträglich mit Undo- und Rezept-Unterstützung zwischen `Text` und `Zahl` (`Ganzzahl` / `Dezimalzahl`, inkl. Komma-Dezimalzahlen) umstellen.
  3. Als `Zahl` typisierte Spalten sortieren numerisch korrekt (`-5`, `2`, `10`, `100.5`), auch nach nachträglichen Zell-Edits; als `Text` belassene/umgestellte Spalten sortieren alphabetisch.
  4. Abgebrochene Importe überschreiben niemals fremde Dateien bei `Strg+S` und verlieren kein bestehendes Lockfile; Export auf fremd-gesperrte Dateien warnt zuverlässig.
  5. Alle im Audit dokumentierten Fehler sind durch gezielte Regressionstests (`tests/test_numerals_and_audit_fixes.py`) abgedeckt; die gesamte Test-Suite (`pytest`) sowie `ruff check` laufen grün, und das `< 750 MB` RSS-Limit im `"eco"`-Profil bleibt gewahrt.

#### Copy-Paste-Prompt für Phase 17 (Bugfixes and Numerals)
```text
Kontext: Lies zuerst `AGENTS.md` und `IMPLEMENTATION_PLAN.md` (Abschnitt 5, Phase 17: „Bugfixes and Numerals“) sowie `src/csv_editor/engine/types.py` und `src/csv_editor/engine/csv_engine.py`.
WICHTIG: Benenne KEINE bestehenden öffentlichen Klassen, Felder oder Methodensignaturen in `types.py` oder `csv_engine.py` um! Halte `src/csv_editor/engine/` komplett frei von `PySide6`, `src/csv_editor/ui/` komplett frei von `pyarrow`, und nutze für alle Datenströme konsequent `65.536`-Zeilen-Batches über `TempStore` (kein `pa.OSFile` außerhalb von `temp_store.py`).

Aufgabe – Implementiere Phase 17 („Bugfixes and Numerals“):

1. Numerals (Spaltentypen beim Import & nachträglich + numerisches Sortieren):
   - Erweitere `ImportColumnType` in `types.py` abwärtskompatibel um `"number"`, `"integer"`, `"float"` und ergänze `ColumnTargetType`, `DecimalSeparatorMode` sowie `ColumnTypeConversionConfig`.
   - Unterstütze die neuen Zahlentypen in `sniffer.py`, `importer.py` (Gang 1 & Gang 2, inkl. Punkt- und deutschen Komma-Dezimalzahlen wie `12,50` / `1.234,56`; explizite Einträge in `cfg.column_types` haben Vorrang vor `cfg.all_as_text`!) und `import_wizard.py`.
   - Implementiere `preview_column_type_conversion` und `convert_column_type` in `CsvEngine` (streamt 65k-Batches über `TempStore` nach `pl.String()`, `pl.Float64()` oder `pl.Int64()`, inkl. O(1)-Undo und `RecipeStep` `"convert_column_type"` + `RecipeRunner`-Support) sowie einen kompakten Dialog / Kontextmenü-Eintrag „Spaltentyp ändern (Text / Zahl)…“ in der UI.
   - Stelle sicher, dass `Int64`/`Float64`-Spalten in `operations.py` auch nach Zell-Edits im `EditOverlay` numerisch sortieren (während `Text`-Spalten alphabetisch sortieren) und `Int64` bei `equals`/`not_equals` ohne `Float64`-Präzisionsverlust verglichen wird.

2. Datei-, Speicher- & Lockfile-Fixes (`main_window.py`):
   - Aktualisiere `_current_file`, `_doc_open_mode`, `_file_fingerprint` und `_active_export_template` in `load_csv_config` erst nach erfolgreichem Import (`_on_loaded`); stelle bei Abbruch im Wizard oder ProgressDialog das Lockfile der zuvor geöffneten Datei wieder her.
   - Prüfe vor `export_csv_config` aktive Fremd-Locks auf der Zieldatei und schütze `dropEvent` (`Recipe.load`) mit `try/except`.

3. Engine-, Formel- & UI-Audit-Bugfixes:
   - `operations.py`: Prüfe in `delete_filtered_rows_op` auf `if not snapshot.active_filters:`; maskiere gelöschte Zeilen (`base_row_ids`) bei der Trefferzählung in `replace_all_op`, `mojibake.py` und `dates.py`.
   - `formulas.py` & `csv_engine.py`: Ersetze den fehlerhaften `except`-Block bei Batch-Typkonflikten durch echtes Sidecar-Schema-Widening über `TempStore`; unterstütze in `FormulaCompiler` deutsche Komma-Dezimalzahlen, leere Zellen (`0.0`) und `=A1*1,19` ohne Semikolon; wende `row_shift` auf relative Bereichsreferenzen (`A1:B1`) an; korrigiere `apply_expression_column_op` für gefilterte/sortierte Sichten und eingefügte Zeilen; bereinige veraltete Einträge in `self._formulas` bei allen Überschreib-/Lösch-Operationen und werte `=...`-Formeln in `fill_selection` aus; entferne den `[:1024]`-Slice in `delete_cells_shift`; pinne aktive Snapshots während nebenläufiger Lese-Operationen gegen `_gc_temp_store()`.
   - `importer.py`, `recipe.py`, `mojibake.py`, `dates.py` & UI: Erzwinge Gang 2 bei `line_terminator != "auto"` und übernimm rohe Header ohne `_duplicated_0` in Gang 1; zeichne `insert_column` im Rezept auf; fixe `repair_value` (`passes > 1, only_suspicious=False`) und `MojibakeRepairDialog` (`initial_col_idx`, kein `"__all__"`-Fallback); unterstütze ISO-Zeitzonen-Offsets in `dates.py` und `pl.String()`-Instanzen; schütze `AutoFilterDialog` bei `has_more=True` und `between`; stelle in `SpreadsheetTableView` `_hidden_columns` auf `col_id` um und repariere `scrollTo()` sowie das Auto-Fill-Handle auf fixierten Spalten.

4. Schreibe umfassende Tests in `tests/test_numerals_and_audit_fixes.py` für den Spaltentyp-Wechsel (Import + nachträglich + Sortierung + Undo + Rezept) sowie für alle behobenen Audit-Bugs. Führe `pytest` und `ruff check` aus, bis alles grün ist.
```
