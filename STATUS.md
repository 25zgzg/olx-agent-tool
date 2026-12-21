# olx_agent_tool — статус

Оновлено: 2026-12-21

## Де зупинились
На гілці `feature/web-agent-tool`: `web_agent_tool.py` і тести (`5e1224f`), узгодження
batch-інтерфейсу `search-olx` (`b169802`: поле `query`, аліас `--db`, `--timeout`) і
прибрано шари сумісності з GPU-агентом (`c3e32e2`). Віддаптований batch-набір
`test_web_agent_tool_batch.py` (48 тестів) і `conftest.py` лишаються untracked (тести Nazar).
Робоче дерево чисте (крім untracked). Під нею — `feature/olx-parser-core-fixes`
(`da02f5c`, `28d81bb`, 115 тестів). У `dev` нічого не змержено.

## Зроблено
- Гілка `feature/olx-parser-core-fixes` (від `dev`):
  - `da02f5c`: `olx_agent_tool.py` зведено до виправленої версії — strip `<script>`/`<style>`
    разом зі вмістом, пропуск битих офферів, чорний список `\b[1-8]\s*(?:gb|гб)\b`,
    чистка TSV від табів/CR/LF, ретраї 429/500/502/503/504, відсів порожнього та
    не-об'єктного JSON; `test_olx_agent_tool.py` переписано (старий набір тестував
    неіснуючий інтерфейс `clean_html`/`matches_filters`/`OfferCache`).
  - `28d81bb`: `AttributeError` у skip-кортежі `fetch_offers` (не-dict `location`/`promotion`
    валили батч), чистка `condition` у `to_tsv_line`, регресійні тести.
- Гілка `feature/web-agent-tool`:
  - `5e1224f`: `web_agent_tool.py` (копія зовнішньої версії; `fetch`, `search-olx` з
    паралельним batch і 403-фолбеком на HTML JSON-LD, `facets-olx`, `detail-olx` з
    403-фолбеком, `cache-purge`) і новий `test_web_agent_tool.py` (122 тести).
  - Виправлено до коміту: `validate_url` блокував усі хостнейми; відновлення битої SQLite
    на Windows; void-теги з ad-класом ховали сторінку; не-dict `location`/`category`/`promotion`;
    битий `fetch_olx_raw`; гілка Product у HTML-пошуку; `@graph` у JSON-LD; порожній URL.
  - `b169802`: JSON-рядки `search-olx` віддають поле `query` (замість `q`), `--db` як
    аліас `--cache-db`, `--timeout` для `search-olx` (прокинуто у `fetch_olx_raw` і 403-фолбек).
  - `c3e32e2`: прибрано обгортки `is_blacklisted`/`classify_tier` і CLI-аліаси
    `search`/`detail`/`gpu-watch` з `web_agent_tool.py` — універсальний інструмент
    відокремлено від старого GPU-парсера.
- Batch-набір `test_web_agent_tool_batch.py` (48 тестів) віддаптовано: `conftest`-мок
  перехоплює `build_opener().open()` (а не лише `urlopen`), маршрутизує за точним
  `query=`, дає таймаут, не пускає DNS/мережу, `run_cli` повертає код виходу `main()`.
- Незакомічені правки іншої сесії (`olx_agent_tool.py`: `is_blacklisted`/`classify_tier`
  і толерантний `parse_offer`; ширший `.gitignore`) прибрані з робочого дерева в
  `stash@{0}` — вони ламали 4 тести `test_olx_agent_tool.py`. `olx_agent_tool.py` знову
  на HEAD, 115 passed.

## У роботі
Нічого.

## Далі
- Чекати рішення Nazar про мерж гілок у `dev`.
- ТЗ (чернетка 1.0) написано 2026-12-21: `Y:\py\logs\olx_agent_tool(olx_Parser)\tz.md` — чекає затвердження Nazar → далі `PLAN.md`.
- Далі порт на Rust.

## Відкриті питання
- Мерж `feature/olx-parser-core-fixes` і `feature/web-agent-tool` у `dev`.
- Untracked у теці коду: `conftest.py`, `test_web_agent_tool_batch.py`, `test_olx_agent_tool (2).py`,
  `run_tests.sh`, `run_tests.ps1`, `test_plan.md`, `.test_report.txt` — робота Nazar (його тести);
  не комітити без його рішення. `conftest.py` і batch-набір віддаптовано оркестратором під наш HTTP-шар.
- `stash@{0}`: правки `olx_agent_tool.py`/`.gitignore` з іншої сесії — вирішити, чи потрібні.
- Чи лишати `test.md` у репо.
- Чи потрібен remote.

## Як запустити
- `python web_agent_tool.py --help` (`fetch`, `search-olx`, `facets-olx`, `detail-olx`, `cache-purge`).
- `python olx_agent_tool.py --help` (`search`, `detail`, `gpu-watch`).
- `python -m pytest test_web_agent_tool.py -q` → 123 passed; `python -m pytest test_web_agent_tool_batch.py -q`
  → 48 passed; разом `python -m pytest test_web_agent_tool.py test_web_agent_tool_batch.py -q` → 171 passed.
- `python -m pytest test_olx_agent_tool.py -q` → 115 passed. Завжди з явним файлом, бо pytest без
  аргументів підхоплює `test_olx_agent_tool (2).py`.

## Знімок репо
- Гілка: `feature/web-agent-tool` (від `feature/olx-parser-core-fixes` ← `dev`)
- Коміти: `0825fa9` (бутстрап, `dev`), `da02f5c`, `28d81bb`, `5e1224f`, `b169802`, `c3e32e2`
- Remote: немає
