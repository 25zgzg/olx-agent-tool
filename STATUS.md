# olx_agent_tool — статус

Оновлено: 2026-12-23

## Де зупинились
Гілку `feature/olx-tests-hardening` (від `dev` = `96a6862`) змерджено ff у `dev` і запушено в `origin/dev` (`0dd2416`); локальна feature-гілка збережена;
6 комітів: `7dc9cb7` (Крок A — прогалини покриття) → `15e80c2` (Крок 2 — `__PRERENDERED_STATE__`)
→ `f1a4ea5` (Крок 1 — 9 багів рев'ю) → Крок 2b — доки/скрипти (README, STATUS,
`-Quick` 22 smoke, `legacy/`) → `8958872` (pre-merge: прибрано хардкод `HTTP 403` з тексту
`_LINKS_FALLBACK_WARNING`, epilog, README) → цей STATUS-коміт (HEAD гілки). Робоче дерево чисте (лише untracked `rust_poc/`,
`tests/test_parity_py_vs_rust.py`). Повний прогін `.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`
→ **714 passed, 0 xfailed**; 8 файлів за `pytest.ini` (збірка `--collect-only`:
olx 122 · web 240 · batch 48 · extra 181 · fixes 19 · fuzz 11 · http 41 · prerendered 52).

## Крок A — тести (`7dc9cb7`, 2026-12-22; у повідомленні коміту 614 passed + 1 xfailed)
- `test_web_agent_tool_extra.py` — новий розділ 8 (+54 кейси): charset/`_decode_body`,
  `CacheDB` recovery і `_looks_like_corruption`, голий `captcha` на 200 vs 403/429/503,
  `--timeout` edge для `detail-olx`/`facets-olx`, JSON-LD ціна inf/1e400/nan, порядок
  multi-URL `errors`, невалідний `--must-match`, битий img/canonical, `Barrier(4)` з cache hit,
  legacy `apply_dedup`/`http_get_json`/`parse_offer`/блеклист `8GB`.
- `test_web_agent_tool_http.py` (новий, 19 тестів) — справжній локальний `ThreadingHTTPServer`
  + subprocess CLI з `--allow-private`: редиректи 301/302/303, 5 vs 6 хопів, `REDIRECT_LOOP`,
  POST+headers, межа `max_bytes`, timeout, обрив з'єднання, windows-1251, 429/503 retry,
  exit 0/1/2/3, один JSON-рядок у stderr; teardown `shutdown`/`server_close`/`join`.
- `test_web_agent_tool_fuzz.py` (новий, 11 тестів) — детермінований stdlib-фазер
  (`random.Random(42)`, 200+ кейсів на інваріант); strict xfail документував `ValueError`
  у `_decode_body` на NUL у оголошеному charset.
- `pytest.ini` — додано обидва файли в `python_files`.

## Крок 2 — `__PRERENDERED_STATE__` (`15e80c2`, 2026-12-23; у повідомленні 666 passed + 1 xfailed)
- `search-olx` HTML-фолбек спершу читає `window.__PRERENDERED_STATE__` (`listing.listing.ads`)
  у ту саму форму рядка, що й API-шлях: `source="html_prerendered_state"`, справжні
  ціна/валюта через `params`, стан (рядок або dict), місто/регіон, id категорії, блок promotion
  (`isPromoted` → highlighted), відносні URL від базової сторінки, не-http(s) URL пропускаються,
  дублі id/url відкидаються; далі JSON-LD, далі anchor-лінки. `--max-price`/`--min-price`/
  `--stats-only`/`--summary` тепер працюють і на фолбеку.
- `_emit_diagnostics` у `cmd_search_olx`: якщо лишились рядки `html_links_fallback` або є помилки —
  **один** JSON-рядок у stderr `{"warnings":[...],"errors":[...]}` (порожні ключі не друкуються),
  stdout лишається чистим TSV/JSON, exit-коди без змін; новий текст `_LINKS_FALLBACK_WARNING`;
  `search-olx --help` epilog описує ланцюг фолбеків і `source`.
