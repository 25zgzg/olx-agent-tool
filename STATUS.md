# olx_agent_tool — статус

Оновлено: 2026-12-21

## Де зупинились
`feature/olx-parser-core-fixes` (`28d81bb`) і `feature/web-agent-tool` (`e047736`)
змержено в `dev` (fast-forward, локально, без push). У `dev` тепер:
`olx_agent_tool.py`, `web_agent_tool.py`, `test_olx_agent_tool.py` (115 тестів),
`test_web_agent_tool.py` (123 тести), `test_web_agent_tool_batch.py` (48 тестів) і
оновлений `STATUS.md`. Усі тести на `dev` зелені (286 passed). Далі — затвердження ТЗ.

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
  - `e047736`: закомічено `test_web_agent_tool_batch.py` (48 тестів): формати входу,
    single/multi, паралельність, дедуплікація, ізоляція помилок, TSV/JSON, SQLite, edge cases.
- Batch-набір віддаптовано: `conftest`-мок перехоплює `build_opener().open()` (а не лише
  `urlopen`), маршрутизує за точним `query=`, дає таймаут, не пускає DNS/мережу,
  `run_cli` повертає код виходу `main()`.
- `dev`: `git merge --ff-only feature/olx-parser-core-fixes`, потім
  `git merge --ff-only feature/web-agent-tool` → `dev` на `e047736`.
- Створено приватний репо `25zgzg/olx-agent-tool`, додано `origin`, запушено `dev`.

## У роботі
Нічого.

## Далі
- Затвердити ТЗ (чернетка 1.0, `Y:\py\logs\olx_agent_tool(olx_Parser)\tz.md`) → створити `PLAN.md`.
- Далі порт на Rust.

## Відкриті питання
- `stash@{0}`: `olx_agent_tool.py` — інша сесія 22:02 знову додала `is_blacklisted`/
  `classify_tier` і толерантний `parse_offer` (ламає 4 тести `test_olx_agent_tool.py`).
- `stash@{1}`: `web_agent_tool.py` — інша сесія 22:01 знову додала обгортки
  `is_blacklisted`/`classify_tier` і аліаси `search`/`detail`/`gpu-watch`.
- `stash@{2}`: `olx_agent_tool.py` (ті самі зміни) + ширший `.gitignore` з іншої сесії.
  Усі три stash не дропати, поки Nazar не вирішить.
- Усі файли проєкту закомічено (включно з `conftest.py`, `run_tests.*`, `test_plan.md`,
  `test_olx_agent_tool (2).py`, порожнім `plan.md`). `.test_report.txt` тепер у `.gitignore`.
  Додано `README.md` (огляд, приклади CLI, архітектура, тести); `chore/repo-presentation` → `dev`.
- Чи лишати `test.md` у репо.
- Чи потрібен remote.

## Як запустити
- `python web_agent_tool.py --help` (`fetch`, `search-olx`, `facets-olx`, `detail-olx`, `cache-purge`).
- `python olx_agent_tool.py --help` (`search`, `detail`, `gpu-watch`).
- `python -m pytest test_web_agent_tool.py -q` → 123 passed; `python -m pytest test_olx_agent_tool.py -q`
  → 115 passed; `python -m pytest test_web_agent_tool_batch.py -q` → 48 passed; разом → 286 passed.
  Завжди з явними файлами, бо pytest без аргументів підхоплює `test_olx_agent_tool (2).py`.

## Знімок репо
- Гілка: `dev` (`feature/olx-parser-core-fixes` і `feature/web-agent-tool` — на місці, не видалені)
- Коміти: `0825fa9` (бутстрап), `da02f5c`, `28d81bb`, `5e1224f`, `b169802`, `c3e32e2`, `751aaec`, `e047736`, `0f80f20`, `a0b36f0`, `4882652`
- Remote: `origin` → https://github.com/25zgzg/olx-agent-tool (приватний, `dev` запушено на `4882652`+)
