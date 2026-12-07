#!/usr/bin/env python3
"""Schneller Generator für synthetische Torture-CSVs (1M–10M+ Zeilen, < 30 MB RAM).

Erzeugt gezielt realistische Praxis-Defekte:
- Kaputte UTF-8-Bytes (0xFF, 0xFE) & CP1252-Sonderzeichen (0x80 Euro, Umlaute)
- Gemischte Zeilenenden (\r\n, \n, \r) innerhalb derselben Datei
- Unescaped Quotes mitten im Text ('24" Zoll Monitor')
- Mehrzeilige gequotete Zellen inkl. eingebettetem Trennzeichen
- Führende Nullen ('00001234') zum Testen von 'Alles als Text laden'
- Jagged Rows (zu wenige und zu viele Spalten in einzelnen Zeilen)
- Ungetrimmte Leerzeichen & leere Zellen
"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path


def generate_torture_csv(
    out_path: Path,
    rows: int = 5_000_000,
    delimiter: bytes = b";",
    inject_chaos: bool = True,
) -> None:
    """Stream-write a large synthetic CSV file using a fixed 4 MB bytearray buffer."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    header = (
        delimiter.join(
            [
                b"id",
                b"artikel_nr",
                b"kunde",
                b"land",
                b"netto_preis",
                b"menge",
                b"status",
                b"kommentar",
            ]
        )
        + b"\r\n"
    )

    countries = [b"DE", b"AT", b"CH", b"NL", b"FR", b""]
    statuses = [b"OK", b"OK", b"OK", b"FEHLER", b"STORNO", b"   ungetrimmt   "]

    with open(out_path, "wb", buffering=8 * 1024 * 1024) as f:
        f.write(header)
        buf = bytearray()

        for i in range(1, rows + 1):
            id_b = str(i).encode("ascii")
            art_b = f"{i % 99999:08d}".encode("ascii")
            country = countries[i % len(countries)]
            price_b = f"{(i % 50000) * 0.37:.2f}".encode("ascii")
            qty_b = str((i % 25) + 1).encode("ascii")
            status = statuses[i % len(statuses)]

            if inject_chaos:
                eol = b"\r\n" if (i & 3) == 0 else (b"\n" if (i & 3) != 1 else b"\r")
            else:
                eol = b"\r\n"

            if inject_chaos and i % 97 == 0:
                # Fall A: Ungültiges UTF-8 Byte (0xFF) + CP1252 Euro-Byte (0x80) & Ö (0xF6)
                kunde = b"M\xffller & S\xf6hne \x80 GmbH"
                note = b"Defektes Encoding muss als Platzhalter erscheinen"
                cols = [id_b, art_b, kunde, country, price_b, qty_b, status, note]
            elif inject_chaos and i % 131 == 0:
                # Fall B: Unescaped Quote mitten im Feld
                kunde = b"TechCorp"
                note = b'24" Zoll Monitor ohne Escaping mitten im Satz'
                cols = [id_b, art_b, kunde, country, price_b, qty_b, status, note]
            elif inject_chaos and i % 257 == 0:
                # Fall C: Mehrzeilige gequotete Zelle inkl. Trennzeichen
                kunde = b'"Schmidt; Dr. Anna"'
                note = b'"Zeile 1 in Zelle\nZeile 2 mit ; Semikolon\r\nZeile 3"'
                cols = [id_b, art_b, kunde, country, price_b, qty_b, status, note]
            elif inject_chaos and i % 509 == 0:
                # Fall D: Jagged Row (zu wenige Spalten)
                cols = [id_b, art_b, b"KurzZeile"]
            elif inject_chaos and i % 997 == 0:
                # Fall E: Jagged Row (zu viele Spalten)
                cols = [
                    id_b,
                    art_b,
                    b"LangZeile",
                    country,
                    price_b,
                    qty_b,
                    status,
                    b"ok",
                    b"EXTRA_1",
                    b"EXTRA_2",
                ]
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
    print(f"Fertig: {rows:,} Zeilen ({size_mb:,.2f} MB) in {dt:.2f}s -> {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Erzeugt synthetische Groß-CSVs mit Edge-Cases.")
    parser.add_argument("--out", type=Path, default=Path("torture_5m.csv"))
    parser.add_argument("--rows", type=int, default=5_000_000)
    parser.add_argument(
        "--delimiter",
        type=str,
        default=";",
        help="Spaltentrennzeichen (z. B. ';', ',', '\\t')",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Deaktiviert defekte Bytes, unescaped Quotes, gemischte EOLs und Jagged Rows",
    )
    args = parser.parse_args()
    delim = "\t" if args.delimiter == r"\t" else args.delimiter
    generate_torture_csv(
        args.out,
        rows=args.rows,
        delimiter=delim.encode("utf-8"),
        inject_chaos=not args.clean,
    )


if __name__ == "__main__":
    main()
