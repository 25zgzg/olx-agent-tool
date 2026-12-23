#!/usr/bin/env bash
# run_tests.sh — запуск усього пакета + звіт
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

# 1. Python + pytest
if ! command -v python3 >/dev/null; then
    echo "❌ python3 не знайдено" >&2; exit 1
fi

if ! python3 -c "import pytest" 2>/dev/null; then
    echo "→ встановлюю pytest у venv…"
    python3 -m venv .venv
    # shellcheck disable=SC1091
    source .venv/bin/activate
    pip install -q pytest
fi

# 2. Швидкий smoke-тест (5 сек) — раптом щось зламано базово
echo "─── SMOKE ───"
python3 -m pytest -q -x -k "help or test_cli_fetch_single_url_json or test_search_olx_single_query_tsv or blacklist_rejects" 2>/dev/null || true

# 3. Повний прогін із покроковим виводом
echo
echo "─── FULL SUITE ───"
python3 -m pytest -v --tb=short --maxfail=20 \
    -o cache_dir=.pytest_cache 2>&1 | tee .test_report.txt

# 4. Підсумок
rc=${PIPESTATUS[0]}
echo
echo "──────────────────────"
if [ "$rc" -eq 0 ]; then
    echo "✅ ВСІ ТЕСТИ ПРОЙДЕНО"
else
    echo "❌ Є ПАДІННЯ (див. .test_report.txt)"
    echo
    echo "Топ-помилки:"
    grep -E "^FAILED|^ERROR" .test_report.txt | head -20 || true
fi
exit "$rc"