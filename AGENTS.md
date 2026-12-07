# Projekt-Regeln: High-Performance CSV-Editor (Python + PySide6 + Polars + PyArrow)

Du implementierst Komponenten eines Desktop-CSV-Editors für **1M–10M+ Zeilen (bis 5 GB Dateigröße)** unter **Windows und Linux** mit einer hybriden **Dual-Target-Architektur**:
- **8-GB-System-RAM (`"eco"`-Profil):** Ziel `< 400 MB` RSS, hartes Limit `< 750 MB` RSS durch enges Block-Budget (`128 MB`) und sofortiges Disk-Spilling.
- **16–32-GB-Workstations & Amazon WorkSpaces mit langsamer Disk (`"auto"` / `"turbo"`-Profil):** **RAM-First (Write-Back)** – innerhalb des konfigurierten RAM-Budgets entstehen **0 Bytes Temp-Disk-Writes**; erst bei Budget-Überlauf lagert `TempStore` die ältesten Datenblöcke automatisch LZ4-komprimiert auf Disk aus (**Spill-to-Disk**).

Lies vor jeder Änderung die passende Phase in `IMPLEMENTATION_PLAN.md` sowie die bestehenden Typ- und Schnittstellen-Verträge in `src/csv_editor/engine/types.py` und `src/csv_editor/engine/csv_engine.py`.

---

## 1. Verbindliche Schnittstellen-Disziplin (Contract-First!)

- Die Dataclasses in `src/csv_editor/engine/types.py` und die öffentlichen Methodensignaturen von `CsvEngine` in `src/csv_editor/engine/csv_engine.py` sind der **stabile Vertrag** zwischen allen Entwicklungsphasen.
- **Benenne KEINE bestehenden Felder, Klassen oder Methodensignaturen um** und verschiebe keine Paketpfade unter `src/csv_editor/`. Du darfst private Hilfsmethoden (`_...`) und optionale Parameter mit Default-Werten ergänzen.

## 2. Nicht verhandelbare Architektur-Gesetze (NIEMALS brechen!)

1. **KEIN monolithisches Voll-Laden – strikte `65.536`-Zeilen-Block-Architektur:**
   - Nutze **NIEMALS** `pl.read_csv()`, `pl.read_ipc()`, `df.to_pandas()`, `Path.read_text()`, `Path.read_bytes()` oder unchunktes `.collect()` über alle Spalten der Gesamttabelle im Arbeitsspeicher (auch nicht im Turbo-Modus!).
   - Alle Basis-, Sidecar- und RowIndex-Daten werden als unveränderliche Sequenzen fester `RecordBatch`-Blöcke (`BATCH_SIZE = 65_536` Zeilen) über den **Spillable `TempStore`** geschrieben und gelesen (RAM-First bis zum Byte-Budget; Überlauf als LZ4-komprimierte Arrow-IPC-Datei im Session-Temp-Ordner).
   - Polars-Operationen über Millionen Zeilen laufen Batch-für-Batch (je `65_536` Zeilen; beim schnellen Gang-1-Import via `pl.scan_csv(...).collect_batches(chunk_size=65_536, lazy=True)`) mit striktem **Projektions-Pushdown** (immer nur die benötigten Spalten lesen!).

2. **Moderne Polars >= 1.20 / 2.x Syntax:**
   - Nutze `pl.String` (NICHT veraltetes `pl.Utf8`), `Series.map_elements` (NICHT `.apply`), `collect_batches(..., lazy=True)` bzw. `collect(engine="streaming")` statt veralteter Flags.

3. **Strikte Trennung GUI vs. Engine & Thread-Sicherheit:**
   - Unter `src/csv_editor/engine/` darf **KEIN `PySide6`** importiert werden (100 % headless per `pytest` und `csv-editor run` nutzbar!).
   - Unter `src/csv_editor/ui/` darf **KEIN `pyarrow`** direkt importiert und **KEIN Voll-Scan auf dem Main-Thread** ausgeführt werden.
   - `VirtualCsvTableModel.data()` darf **NIEMALS** pro Einzelzelle Disk-I/O oder Rust-FFI ausführen, sondern liest ausschließlich aus dem reinen Python-`PageCache` (`dict[col_id, list[Any]]`, Seitengröße `PAGE_SIZE = 1_024` Zeilen). Ziel bei Cache-Hit: `< 1 µs`.
   - Alle Operationen > 20 ms laufen asynchron im `QThreadPool` mit `CancelToken` (`threading.Event`) und echtem Fortschritts-Callback (`0..100 %` pro 65k-Batch).

4. **TempStore-Kapselung, LZ4, Atomarer Export & Windows-Kompatibilität:**
   - **Kein Modul außerhalb von `temp_store.py`** darf direkt `pa.OSFile`, `pa.ipc.new_file` oder `pa.ipc.open_file` aufrufen, da logische `.arrow`-Pfade im RAM-First-Modus rein im Arbeitsspeicher existieren können.
   - Überschreibe **NIEMALS** eine existierende `.arrow`-Kennung in-place (immer neue Pfade über `TempStore.next_path()`). Physisch gespillte `.arrow`-Dateien nutzen `pa.ipc.IpcWriteOptions(compression="lz4")` (erhält O(1)-Batch-Seeking und spart ~60–80 % Disk-I/O) sowie verwaltete `pa.OSFile`-Handles (kein `mmap`), die vor jedem `unlink()` deterministisch geschlossen werden. Gebe niemals lebende PyArrow-Buffer bis in die UI-Schicht weiter.
   - CSV-Exporte schreiben **immer atomar** in eine temporäre `.part`-Datei im Zielordner mit anschließendem `os.replace()`, niemals direkt trunkierend auf die Zieldatei.
   - Setze `csv.field_size_limit(min(sys.maxsize, 2_147_483_647))` – `sys.maxsize` allein wirft auf 64-Bit-Windows einen `OverflowError`!

5. **Fehlertoleranz beim CSV-Lesen (LibreOffice-Prinzip):**
   - Ein CSV-Import darf **NIEMALS** wegen ungültiger Byte-Sequenzen abbrechen: nutze `errors="replace"` (erzeugt `\ufffd` / `U+FFFD` Platzhalterzeichen wie LibreOffice).
   - Unterstütze `\r\n`, `\n`, `\r` sowie gemischte Zeilenenden in derselben Datei, mehrzeilige gequotete Zellen, unescaped Quotes mitten im Text (`24" Monitor`), NUL-Bytes (`\x00`) und unterschiedlich lange Zeilen (Jagged Rows).
   - Bei `all_as_text=True` bleiben führende Nullen (`"000123"`) in allen Phasen strikt als `pl.String` erhalten.

6. **Qt-Performance & Calc-Kompatibilität bei 10M Zeilen:**
   - `QTableView` MUSS `verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)` und eine feste Zeilenhöhe (`22` px) sowie feste Start-Spaltenbreiten setzen. **NIEMALS** automatisches `ResizeToContents` auf Zeilen oder Spalten über Millionen Zellen aufrufen!
   - Zwischenablage (`Ctrl+C` / `Ctrl+V`) nutzt immer RFC-4180 TSV (`csv.reader` / `csv.writer` mit `delimiter="\t"`), niemals naives `.split("\n")`, damit mehrzeilige Zellen aus LibreOffice Calc & Excel sauber übernommen werden.
