#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="${SCRIPT_DIR}/.venv/bin/python"

if [[ ! -x "${VENV_PY}" ]]; then
    echo "Fehler: Virtuelle Umgebung nicht gefunden unter ${SCRIPT_DIR}/.venv" >&2
    echo "Bitte zuerst installieren, z. B.: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2
    exit 1
fi

exec "${VENV_PY}" -m csv_editor.main "$@"
