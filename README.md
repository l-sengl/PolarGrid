# High-Performance CSV Editor (1M–10M+ Zeilen)

Ein schneller Desktop-CSV-Editor (Python + PySide6 + Polars + PyArrow) nach dem Vorbild von LibreOffice Calc — entwickelt für sehr große CSV-Dateien (**1M bis 10M+ Zeilen, bis 5 GB**) auf Arbeitsplatzrechnern mit **8 GB RAM** unter **Windows und Linux**.

## Kernfunktionen

- **Hybride Dual-Target-Engine (8-GB-Laptop & Amazon WorkSpaces):**
  - **Eco-Modus (`< 750 MB` RSS):** Streamt bis zu 5 GB große CSV-Dateien in `65.536`-Zeilen-Blöcken mit schneller LZ4-Kompression auf Disk (O(1)-Scrollen bis Zeile 10.000.000 mit 60 FPS).
  - **Auto- & Turbo-Modus (Workstations / VDI / Amazon WorkSpaces):** **RAM-First (Write-Back)** – hält alle Datenblöcke, Zeilenindizes und berechneten Spalten innerhalb des freien RAM-Budgets komplett im Arbeitsspeicher (**0 Bytes Temp-Disk-Write** auf langsamen EBS-/Netzwerklaufwerken) und lagert nur bei Überlauf automatisch LZ4-komprimiert auf Disk aus (**Spill-to-Disk**).
- **Fehlertoleranter Import-Assistent & Anti-Mojibaker:** Automatische Erkennung & Übersteuerung von Encoding (`UTF-8`, `UTF-8-SIG`, `CP1252`, `UTF-16`, `errors="replace"` → `\ufffd`), Trennzeichen, Quote-Char, gemischten Zeilenenden (`\r\n`, `\n`, `\r`), Jagged Rows, **„Alles als Text laden“** (erhält führende Nullen) sowie nachträgliche Mojibake-Reparatur inkl. Doppel-Mojibake und kaputter BOM-Header.
- **Sicheres Speichern & Calc/Excel-Zwischenablage:** Atomares Speichern (`Ctrl+S` im gemerkten Original-Dialekt, `Ctrl+Shift+S` Export-Dialog) mit Schutz vor ungespeichertem Datenverlust beim Schließen, RFC-4180-TSV Copy/Paste inkl. mehrzeiliger Zellen, Mehrfach-Löschen (`Entf`), Multi-Fill (`Ctrl+Enter`), Spalten fixieren (Frozen Columns), Zeilen/Spalten einfügen & löschen, O(1)-Undo/Redo.
- **Autofilter, Multi-Sortierung & Suchen/Ersetzen:** Kaskadierendes Spalten-Autofilter-Popup (Werteliste + Bedingungsfilter/Regex), mehrstufiges Sortieren über Projektions-Pushdown, `Ctrl+F`/`Ctrl+H` inkl. vektorisiertem „Alle ersetzen“, Live-Auswahlstatistik in der Statusleiste.
- **Massen-Operationen & Headless-Automatisierung:** Gefilterte Zeilen löschen / nur gefilterte behalten (reine `UInt32`-RowIndex-Operation in < 1 s), jede n-te Zeile löschen, Duplikate entfernen, Text-Bereinigung (Trim/GROSS/klein/Titel), Text in Spalten sowie automatischer Rezept-Recorder (`.csvrecipe.json` + Headless-CLI `csv-editor run`).
- **Duale Formel- & Python-/Polars-Engine:** Calc-Formelleiste (`=WENN(B1>100; RUNDEN(B1*1.19; 2); 0)`, `=SUMME(B1:B1000)`), Calc-Ausfüllkästchen (Ziehen & Doppelklick, vektorisiert in Polars) sowie `Ctrl+E` für Polars- und Python-Spaltenberechnungen mit 20-Zeilen-Live-Vorschau.

## Installation & Start

```bash
# Mit uv (empfohlen)
uv sync --extra dev
uv run csv-editor

# Optional direkt mit Datei starten (oder CSV per Drag & Drop ins Fenster ziehen)
uv run csv-editor pfad/zur/datei.csv
```

Alternativ mit klassischem `pip`:

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
csv-editor
```

## Wichtige Tastaturkürzel

| Kürzel | Aktion |
| :--- | :--- |
| `Ctrl+O` | CSV öffnen (Import-Assistent) |
| `Ctrl+S` / `Ctrl+Shift+S` | Direkt speichern (im Original-Dialekt) / Exportieren & Speichern unter… |
| `Ctrl+Z` / `Ctrl+Y` | Rückgängig / Wiederholen |
| `Ctrl+C` / `Ctrl+X` / `Ctrl+V` | RFC-4180 TSV Kopieren / Ausschneiden / Einfügen |
| `F2` / Doppelklick / Tippen | Zelle bearbeiten |
| `Ctrl+Enter` (im Editor) | Wert in alle selektierten Zellen schreiben |
| `Alt+Enter` (im Editor) | Zeilenumbruch innerhalb einer Zelle einfügen |
| `Entf` / `Backspace` | Gesamte Selektion leeren |
| `Ctrl+-` / `Ctrl++` | Ausgewählte Zeilen löschen / Zeile(n) oberhalb einfügen |
| `Ctrl+D` / `Ctrl+R` | Nach unten / Nach rechts ausfüllen (Fill Down / Fill Right) |
| `Alt+Pfeil runter` | AutoFilter-Dialog für die aktuelle Spalte öffnen |
| `Ctrl+G` | Gehe zu Zeile / Zelle… (z. B. `500000` oder `C500`) |
| `Ctrl+F` / `Ctrl+H` | Suchen / Ersetzen (nicht-modal) |
| `Ctrl+E` | Berechnete Spalte & Python-/Polars-Transformation |
| `Ctrl+A` / `Ctrl+Shift+Space` | Gesamte Tabelle markieren |
| `Ctrl+Space` / `Shift+Space` | Ganze Spalte / Ganze Zeile markieren |
| `Ctrl+Pfeiltasten` | Wie in LibreOffice Calc zum Blockende / nächsten befüllten Wert springen |
| `Ctrl+Shift+Pfeiltasten` | Wie in LibreOffice Calc bis zum Blockende / nächsten befüllten Wert markieren |
| `Home` / `End` / `Ctrl+Home` / `Ctrl+End` | Zeilenanfang / Zeilenende / Tabellenanfang / Tabellenende (mit `Shift` zum Markieren) |

## Tests & 5M-Zeilen-Härtetest

```bash
# Vollständige Test-Suite (inkl. 1M-Zeilen-RAM-Check < 750 MB)
uv run pytest

# 5M-Zeilen-Stresstest (~1,5–2 GB Torture-CSV)
TORTURE_ROWS=5000000 uv run pytest tests/test_memory_and_scale.py -v

# Linting
uv run ruff check src tests
```

## Standalone-Build mit PyInstaller

**Windows (`.exe`):**

```powershell
uv run pyinstaller --noconfirm --windowed --name csv-editor --collect-all polars --collect-all pyarrow src/csv_editor/main.py
```

**Linux:**

```bash
uv run pyinstaller --noconfirm --windowed --name csv-editor --collect-all polars --collect-all pyarrow src/csv_editor/main.py
```
