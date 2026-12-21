# olx_agent_tool — статус

Оновлено: 2026-12-21

## Де зупинились
Усі робочі гілки змержено в `dev` (fast-forward) і запушено в
`origin/dev` (https://github.com/25zgzg/olx-agent-tool, приватний). Останній
коміт коду — `dd2fe1a` (`feature/olx-jsonld-stats-desc`): фікс багатолістингового
HTML JSON-LD фолбеку, повний `desc` за замовчуванням з `--no-desc`, `--stats-only`.
На `dev`: 145 + 115 + 48 = 308 passed (офлайн).
Далі — затвердження ТЗ.
Гілка `feature/olx-live-fixes` (`2d6a6f5`, змержена ff у `dev`): три фікси
live-дефектів (`code`/`search_url`, чистка tracking-params, заголовки anchor-фолбеку)
+ `conftest.py` (`OLXRouter` матчить URL-фрагменти другим проходом; `make_offer` — params-форма
реального OLX API). Новий `test_web_agent_tool_fixes.py` (19 тестів, сліпий spec користувача).
Разом 145 + 115 + 48 + 19 = 327 passed.

## Зроблено
- `feature/olx-parser-core-fixes` (`da02f5c`, `28d81bb`): виправлення `olx_agent_tool.py`
  (strip скриптів, пропуск битих офферів, чорний список 1–8 GB, ретраї, чистка TSV),
  переписаний `test_olx_agent_tool.py` (115 тестів).
- `feature/web-agent-tool` (`5e1224f`…`e047736`): `web_agent_tool.py` + `test_web_agent_tool.py`,
  часткові JSON-рядки з полем `query`, `--db` як аліас, `--timeout`, прибрано GPU-шимзи й
  аліаси `search`/`detail`/`gpu-watch`; `test_web_agent_tool_batch.py` (48 тестів) і
  адаптований `conftest.py` (офлайн-мок `build_opener().open()`, `OLXRouter`, `run_cli`).
- `chore/repo-presentation` (`4882652`, `bb10abe`): `README.md`, `.gitignore` (`.test_report.txt`),
  закомічені допоміжні файли (`conftest.py`, `run_tests.*`, `test_plan.md`, `test_olx_agent_tool (2).py`,
  порожній `plan.md`); створено приватний репо `25zgzg/olx-agent-tool`.
- `feature/olx-jsonld-stats-desc` (`dd2fe1a`):
  - `_extract_json_ld_objects`: рекурсивний флет вкладених `@graph`/списків.
  - `_apply_jsonld_detail` / `parse_olx_html_detail`: `offers.url` переважає URL сторінки.
  - `parse_olx_html_search`: дедуп за сирим sku/id → url → title+price + `seen_urls`-гард;
    елементи ItemList без URL / з URL=base більше не губляться (був баг «лише 1 лістинг»).
  - Опис у виводі за замовчуванням і без обрізки (`--desc-chars 0`), `--no-desc` (фільтри
    `--exclude`/`--must-match` все ще бачать опис), `--include-desc` лишено no-op; TSV має
    колонку `desc` (у multi-query `query` першою).
  - `compute_price_stats` + `search-olx --stats-only` (count, priced, min, max, avg, median,
    p25-p75 `mid_range`, `cats`; multi-query JSON → `{total, by_query}`, TSV — один total-рядок).
  - Тести: 123 → 145 (`test_web_agent_tool.py`), оновлено 2 batch-тести; README оновлено (308).
- `feature/olx-live-fixes` (`2d6a6f5`, від `ef91024`, змержено в `dev`) — три фікси в `web_agent_tool.py`:
  - Anchor-фолбек (`extract_offers_from_html_links`): заголовок з тексту `<a>` → `aria-label` →
    `title` → slug з URL → short_id; дедуп за short_id (або чищеним URL); промо-лінки
    (`search_reason=search|promoted` / `promoted`, зокрема `%7C`) відсіюються `--skip-promoted`
    (прапорець проброшено в `parse_olx_html_search(skip_promoted=...)` з `_fetch_single_olx_query`).
  - OLX short ID: `extract_short_id`, `short_id_search_url`, `clean_olx_url` (зняття
    `utm_*`/`search_reason`/`ref`/`fbclid`/`gclid`/… із збереженням `page`, `sort`), `_url_is_promoted`,
    `_slug_from_olx_url`. Кожен рядок пошуку (API `_parse_olx_item`, HTML ItemList/Product/anchors)
    і `parse_olx_html_detail` має чищений `u` (JSON-контракт лишається компактним `u`, без аліасів)
    + `code` + `search_url`; TSV отримав колонку `code` (`id price cat st city title url code [desc]`,
    у multi-query `query` першою). Ціна в `_parse_olx_item` — лише з `params` (як і було; ніякого
    top-level `price`-фолбеку). TSV: у рядків `source == "html_links_fallback"` ціна — порожня
    клітинка, не `n/a` (у них немає ціни взагалі; `n/a` лишається для API/JSON-LD без ціни).
  - `conftest.py`: `OLXRouter` — двоходовий матч: спершу як раніше (точна `query` або `/q-<slug>/`),
    і лише якщо жоден маршрут не збігся, другий прохід по `sub`, що містить `/`, як підрядок URL
    (напр. `/api/`, `olx.ua/`); 404 «no mock route» без змін. `make_offer` переведено на реальну
    params-форму OLX API (`params` з price/state, `promotion`, `last_refresh_time`; сигнатура та
    семантика аргументів ті самі, дефолт `desc=""`).
  - `test_web_agent_tool_fixes.py` (19 тестів — сліпий spec користувача; єдина правка в ньому —
    `o["url"]` → `o["u"]` у `test_short_id_from_api_offer_url`, бо JSON-рядки мають ключ `u`).
    Оновлено 7 тестів `test_web_agent_tool.py` під нову колонку `code`/поля `code`,`search_url`
    (batch-тести не ламались).
- Збережені попередні фікси: `VOID_TAGS`, literal-IP SSRF, SQLite recovery (.db/-wal/-shm),
  non-dict гарди, `timeout` у `fetch_olx_raw`/`fetch_url`, `AttributeError`-гард.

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
- Чи лишати `test.md` у репо.
- Локальні feature-гілки на GitHub не пушились (лише `dev`).

## Як запустити
- `python web_agent_tool.py --help` (`fetch`, `search-olx`, `facets-olx`, `detail-olx`, `cache-purge`).
- `python olx_agent_tool.py --help` (`search`, `detail`, `gpu-watch`).
- `python -m pytest test_web_agent_tool.py -q` → 145 passed; `python -m pytest test_olx_agent_tool.py -q`
  → 115 passed; `python -m pytest test_web_agent_tool_batch.py -q` → 48 passed;
  `python -m pytest test_web_agent_tool_fixes.py -q` → 19 passed; разом → 327 passed.
  Завжди з явними файлами, бо pytest без аргументів підхоплює `test_olx_agent_tool (2).py`.

## Знімок репо
- Гілка: `dev` → HEAD (останній код-коміт `2d6a6f5` з `feature/olx-live-fixes`, ff-мерж; STATUS-коміти поверх; запушено в `origin/dev`). Локальні гілки `feature/olx-parser-core-fixes`, `feature/web-agent-tool`,
  `feature/olx-jsonld-stats-desc`, `chore/repo-presentation`, `feature/pasted-olx-compatibility`, `feature/olx-live-fixes` — на місці, не видалені
- Коміти: `0825fa9` (бутстрап) → `da02f5c` → `28d81bb` → `5e1224f` → `b169802` → `c3e32e2` → `751aaec` → `e047736` → `0f80f20` → `a0b36f0` → `4882652` → `bb10abe` → `dd2fe1a` → `ef91024` → `2d6a6f5`
- Remote: `origin` → https://github.com/25zgzg/olx-agent-tool (приватний, `dev` запушено, HEAD `2d6a6f5`)
