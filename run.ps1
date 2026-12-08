$ErrorActionPreference = "Stop"

$ScriptDir = $PSScriptRoot
$VenvPython = Join-Path $ScriptDir ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $VenvPython)) {
    [Console]::Error.WriteLine("Fehler: Virtuelle Umgebung nicht gefunden unter $ScriptDir\.venv")
    [Console]::Error.WriteLine("Bitte zuerst installieren, z. B.: python -m venv .venv; .venv\Scripts\pip.exe install -e '.[dev]'")
    exit 1
}

& $VenvPython -m csv_editor.main @args
exit $LASTEXITCODE
