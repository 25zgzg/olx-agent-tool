# run_tests.ps1 — запуск тестового пакета на Windows (PowerShell 5.1+)
# Використання:  .\run_tests.ps1
# Або з параметрами: .\run_tests.ps1 -Quick

param(
    [switch]$Quick,        # тільки smoke-тести (5 сек)
    [switch]$NoVenv,       # не створювати venv
    [string]$Py = ""       # вказати python явно, напр. "C:\Python311\python.exe"
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

# --- 1. Знайти Python ----------------------------------------------------
function Find-Python {
    param([string]$Hint)
    if ($Hint -and (Test-Path $Hint)) { return $Hint }
    foreach ($cand in @("python", "python3", "py")) {
        try {
            $out = & $cand --version 2>&1
            if ($LASTEXITCODE -eq 0) { return $cand }
        } catch { }
    }
    throw "python не знайдено. Встанови Python 3.10+ з python.org або через winget install Python.Python.3.12"
}

$py = Find-Python -Hint $Py
Write-Host "→ python: $py" -ForegroundColor Cyan
& $py --version

# --- 2. UTF-8 для всього, щоб не ловити UnicodeDecodeError на емодзі ----
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8       = "1"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::InputEncoding  = [System.Text.Encoding]::UTF8

# --- 3. venv (якщо треба) ------------------------------------------------
if (-not $NoVenv) {
    if (-not (Test-Path ".venv\Scripts\python.exe")) {
        Write-Host "→ створюю .venv…" -ForegroundColor Cyan
        & $py -m venv .venv
    }
    $py = (Resolve-Path ".venv\Scripts\python.exe").Path
    Write-Host "→ використовую venv: $py" -ForegroundColor Cyan
}

# --- 4. pytest -----------------------------------------------------------
$hasPytest = (& $py -c "import pytest; print(pytest.__version__)" 2>$null)
if (-not $hasPytest) {
    Write-Host "→ встановлюю pytest…" -ForegroundColor Cyan
    & $py -m pip install --quiet --upgrade pip
    & $py -m pip install --quiet pytest
}

# --- 5. Запуск -----------------------------------------------------------
$report = ".test_report.txt"

if ($Quick) {
    Write-Host ""
    Write-Host "─── SMOKE (5 сек) ───" -ForegroundColor Yellow
    & $py -m pytest -q -x -k "help or test_cli_fetch_single_url_json or test_search_olx_single_query_tsv or blacklist_rejects"
    exit $LASTEXITCODE
}

Write-Host ""
Write-Host "─── FULL SUITE ───" -ForegroundColor Yellow
& $py -m pytest -v --tb=short --maxfail=20 2>&1 | Tee-Object -FilePath $report
$rc = $LASTEXITCODE

# --- 6. Підсумок ---------------------------------------------------------
Write-Host ""
Write-Host "──────────────────────" -ForegroundColor DarkGray
if ($rc -eq 0) {
    Write-Host "✅ ВСІ ТЕСТИ ПРОЙДЕНО" -ForegroundColor Green
} else {
    Write-Host "❌ Є ПАДІННЯ (див. $report)" -ForegroundColor Red
    Write-Host ""
    Write-Host "Топ-помилки:" -ForegroundColor Yellow
    Select-String -Path $report -Pattern "^(FAILED|ERROR)" | Select-Object -First 20 |
        ForEach-Object { Write-Host "  $($_.Line)" }
}
exit $rc