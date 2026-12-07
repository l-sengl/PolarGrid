"""Application entrypoint for the High-Performance CSV Editor (GUI & Headless CLI).

IMPORTANT:
Do NOT import `PySide6` or `csv_editor.ui` at module top-level so that
`csv-editor run <recipe.csvrecipe.json> --input in.csv [--output out.csv]`
runs cleanly on headless Linux servers / AWS instances without a display.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _run_headless_cli(cli_args: list[str]) -> int:
    """Execute a saved `.csvrecipe.json` template headless without importing Qt."""
    parser = argparse.ArgumentParser(
        prog="csv-editor run",
        description="Führt eine gespeicherte .csvrecipe.json-Vorlage headless auf einer CSV aus.",
    )
    parser.add_argument(
        "recipe_path",
        type=Path,
        help="Pfad zur Rezept-Vorlage (.csvrecipe.json)",
    )
    parser.add_argument(
        "--input",
        "-i",
        dest="input_path",
        type=Path,
        required=True,
        help="Pfad zur Eingabe-CSV",
    )
    parser.add_argument(
        "--output",
        "-o",
        dest="output_path",
        type=Path,
        default=None,
        help="Pfad zur Ausgabe-CSV (Standard: <input_stem>_processed.csv)",
    )

    try:
        parsed = parser.parse_args(cli_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    recipe_path: Path = parsed.recipe_path
    input_path: Path = parsed.input_path
    output_path: Path = (
        parsed.output_path
        if parsed.output_path is not None
        else input_path.with_name(f"{input_path.stem}_processed.csv")
    )

    if not recipe_path.is_file():
        print(f"Fehler: Rezept-Datei nicht gefunden: {recipe_path}", file=sys.stderr)
        return 1
    if not input_path.is_file():
        print(f"Fehler: Eingabe-CSV nicht gefunden: {input_path}", file=sys.stderr)
        return 1

    from csv_editor.engine.recipe import Recipe, RecipeRunner

    last_pct = [-1]

    def _on_progress(pct: int, msg: str) -> None:
        if pct != last_pct[0]:
            last_pct[0] = pct
            print(f"[{pct:3d}%] {msg}", file=sys.stderr, flush=True)

    try:
        recipe = Recipe.load(recipe_path)
        result_path = RecipeRunner.run(
            recipe=recipe,
            input_path=input_path,
            output_path=output_path,
            progress_cb=_on_progress,
        )
        print(f"Fertig: {result_path}")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Fehler bei Ausführung der Vorlage: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    """Start headless CLI (`csv-editor run ...`) or the PySide6 desktop GUI."""
    args = sys.argv[1:] if argv is None else list(argv)

    if args and args[0] == "run":
        return _run_headless_cli(args[1:])

    # Lazy-import Qt UI only in GUI mode
    from csv_editor.ui.main_window import run_app

    initial_file = Path(args[0]) if args else None
    return int(run_app(initial_file=initial_file))


if __name__ == "__main__":
    raise SystemExit(main())