- Тести: `tests/test_web_agent_tool_prerendered.py` (52) + фікстури `tests/fixtures/olx_search_state.html`
  (state-сторінка, seller user/contact-блоки вирізано), `tests/fixtures/olx_search_links_only.html`.
- Живий smoke: `search-olx "rtx 3090" --max-price 20000 --currency UAH` → 20 рядків, 19 з ціною,
  max 16500, stderr порожній.

## Крок 1 — 9 багів рев'ю (`f1a4ea5`, 2026-12-23; фінальні 714 passed, 0 xfailed)
1. `_decode_body`: `ValueError` (NUL у оголошеному charset) → фолбек charset; strict xfail
   у `test_web_agent_tool_fuzz.py:950` знято.
2. `_SafeRedirectHandler`: валідація `Location` (`urljoin` + `validate_url`) до обробки stdlib;
   301/303/307/308 через нього; редирект на `file://`/`data:` → `INVALID_SCHEME`/exit 2
   (було `HTTP_302`/exit 1); перевірена ціль перевикористовується (без другого DNS).
3. `track_item` + legacy `apply_dedup`: зміна валюти (10000 UAH → 500 USD) оновлює базову лінію,
   рахує `seen`, без фальшивого `drop`.
4. `cmd_search_olx` (+ legacy `filter_offers`): `seen_ids.add` після фільтрів (промо-хіт у q1
   більше не ховає органічний хіт у q2).
5. `--min-price`/`--max-price` застосовуються лише до рядків у запитаній `--currency`
   (без урахування регістру); іноземні й безцінові рядки лишаються; порівняння валюти в
   stats/summary без регістру; у `track_item` валюта ніколи не NULL.
6. `process_one_url`: BOM знімається; `application/*+json`, `*+xml`; не-JSON content-type
   з тілом `[`/`{` → фолбек на HTML на `INVALID_JSON`.
7. `fetch_url`: розпакування gzip/x-gzip/deflate, `max_bytes` рахується на розпакованому потоці
   (бомба → `RESPONSE_TOO_LARGE`, битий стиск → `NETWORK_ERROR`).
8. `cache_key` з нормалізованого URL (фрагмент зрізано, host/scheme/port нормалізовано).
9. `CacheDB`: mkdir батьківської теки, помилки sqlite → `ToolError("CACHE_ERROR")`, бита БД
   бекапиться в `<db>.corrupt.<ts-us>` і warning іде в той самий один JSON-рядок stderr;
   `cache-purge` на відсутній шлях → `{"deleted_expired":0,"missing":true}` без створення файлу.
- Регресійні тести: `test_web_agent_tool_extra.py`, `test_web_agent_tool_http.py`,
  `test_olx_agent_tool.py`.
- Прибирання: старий дубль `test_olx_agent_tool (2).py` → `legacy/` (не видалено,
  `pytest.ini` його не збирає); старий `.test_report.txt` прибрано (перегенеровується, у `.gitignore`).

## Зроблено 2026-12-22 (аудит 22 багів)
- `web_agent_tool.py`: кеш зберігає повний документ (`--fields`/`max_chars` лише на виводі,
  кеш-хіт і свіжий шлях через `_apply_fetch_output_limits`); `CacheDB._open_or_recover` стирає БД
  лише при корупції, transient `OperationalError` ретраїть 3×, після recovery ставить WAL;
  `get_cache` → `None` на битому JSON; `COALESCE` для `last_price` + один commit на батч;
  `CacheDB` потоко-безпечний (`check_same_thread=False` + `RLock`, публічний `commit()`);
  валідація `id` (bool/None/inf/список → `ValueError`), `_safe_normalize_url` для JSON-LD;
  кривий charset (LookupError/UnicodeError) → meta sniff → utf-8 replace; `AD_HINT_RE` не
  застосовується до `html/head/body/main/article`; `BOT_BLOCKED` на 200 лише за сильними
  сигнатурами, голий `captcha` — на 403/429/503; `--timeout` у `detail-olx`/`facets-olx`
  (додатний скінченний, інакше `INVALID_INPUT` exit 2); порядок multi-URL `results`/`errors`
  як на вході; HTML-фолбек `search-olx` клампиться до 50; невалідний regex → `INVALID_INPUT`.
