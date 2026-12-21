# olx_agent_tool — статус

Оновлено: 2026-12-21

## Де зупинились
`dev` = `54ab157` (запушено в `origin/dev`, https://github.com/25zgzg/olx-agent-tool, приватний).
Гілки `feature/olx-plan-day1` і `feature/olx-plan-day2` змерджені ff у `dev`: план `plan.md`
виконано — День 1 (1.1, 1.4, 1.6, 1.3) і День 2 (2.1, 2.3, 1.7), чекбокси в `plan.md` позначені.
На `dev`: 240 + 117 + 48 + 19 = 424 passed (офлайн, на `54ab157`). Останній код-коміт — `54ab157`
(review fixes Дня 2). Далі — рішення користувача: затвердження ТЗ v1.3 і старт Rust-порту.

## План `plan.md`: що зроблено
- День 1 (`feature/olx-plan-day1`, `6c13362`):
  - 1.1 `normalize_olx_url` (`7bd6880`): `/d/<locale>/obyavlenie/…` → `/<locale>/obyavlenie/…`
    лише для `olx.ua`/`*.olx.ua`; у всіх шляхах виводу `u`; `code`/`search_url` — з чищеного URL.
  - 1.4 `facets-olx` (`57e485e`): не-dict елементи й не-dict `category` пропускаються;
    `category.id` лише `int` (не `bool`) або ASCII-рядок цифр; exit 0.
  - 1.6 `detail-olx` (`73daeeb`): не-URL `target` лише з ASCII-цифр, інакше `INVALID_INPUT` (exit 2).
  - 1.3 argparse (`d065528`): `_JsonArgumentParser` в обох CLI → JSON `INVALID_INPUT`, exit 2;
    `--help` — текст, exit 0; legacy рантайм `{"error": ...}` лишається.
- День 2 (`feature/olx-plan-day2`):
  - 2.1 ліміти `fetch` (`223cbb6`): `--links-limit` (деф. 30, 0 = без ліміту), `--images-limit`
    (деф. 10, 0 = без ліміту), `--drop-jsonld` (`json_ld` → `[]`, ключ лишається). Кеш зберігає
    повний (необрізаний) документ; ліміти й `--fields` застосовуються до копії при виводі (свіжо
    й з кеша), `metrics.out_bytes`/`out_est_tokens` перераховуються. `_non_negative_int` — ASCII-цифри.
  - 2.3 `search-olx --summary` / `--summary-top N` (`6c080ad`): статистика як у `--stats-only`
    + `top`: до N найдешевших рядків у тій самій валюті, що й статистика (`--currency`), ключі
    `id, t, p, cur, c, u, code`; `--summary` сильніший за `--stats-only`; TSV — один рядок
    `… top=<id>:<price>:<title>;…` (`:` і `;` у заголовках → пробіли).
  - 1.7 `fetch` кілька URL (`03e59d6`): позиційні `urls` (`nargs+`); одиничний `-` — stdin;
    JSON `{"results", "errors"}`; `--format tsv` — таблиця `url  status  title  text` у порядку
    входу (помилка → `status` = `error_code`, порожні `title`/`text`); exit 1 лише коли всі URL впали.
- Рев'ю Дня 2 (виправлено в `54ab157`): кеш зберігає необрізаний документ (ліміти не псують кеш),
  `top` фільтрується за `--currency`, екранування `:`/`;` у TSV `top=`, ASCII-цифри в
  `_non_negative_int`, `--summary-top` лише з `--summary`, `--fields` на кеш-хіті.

## Зроблено раніше (2026-12-21)
- `feature/olx-parser-core-fixes` (`da02f5c`, `28d81bb`): виправлення `olx_agent_tool.py`
  (strip скриптів зі вмістом, пропуск битих офферів, чорний список 1–8 GB, ретраї, чистка TSV),
  переписаний `test_olx_agent_tool.py` (115 тестів на той момент; зараз 117).
- `feature/web-agent-tool` (`5e1224f`…`e047736`): `web_agent_tool.py` + тести, `query` у JSON-рядках,
  `--db` аліас, `--timeout`, прибрано GPU-шимзи й аліаси `search`/`detail`/`gpu-watch`.
- `chore/repo-presentation` (`4882652`, `bb10abe`): `README.md`, закомічені допоміжні файли,
  приватний репо `25zgzg/olx-agent-tool`.
- `feature/olx-jsonld-stats-desc` (`dd2fe1a`): фікс «лише 1 лістинг», рекурсивний `@graph`,
  `offers.url` > URL сторінки, повний `desc` за замовчуванням (`--desc-chars 0`, `--no-desc`),
  `--stats-only`.
- `feature/olx-live-fixes` (`2d6a6f5`): anchor-фолбек із заголовками й фільтром промо, `code`/
  `search_url`, `clean_olx_url` (зняття tracking-params), JSON-LD `promo` з сирого URL,
  `test_web_agent_tool_fixes.py` (19, сліпий spec).
- Збережені фікси: `VOID_TAGS`, literal-IP SSRF, SQLite recovery, non-dict гарди, `timeout`,
  `AttributeError`-гард.

## Rust PoC (окремо, untracked `rust_poc/`)
- rustup 1.29.4, rustc/cargo 1.100.1; активний тулчейн `stable-x86_64-pc-windows-gnu`
  (MSVC-тулчейн без `link.exe`/VS Build Tools не працює).
- PoC `fetch`: release-бінарник 1.93 МБ, cold start 15–22 мс проти 236–272 мс у Python (~13×),
  вивід семантично збігається з Python на `https://example.com`; пам'ять ~паритет
  (11.78 МБ vs 11.15 МБ peak WS).
- Повний звіт: `Y:\py\logs\olx_agent_tool(olx_Parser)\rust-poc-2026-12-21.md`;
  запуск: `powershell -ExecutionPolicy Bypass -File rust_poc\run_poc.ps1`.

## У роботі
Нічого.

## Далі (потрібні рішення користувача)
- Затвердити ТЗ v1.3 (`Y:\py\logs\olx_agent_tool(olx_Parser)\tz.md`).
- Rust-порт: 18.1 (legacy `gpu-watch` — лише як JSON-конфіг), 18.3 (`rustls` чи `native-tls`),
  18.8 (`scraper` чи власний токенайзер; `serde_json` `preserve_order`); план порту.
- Інші ідеї з `plan.md`: 1.5 (HTML-фолбек `cat_id`/`cond`/`promo`/`biz`/`d`), 1.8/1.9 (паритет
  HTML-фолбеку, пагінація `--pages`), `--explain`, `--fields` у `search-olx`, MCP-сервер (18.2),
  named watchlists, `--config` тощо.
- Чи лишати `test.md` у репо (18.6); чи пушити локальні feature-гілки на GitHub.

## Відкриті питання
- `stash@{0}`, `stash@{1}`, `stash@{2}` — зміни іншої сесії (шимзи `is_blacklisted`/`classify_tier`,
  толерантний `parse_offer`); не дропати, поки Nazar не вирішить.
- Legacy `olx_agent_tool.py`: рантайм-помилки досі `{"error": ...}` (argparse вже JSON, tz 18.10).
- `rust_poc/` — untracked (9 файлів джерел/конфігів + `target/`); у git не додавати без рішення.
- Локальні feature-гілки на GitHub не пушились (лише `dev`).

## Як запустити
- `python web_agent_tool.py --help` (`fetch`, `search-olx`, `facets-olx`, `detail-olx`, `cache-purge`).
- `python olx_agent_tool.py --help` (`search`, `detail`, `gpu-watch`).
- Тести — завжди явними файлами (голий `pytest` підхопить `test_olx_agent_tool (2).py`):
  `.venv\Scripts\python.exe -m pytest test_web_agent_tool.py -q` → 240 passed;
  `test_olx_agent_tool.py` → 117; `test_web_agent_tool_batch.py` → 48; `test_web_agent_tool_fixes.py` → 19;
  разом 424 passed.
- Rust PoC: `powershell -ExecutionPolicy Bypass -File rust_poc\run_poc.ps1`.

## Знімок репо
- Гілка: `dev` → `54ab157` (`feature/olx-plan-day2`, ff, запушено в `origin/dev`). Останній
  код-коміт — `54ab157`; коміт цього STATUS.md іде поверх на `feature/olx-plan-day2`.
- Коміти: `0825fa9` → `da02f5c` → `28d81bb` → `5e1224f` → `b169802` → `c3e32e2` → `751aaec` →
  `e047736` → `0f80f20` → `a0b36f0` → `4882652` → `bb10abe` → `dd2fe1a` → `ef91024` → `2d6a6f5` →
  `1982cac` → `56849a5` → `68bf150` → `fd9692b` → `7bd6880` → `57e485e` → `73daeeb` → `d065528` →
  `6c13362` → `223cbb6` → `6c080ad` → `03e59d6` → `54ab157`
- Remote: `origin` → https://github.com/25zgzg/olx-agent-tool (приватний, `dev` запушено, HEAD `54ab157`).
- Локальні гілки (не видалені): `feature/olx-parser-core-fixes`, `feature/web-agent-tool`,
  `feature/olx-jsonld-stats-desc`, `feature/olx-live-fixes`, `chore/repo-presentation`,
  `feature/pasted-olx-compatibility`, `feature/olx-plan-day1`, `feature/olx-plan-day2`.