- `olx_agent_tool.py`: bool/inf ціна; `COALESCE` в `apply_dedup`; `gpu-watch` спить лише після
  першого запиту; `http_get_json` не ретраїть битий/порожній JSON; валідація `id`; `cmd_detail`
  ловить `ValueError`; `cmd_search` — `re.error` → JSON-помилка; блеклист не ловить `8 GB/s`,
  `8ГБ/с`, `8 ГБ / сек`.
- Тести: `test_web_agent_tool_extra.py` (91 → 107, секція 7 — правки за рев'ю), `pytest.ini`
  whitelist 5 файлів (голий `pytest` більше не збирає legacy `test_olx_agent_tool (2).py`),
  прибрано дубль `MODULE_NAME` у `conftest.py`; сліпий spec `test_web_agent_tool_fixes.py`
  не чіпався (blob `b124ca0c5cd1c3b9b43257d6da09f954ecfe7636`).
- `rust_poc/ref_web_agent_tool.py` оновлено після мержу (SHA-256 = у `morning-2026-12-22.md`).
- Логи: `tz.md` v1.4, `bugs.md`, денний `2026\2026-12\2026-12-22.md`, досьє `README.md`,
  підсумок `morning-2026-12-22.md`.

## План `plan.md`: що зроблено раніше (2026-12-21)
- День 1 (`feature/olx-plan-day1`, `6c13362`): `normalize_olx_url`, guard `facets-olx`,
  numeric id у `detail-olx`, `_JsonArgumentParser` (JSON `INVALID_INPUT`, exit 2).
- День 2 (`feature/olx-plan-day2`, `54ab157`): ліміти `fetch` (`--links-limit`, `--images-limit`,
  `--drop-jsonld`), `search-olx --summary`/`--summary-top`, `fetch` кілька URL + TSV, review fixes.
- Раніше: core fixes (`da02f5c`, `28d81bb`), `web_agent_tool` (`5e1224f`…`e047736`),
  repo presentation (`4882652`, `bb10abe`), JSON-LD/stats/desc (`dd2fe1a`), live fixes (`2d6a6f5`),
  `test_web_agent_tool_fixes.py` (19).

## Крок 3 і Крок 4 — заплановано, у код не брали

### Крок 3 — середні / крайові випадки рев'ю
- SSRF: дозволений `100.64.0.0/10` (CGNAT), `::ffff:` ipv4-mapped блокується, DNS rebinding не покрито.
- Уніфікувати строгу валідацію `id`/`sku` між `web_agent_tool.py` і legacy `olx_agent_tool.py`.
- `parse_olx_html_detail(..., base_url="http://[bad")` кидає сирий `ValueError`.
- `fetch --format tsv` на JSON/XML втрачає дані.
- Негативні числові флаги приймаються: `--max-bytes -1`, `--ttl`, `--concurrency 0`, `--delay`,
  `--max-chars`, `--limit`, `--offset`.
- `_parse_batch_queries(['["bad'])` тихо стає літеральним запитом.
- Крос-режимний дедуп (числовий API-id vs md5(url)) ключується на короткому `code`.
- `_url_is_promoted` — роздільник `-`.
- Втрати `parse_html`: незакритий `<a>`, дедуп img, `AD_HINT_RE` на `ad-free`/`promo-code`,
  однословний `<article>`, `<h1>` у потоці, `<table>` без `<tr>`, `aria-label`/lazy img.
- `parse_xml_doc` губить `el.tail`; false-positive DTD у коментарях/CDATA.
- Повна відмова кількох запитів дублює `errors` у stdout і stderr.
- `detect_prompt_injection` без UA/RU патернів.
- `Retry-After` і `--delay` ігноруються.
- Legacy `olx_agent_tool.py`: блеклист/SSRF/WAL — прогалини.

### Крок 4 — ідеї (не баги)
- Реальний `--fields` для `search-olx`/`detail-olx`; `--format jsonl`.
- Бюджет `--max-total-tokens` + `est_tokens` для кирилиці.
- Таблиця `price_history` + `--delta` (зараз у кеші лише `last_price`).
- Circuit breaker / rate limiter; MCP-сервер (18.2); named watchlists.

## Відкриті питання
- Гілку `feature/olx-tests-hardening` змерджено ff у `dev` і запушено в `origin/dev` (`0dd2416`); локальна feature-гілка не видалена.
- Rust PoC повертає `INVALID_INPUT` замість `INVALID_SCHEME` (Python уже `INVALID_SCHEME`/exit 2).
- `_url_is_promoted` — неоднозначність роздільника `-` (Крок 3).
- Legacy-блеклист: `(?<![\d.,])` не ловить десяткові ємності (`"3.5 GB"`, `"1,5 ГБ"`) —
  свідомо прийнято (`bugs.md`).
- Фазер покриття живе в `test_web_agent_tool_fuzz.py` (11 тестів, stdlib, `random.Random(42)`,
  `hypothesis` не потрібен); `tests/test_parity_py_vs_rust.py` — untracked, для Rust-порту.
- `stash@{0}`, `stash@{1}`, `stash@{2}` — зміни іншої сесії; не дропати.
- `rust_poc/` — untracked (у git не додавати без рішення); `riski.md` — gitignored.
- Локальні feature-гілки не видалені й не пушились (лише `dev`).
- ТЗ v1.4 — затвердження користувачем; Rust-порт (18.1, 18.3, 18.8) — рішення за користувачем.

## Як запустити
- `.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` → 714 passed, 0 xfailed (через `pytest.ini`).
- `.venv\Scripts\python.exe web_agent_tool.py --help` (`fetch`, `search-olx`, `facets-olx`,
  `detail-olx`, `cache-purge`); `olx_agent_tool.py --help` (`search`, `detail`, `gpu-watch`).
- `powershell -ExecutionPolicy Bypass -File run_tests.ps1 -Quick` → 22 passed (smoke; фільтр
  `help or test_cli_fetch_single_url_json or test_search_olx_single_query_tsv or blacklist_rejects`).
- Rust PoC: `powershell -ExecutionPolicy Bypass -File rust_poc\run_poc.ps1`.

## Знімок репо
- `feature/olx-tests-hardening` змерджено ff у `dev` (`96a6862` → `0dd2416`) і запушено; шість
  комітів: `7dc9cb7` → `15e80c2` → `f1a4ea5` → `5f8e19d` → `8958872` → `0dd2416`. Робоче дерево
  чисте, untracked `rust_poc/`, `tests/test_parity_py_vs_rust.py`.
- Remote: `origin` → https://github.com/25zgzg/olx-agent-tool (приватний); `dev` = `origin/dev` = HEAD
  (мерж-коміт `0dd2416` + STATUS-коміти поверх).
- Локальні гілки (не видалені): `feature/olx-parser-core-fixes`, `feature/web-agent-tool`,
  `feature/olx-jsonld-stats-desc`, `feature/olx-live-fixes`, `chore/repo-presentation`,
  `feature/pasted-olx-compatibility`, `feature/olx-plan-day1`, `feature/olx-plan-day2`,
  `feature/olx-risk-spec-tests`, `feature/olx-tests-hardening`.
