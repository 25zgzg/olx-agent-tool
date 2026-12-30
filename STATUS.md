# olx_agent_tool — статус

Оновлено: 2026-12-30

## olx-mcp 0.2.2 — WIP-фікси + NBU FX (реліз v0.2.2, 2026-12-30)
- Worktree `/tmp/opencode/olx-022`, гілка `feature/olx-mcp-0.2.2` від `dev` `57cbabd`; версія 0.2.2;
  змерджено в `dev` (`6c3cf6f`) і опубліковано як реліз `v0.2.2` (див. «Реліз v0.2.2» нижче).
- Портовано WIP-фікси: `detail_extras.rs` (об'єкт `seller` з 6 ключів, нормалізовані `condition`/`date`,
  `registered`, HTML-фолбек); `olx_search` — `order`, `truncate`, `normalize_currency` + метадані
  `returned` (до локального обрізання), `sorted_locally`, `cached`; `olx_price_stats` — `normalize_currency`
  і `warnings` (`MIXED_CATEGORIES`, `FX_UNAVAILABLE`); суфікс `notice` для ненульової не-UAH валюти.
- `DEFAULT_RETRIES = 1` (було 2); підказка `API_403_NO_URL` тепер радить передавати `url`/`targets`
  з URL замість числового id.
- Новий `rust_mcp/src/rates.rs`: курси НБУ (UAH за 1 USD/EUR) з `bank.gov.ua`; порядок: env
  `OLX_MCP_FX_USD`/`OLX_MCP_FX_EUR` → memory-cache 6 год → disk-cache (`OLX_MCP_FX_CACHE` / XDG / `~/.cache`)
  → мережа (allowlist `bank.gov.ua`, SSRF-перевірки збережено) → stale disk → none; збої тихі.
- Тести: 282 unit + 2 integration stdio (offline), release build чистий. Документація оновлена:
  root `README.md`, `rust_mcp/README.md`, `skill/olx-marketplace/SKILL.md`, `STATUS.md`, денний лог.
- Кеш пошуку підключено до `olx_search`: `rust_mcp/src/search_cache.rs`, TTL 180 s; ключ — 14 параметрів
  пошуку + `normalize_currency` + `truncate` (16 полів); bypass (не читає й не пише) при `state_file` або
  `only_new`; на влучення `cached: true` (single; у multi — коли всі запити з кешу); помилки не кешуються
  (outcome пишеться лише після успіху всього виклику); кешується сирий outcome, а `order`/`truncate`/`fields`/
  `normalize_currency`/warnings накладаються заново; повторні влучення не продовжують TTL.
  `SERVER_VERSION` = `0.2.2` (`rust_mcp/src/rpc.rs`), Cargo.toml/Cargo.lock — 0.2.2; описи схеми тулів
  згадують `order`, `truncate`, `normalize_currency`.

## Доопрацювання 2026-12-30 (надійність сервера + CI)

- **Атомарний запис стану:** `save_state_file` (`rust_mcp/src/rpc.rs`) пише
  через `<path>.<pid>.tmp` + `rename` поверх цільового файлу — краш під час
  запису більше не псує існуючий `state_file` (нові тести: атомарність і
  відсутність tmp-сміття).
- **Стійкість до panic:** `panic = "abort"` прибрано з release-профілю;
  `main.rs` обгортає `handle_line` у `catch_unwind` — panic у запиті тепер
  повертає `INTERNAL_ERROR` (нова функція `rpc::panic_error_response`), сервер
  продовжує роботу; діагностика лишається у stderr.
- **Lenient marked sections (Python):** `_CleanHTMLParser.parse_marked_section`
  override — stdlib кидає AssertionError на невідомі status keywords
  (`<![foo[...]]>`), тож fuzz-корпус падав; тепер секція толерується і
  паралсюється далі (3 регресійні тести + 13 probe-тестів у
  `test_web_agent_tool_fixes.py`).
- **CI:** `.github/workflows/ci.yml` — `cargo test --locked` + `pytest -q`
  на кожен push/PR (`dev`, `main`).
- Тести: Rust 164 → **181** (+2 на атомарність/panic-відповідь, +14 probe-тестів
  у `rpc.rs`, +1 інтеграційний stdio-лооп `rust_mcp/tests/server_loop.rs`);
  Python 749 → **766** (+3 регресії marked sections, +13 probe-тестів →
  14 items з параметризацією). README та `rust_mcp/README.md` оновлено під
  нові числа. Обидва сьюти прогнані локально: 181 passed / 766 passed,
  0 failed; product-код під час написання probe-тестів не змінювався — усі
  специфіковані поведінки вже трималися.

## Доопрацювання 2026-12-30 (2): productивність і стійкість до rate-limit

- **Паралельний `olx_details_batch`** (`rust_mcp/src/rpc.rs`): новий `par_map`
  на `std::thread::scope` (по воркеру на цілю, результати суворо в input-
  порядку, panic воркера прокидається через `catch_unwind` у `main.rs`);
  усі цілі парсяться уперед, невалідні дають per-item `INVALID_INPUT` без
  мережі. Batch із 10 оферів тепер ≈ час найдовшого запиту, а не їх суми.
- **`Retry-After` на 429/5xx** (`rust_mcp/src/fetch.rs`): `retry_after_secs`
  (цілі секунди, trim, clamp 30s; HTTP-date/дробові/overflow → None) і
  `retry_delay_ms(attempt, retry_after)` = max(лінійний 0.4→3.0s, серверний).
- **Кеш `ureq::Agent`** (`rust_mcp/src/fetch.rs`): `agent_for(timeout)` —
  один агент (і пул з'єднань) на таймаут, стійкий до poison; TLS-handshake
  більше не робиться на кожен запит у живому сервері.
- Тести: Rust 181 → **209** (+11 базових par_map/retry/agent-тестів та
  +17 probe-тестів: exactly-once counter, вкладені scopes, `Arc<Mutex>`
  collect, unicode-цифри/NBSP, `i32::MAX` без overflow, concurrent
  `agent_for` через Barrier, stdio-інтеграція batch-порядку). Python без
  змін: **766**. Обидва сьюти прогнані локально: 209 / 766 passed,
  0 failed; product-код під час probe-раунду не змінювався. Описи тулів
  «sequential → parallel» оновлені в schema та README (root і rust_mcp).

## Реліз v0.2.2 — опубліковано 2026-12-30 (GitHub)
- Гілка `feature/olx-mcp-0.2.2` (фічі `84dac88` — WIP-фікси + NBU FX, `0731573` — STATUS-знімок) змерджена
  `--no-ff` у `dev`: merge `6c3cf6f` (батьки `57cbabd` + `0731573`), запушено в `github`
  (`dev` + `feature/olx-mcp-0.2.2`); локальний `dev` тепер трекає `github/dev`.
- Test-merge у worktree `/tmp/opencode/olx-022-dev`: compile + тести зелені — 282 unit + 2 інтеграційні
  stdio (Rust), release build чистий. Python-pytest локально не ганявся: модуль `pytest` не встановлено
  (ставити не дозволено правилами) — його проганяє GitHub Actions CI на push.
- annotated-тег `v0.2.2` (`61d1a24`) → `6c3cf6f`, повідомлення «olx-mcp 0.2.2»; запушено.
- Крос-білд — той самий ручний флоу, що для v0.2.1 (обгортки перестворено у `/tmp/opencode/olx-release-build/`:
  zig 0.16.0 для musl/aarch64, llvm-mingw 20261215 для windows). Бінарники: linux-gnu 2 480 800 B,
  linux-musl 2 610 456 B (static-pie), aarch64-linux-gnu 2 182 792 B, windows-gnu 2 187 264 B (PE32+).
  Smoke з розпакованого linux-gnu пакета: initialize → serverInfo `{name:"olx-mcp", version:"0.2.2"}`
  (musl — те саме).
- GitHub Release v0.2.2 (id 503897456, non-draft, non-prerelease, latest, опубліковано
  2026-12-30T12:28:11Z): https://github.com/25zgzg/olx-agent-tool/releases/tag/v0.2.2 — 6 assets:
  `olx-mcp-0.2.2-x86_64-unknown-linux-gnu.zip` 1 202 831 B,
  `olx-mcp-0.2.2-x86_64-unknown-linux-musl.zip` 1 287 278 B,
  `olx-mcp-0.2.2-aarch64-unknown-linux-gnu.zip` 1 172 325 B,
  `olx-mcp-0.2.2-x86_64-pc-windows-gnu.zip` 1 132 093 B, `olx-marketplace-skill.zip` 5 316 B,
  `SHA256SUMS.txt` 527 B.
- Копії assets — `logs/olx_agent_tool(olx_Parser)/releases/v0.2.2/`; дигести на GitHub звірені з
  `SHA256SUMS.txt`, тіло release notes — байт-у-байт як у `/tmp/opencode/v022_notes.md`.

## Реліз v0.2.1 — опубліковано 2026-12-29/30 (GitHub)
- Гілка друга `feature/server-reliability-2026-12-30` (`a3d0f50`; коміти `cdfdefa`/`a3d0f50`) змерджена
  нашою гілкою `feature/olx-mcp-0.2.1-release` (`9f78cbc` review-фікси, `4c53045` docs/CI) у `dev`
  (merge `d0f7fd0`), запушено в `github` (`dev` + `feature/olx-mcp-0.2.1-release`).
- Review-фікси поверх роботи друга: per-item ізоляція panic у `olx_details_batch` (`catch_unwind`
  → per-item `INTERNAL_ERROR`, решта батчу ціла) + `INTERNAL_ERROR` у `error_hint`; ліміт
  паралельності батчу 3 (`BATCH_CONCURRENCY`); `Retry-After` clamp 30s → 5s; `save_state_file`
  пише унікальний tmp `<path>.<pid>.<counter>.tmp` + `sync_all`, tmp прибирається на будь-якій
  помилці, docstring чесний; обмежені таймаути в `rust_mcp/tests/server_loop.rs`; docstring
  `parse_marked_section` (досяжний у CPython ≤3.13, на 3.14+ спить; фікс друга валідний, теза
  рев'юера про «dead code» хибна); docs/версія 0.2.1; CI додає `cargo build --release --locked`.
- Тести: Rust 209 → **213** (211 unit + 2 інтеграційні), Python **766**; обидва сьюти зелені
  локально, включно з test-merge у `dev`.
- Крос-білд на хості без sudo: rustup 1.101.0 (`~/.cargo/bin`) + Zig 0.16.0 + llvm-mingw 20261215
  у `~/.local/opt/olx-release/` (скачано з нуля, архіви лишились у `archives/`). Обгортки й
  скрипт білда — `/tmp/opencode/olx-release-build/`: musl — zig cc лише як CC, лінкує rust-lld
  (static-pie); aarch64 — zig cc як CC+лінкер (glibc ≥2.30); windows — обгортка
  `x86_64-w64-mingw32-clang` без `-lgcc`/`-lgcc_eh` + `libunwind.a`, KERNEL32-шим не потрібен.
- Бінарники: linux-gnu 2 389 192 B, linux-musl 2 520 152 B (static-pie), aarch64 2 110 616 B,
  windows 2 103 808 B; release ≈ 2.3 МБ (2.30 MiB) після зняття `panic = "abort"`. Нативний smoke
  (initialize → serverInfo 0.2.1) OK; windows-.exe лише статично перевірено, runtime — ні.
- GitHub Release v0.2.1 (non-draft, non-prerelease, latest):
  https://github.com/25zgzg/olx-agent-tool/releases/tag/v0.2.1 — 6 assets (4 target-zip,
  `olx-marketplace-skill.zip`, `SHA256SUMS.txt`); копії у
  `logs/olx_agent_tool(olx_Parser)/releases/v0.2.1/`; annotated-тег `v0.2.1` (`9455130`) → `d0f7fd0`.
  sha256 assets звірені з `SHA256SUMS.txt`.

## Де зупинились
Rust MCP-сервер `olx-mcp` **0.2.2** — опубліковано на GitHub 2026-12-30: `dev` = `6c3cf6f` (merge
`--no-ff` гілки `feature/olx-mcp-0.2.2`), annotated-тег `v0.2.2` (`61d1a24`) → `6c3cf6f`, Release з
6 assets; тести 282 unit + 2 інтеграційні stdio (Rust), release build чистий; Python-pytest локально
не ганявся — його проганяє CI (див. розділ «Реліз v0.2.2» вище).

Попереднє (реліз v0.2.1): Rust MCP-сервер `olx-mcp` **0.2.1** — опубліковано на GitHub: релізний зріз `dev` = `d0f7fd0`
(після нього — лише STATUS-коміти, без змін коду), annotated-тег
`v0.2.1`, Release на 6 assets; тести 213 Rust / 766 Python (див. розділ «Реліз v0.2.1» вище).
Локальна WIP-гілка користувача `feature/olx-mcp-0.2.1-fixes` лишається незмердженою.

Попереднє (реліз 0.2.0): Rust MCP-сервер `olx-mcp` **0.2.0** у `rust_mcp/` (на гілці `dev`, `98f4a3c`; розробка —
`feature/local-qwen-rust-mcp`, `45fae67`): усі 17 пунктів ТЗ закрито (5 тулів: `olx_search`,
`olx_price_stats`, `olx_facets`, `olx_detail`, `olx_details_batch`; див. розділ «Rust MCP-сервер
olx-mcp 0.2.0» нижче). `cargo test --offline` → **164 passed, 0 failed**; release зібрано;
live-тести по stdio пройдено (пошук 1:1 з Python, detail по URL `active`, city/region-фільтри
працюють). Гілку змерджено --no-ff у `dev` (`142b996`), далі `218d5cd` (root README + скил
`olx-marketplace`) → merge `98f4a3c`; annotated-тег `v0.2.0` → `98f4a3c`. Repo `25zgzg/olx-agent-tool`
на GitHub тепер **PUBLIC**, `dev` і тег запушено в `github`. Локально: не-коммічена правка
`README.md` (лінк `releases/latest`) — закомітити наступним.
Попереднє: `feature/search-olx-pagination` (`4866553`, пагінація `search-olx`, 749 passed) —
історію збережено.

## Реліз v0.2.0 — опубліковано 2026-12-26 (GitHub)
- Repo `25zgzg/olx-agent-tool` зроблено PUBLIC (default-гілка `dev`); remote `github` =
  `https://github.com/25zgzg/olx-agent-tool.git` (додаток до `origin`). Запушено `dev` (`98f4a3c`)
  і annotated-тег `v0.2.0`.
- GitHub Release v0.2.0 (звичайний, не prerelease):
  https://github.com/25zgzg/olx-agent-tool/releases/tag/v0.2.0 — 6 assets:
  `olx-mcp-0.2.0-x86_64-unknown-linux-gnu.zip`, `olx-mcp-0.2.0-x86_64-unknown-linux-musl.zip`,
  `olx-mcp-0.2.0-aarch64-unknown-linux-gnu.zip`, `olx-mcp-0.2.0-x86_64-pc-windows-gnu.zip`,
  `olx-marketplace-skill.zip`, `SHA256SUMS.txt`; копії у
  `logs/olx_agent_tool(olx_Parser)/releases/v0.2.0/`.
- Крос-білд на хості без sudo: rustup 1.101.0 (user-local) + Zig 0.16 (aarch64, musl) +
  llvm-mingw 20261215 (windows). Таргети: linux-gnu (dynamic), linux-musl (static),
  aarch64-linux-gnu (glibc ≥ 2.30), windows-gnu (.exe; статичний CRT). Трюк llvm-mingw:
  `llvm-dlltool` зібрав справжню KERNEL32 import-бібліотеку з реальним імпортом `WaitOnAddress`.
  Windows-.exe **статично перевірено, НЕ runtime-тестувався** (Wine немає) — потрібна справжня Windows.
- Скил `skill/olx-marketplace/SKILL.md` (115 рядків); root README переписано (194 рядка).
  Код від 0.2.0 не змінювався — лише docs/skill.
- Анонімна перевірка пройдена: repo public; release non-draft/non-prerelease; sha256 assets
  збігаються з `SHA256SUMS.txt`; raw README/SKILL → 200.

## Rust MCP-сервер `olx-mcp` 0.2.0 (`45fae67`, 2026-12-26; змерджено в `dev` = `142b996`)
- 5 тулів: `olx_search` (query/queries≤10, exclude_words, limit 1..50, pages 1..10, offset,
  min/max_price з перевіркою min≤max, category_id, city_id, region_id, currency, sort,
  skip_promoted, fields, state_file+only_new+price_drops), `olx_price_stats` (статистика цін,
  квантилі/банківське округлення як у Python, `top` 0..20), `olx_facets` (category_id-поради),
  `olx_detail` (status active/removed/not_found, characteristics, photos≤10, seller, negotiable,
  delivery, desc_chars 0..4000, fields), `olx_details_batch` (1..10 цілей, помилки по елементу).
- Структуровані помилки `isError:true` + `{code, message, status?, retryable, hint}`
  (`INVALID_INPUT`, `INVALID_URL`, `API_403_NO_URL`, `BOT_BLOCKED`, `HTTP_429`, `HTTP_404`,
  `NO_LISTING_DATA`, `STATE_ERROR`).
- Честні метадані пошуку: `source`, `total_available` (null якщо невідомо), `fetched`,
  `pages_fetched`, `filtered`, `has_more`, `unapplied_filters`, `duplicates`/`dup_of`
  (позначає, не видаляє), `warnings` (PARTS/BARTER/PREPAYMENT/PRICE_MUCH_BELOW_MEDIAN/
  PROMPT_INJECTION — підказки, не фільтр), `untrusted_content:true` + `notice`.
- `state_file`: JSON `{version:1, offers:{id:{p,u,t,seen,cur}}}`; порожній рефетч зберігає старі
  p/u/t; price_drop лише в межах валюти; стан пишеться лише коли всі запити успішні.
- Виправлено (live): `classify_missing_listing` шукає маркери лише у видимому тексті (i18n-рядки
  у `<script>` більше не роблять активні оголошення `removed`); `<3`/`<-3` не трактуються як теги.
- Відомі обмеження OLX API (однаково з Python): detail-by-id з хоста → HTTP 403 → URL+HTML-фолбек;
  API може ігнорувати `limit`/`sort_by` (сервер не пересортовує/не обрізає); `currency=USD`
  повертає UAH-ціни; `total_available` кап 1000.
- Тести: 164 офлайн unit-тести; README `rust_mcp/README.md` оновлено під 0.2.0.

## Rust MCP-сервер `olx-mcp` (`c4ee828`, 2026-12-25; гілка `feature/local-qwen-rust-mcp`)
- Новий крейт `rust_mcp/` (бінарник `olx-mcp`): stdio JSON-RPC 2.0, MCP protocol `2024-11-05`;
  методи `initialize`/`notifications/initialized`/`ping`/`tools/list`/`tools/call`; некоректний
  JSON → відповідь з помилкою (-32700), невідомий метод → -32601; збій інструмента → MCP
  `isError:true` з `{code,message,status?}`; діагностика лише у stderr.
- Залежності: ureq 2 (json), serde_json, url, urlencoding. Release-профіль: strip, opt-level="z",
  lto, codegen-units=1, panic="abort". Бінарник ~1.8 МБ.
- `olx_search`: API `https://www.olx.ua/api/v1/offers/` (query/limit/offset/currency/sort_by) +
  HTML-фолбек (`__PRERENDERED_STATE__` → JSON-LD → anchor); аргументи query/limit(1..50)/
  pages(1..10)/min_price/max_price/category_id/sort/skip_promoted; повертає
  total_available/fetched/pages_fetched/items (без описів — як `--no-desc`).
- `olx_detail`: API оголошення + HTML/JSON-LD фолбек; валідація URL (лише http/https,
  olx.ua/*.olx.ua); опис обрізається до 800 символів; `date` зазвичай порожній (API деталей
  повертає 403 → HTML-фолбек без дати; так само у Python `detail-olx`).
- Виправлено плоску форму живого API: `{"data":[...],"metadata":{...}}` (раніше очікувалась
  вкладена `data.data`/`data.metadata`; Python бачив цю форму через конверт `parse_json_doc`).
- Виправлено панику на багатобайтових (кириличних) HTML: байтові case-insensitive пошуки в
  `html.rs`/`olx.rs` замість нарізання `&str` на довільних зміщеннях; регресійний тест додано.
- Тести: 47 офлайн unit-тестів (інлайн-фікстури, без мережі): `src/olx_tests.rs` + модулі в
  `html.rs`/`urls.rs`/`rpc.rs`.
- Документація: `rust_mcp/README.md` (білд/ран/інструменти/тести/RSS/MCP-конфіг/обмеження);
  розділ у `README.md`; roadmap «Port to Rust» — перший ступінь виконано.
- Обмеження (чесно): синтетичні id у anchor-фолбеку (FNV-1a замість md5 у Python); бот-блок
  визначається за HTTP 403 (у Python ще за сигнатурою тіла); entity unescape один раз.

## Пагінація `search-olx` (`4866553`, 2026-12-23; гілка `feature/search-olx-pagination`)
- Флаги: `--pages N` (деф. 1; лише ASCII-цифри ≥ 1, інакше JSON `INVALID_INPUT`, exit 2),
  `--max-pages N` (деф. 10; `--pages` понад нього клампиться, warning `--pages X clamped to --max-pages Y`
  у єдиний stderr-рядок діагностики); `--delay` тепер спить і між сторінками одного запиту
  (ніколи перед сторінкою 1 чи після останньої).
- API-шлях: `offset = max(args.offset,0) + page_idx * limit_eff`, `limit_eff = min(max(limit,1),50)`;
  дедуп id між сторінками; рання зупинка на порожній сторінці, 0 нових id або
  `offset + limit_eff >= total_elements`; `total` лише з `metadata.total_elements` (`metadata.total`
  ігнорується — page-scoped/неперевірений).
- HTML-фолбек (`__PRERENDERED_STATE__` → JSON-LD → anchor): `?page=<p>` лише для p>1 (URL сторінки 1
  байт-у-байт як раніше); `search[order]=<sort>` і `currency=<cur>` — лише коли `--sort`/`--currency`
  відмінні від дефолтів (`created_at:desc` / `UAH`); `--offset` ігнорується; повна сторінка парситься
  на кожен запит, рядки ріжуться до `--limit * --pages` після збору; рання зупинка на порожній
  сторінці, 0 нових id, `page_no >= totalPages` або досягненні ліміту; дублі по id, органічний дубль
  заміщає промо-копію на місці; `--category-id` фільтрується локально (рядки без `cat_id`, тобто
  JSON-LD/anchor, лишаються); `total_available` на фолбеку — нефільтрований `listing.listing.totalElements`.
- Помилки: сторінка 1 — як раніше (403/BOT_BLOCKED → HTML-фолбек, решта кидає); `ToolError` на
  сторінці ≥ 2 лишає зібрані рядки, warning `pagination stopped at page N: <CODE>`, метадані
  звітуються (`pages_fetched` — лише успішні запити).
- Метадані (`--stats-only`/`--summary`): JSON — `total_available` (int|null, сума по запитах),
  `fetched` (рядки до CLI-фільтрів ціни/regex/promote/only-new, може бути > `count`),
  `pages_fetched` — на одиничному об'єкті й на `total` та кожному `by_query[q]` (набори ключів рівні;
  упалий запит → `0`/`0`/`null`); TSV stats/summary вставляє
  ` total_available=<N|n/a> fetched=<N> pages_fetched=<N>` після `cats={...}` і перед ` top=`.
  Ключі — лише коли ефективний `--pages > 1` або відомий `total_available` (односторінковий вивід
  і старі exact-string тести без змін; у фікстурі `totalElements=131`).
- Лістинг: stdout без змін; stderr-рядок діагностики отримує агрегований ключ
  `pagination: {total_available, fetched, pages_fetched}` лише коли ефективний `--pages > 1`.
- Живі проби (OLX.ua HTML, 2026-12-23): `?page=2` → `pageNumber=1`, `params.offset=40`;
  `?search[order]=price:asc` → `params.sort_by == "price:asc"`; `?currency=USD` — працює;
  `?category_id=458` і `?search[category_id]=458` → HTTP 404 (категорія лише в шляху
  `/uk/<cat-slug>/q-<query>/`); `?page=99` за `totalPages=4` редиректить на сторінку 1 → рання зупинка.
- Тести: `tests/test_web_agent_tool_prerendered.py` 52 → 87 (+35), разом 749 passed (було 714);
  `search-olx --help` epilog оновлено.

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
- Реліз v0.2.2 опубліковано на GitHub 2026-12-30 (релізний зріз `dev` = `6c3cf6f`, тег `v0.2.2`,
  Release id 503897456, 6 assets — див. розділ «Реліз v0.2.2»); push і мердж зроблено.
- Прибирання не робилось (кандидати): worktree+гілки `/tmp/opencode/olx-022` (`feature/olx-mcp-0.2.2`),
  `/tmp/opencode/olx-022-dev` (`_test-merge/olx-mcp-0.2.2`), `/tmp/opencode/olx-022-notes`
  (`feature/release-0.2.2-notes`), `/tmp/opencode/olx-022-rates` (`feature/olx-mcp-0.2.2-rates`);
  локальний `dev` тепер трекає `github/dev`; локального прогону Python-pytest для 0.2.2 немає
  (покриває GitHub Actions CI).
- Реліз v0.2.1 опубліковано на GitHub (релізний зріз `dev` = `d0f7fd0`, тег `v0.2.1`, Release з 6 assets — див.
  розділ «Реліз v0.2.1»); попередній v0.2.0 — `98f4a3c`, тег `v0.2.0`. Локальні гілки
  `feature/local-qwen-rust-mcp` і `feature/search-olx-pagination` лишились.
- **Наступне:** runtime-перевірка Windows-.exe на справжній машині (зараз лише статична);
  опційно 7z-упаковка; опційно GitHub Actions workflow для відтворювальних крос-білків (вкл. macOS);
  OLX Partner API (своє оголошення через OAuth, developer.olx.ua/api/doc) — лише roadmap;
  `tests/test_parity_py_vs_rust.py` поза репо.
- Не-коммічена правка README.md (лінк https://github.com/25zgzg/olx-agent-tool/releases/latest).
- `sort`/`limit` на API-шляху OLX API може ігнорувати — задокументовано як обмеження; у 0.2.2 є локальні
  `order` (деф. `relevance`) і `truncate` (деф. true), але локального пересортування за ціною/датою без явного `order` немає.
- `rust_poc/ref_web_agent_tool.py` (2546 рядків) відстає від `web_agent_tool.py` (2729) після пагінації.
- Гілку `feature/olx-tests-hardening` змерджено ff у `dev` і запушено в `origin/dev` (`0dd2416`); локальна feature-гілка не видалена.
- Rust PoC повертає `INVALID_INPUT` замість `INVALID_SCHEME` (Python уже `INVALID_SCHEME`/exit 2).
- `_url_is_promoted` — неоднозначність роздільника `-` (Крок 3).
- Legacy-блеклист: `(?<![\d.,])` не ловить десяткові ємності (`"3.5 GB"`, `"1,5 ГБ"`) —
  свідомо прийнято (`bugs.md`).
- Фазер покриття живе в `test_web_agent_tool_fuzz.py` (11 тестів, stdlib, `random.Random(42)`,
  `hypothesis` не потрібен); `tests/test_parity_py_vs_rust.py` — untracked, поза репо, для Rust-порту.
- `stash@{0}`, `stash@{1}`, `stash@{2}` — зміни іншої сесії; не дропати.
- `rust_poc/` — untracked (у git не додавати без рішення); `riski.md` — gitignored.
- Локальні feature-гілки не видалені й не пушились (лише `dev`).
- ТЗ v1.4 — затвердження користувачем; Rust-порт (18.1, 18.3, 18.8) — рішення за користувачем.

## Як запустити
- `.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` → 766 passed (через `pytest.ini`).
- `.venv\Scripts\python.exe web_agent_tool.py --help` (`fetch`, `search-olx`, `facets-olx`,
  `detail-olx`, `cache-purge`); `olx_agent_tool.py --help` (`search`, `detail`, `gpu-watch`).
- Rust MCP-сервер (`rust_mcp/`): `cargo build --release --offline` → `target/release/olx-mcp`;
  `cargo test --offline` → (0.2.1: 213 passed; на 0.2.2 — усі unit+інтеграційні проходять, кількість не фіксуємо).
  Запуск: stdio JSON-RPC (деталі в `rust_mcp/README.md`).
- `powershell -ExecutionPolicy Bypass -File run_tests.ps1 -Quick` → 22 passed (smoke; фільтр
  `help or test_cli_fetch_single_url_json or test_search_olx_single_query_tsv or blacklist_rejects`).
- Rust PoC: `powershell -ExecutionPolicy Bypass -File rust_poc\run_poc.ps1`.

## Знімок репо
- `dev` = `6c3cf6f` — merge `--no-ff` гілки `feature/olx-mcp-0.2.2` (батьки `57cbabd` + `0731573`,
  фічі `84dac88`) + STATUS-коміт про реліз (merge `feature/release-0.2.2-notes`); запушено в `github`
  (`dev` + `feature/olx-mcp-0.2.2`), `github/dev` = `6c3cf6f` + STATUS-коміт; локальний `dev` трекає `github/dev`.
- Тег `v0.2.2` (annotated, `61d1a24`) → `6c3cf6f`.
- Worktree (не прибрані): `/tmp/opencode/olx-022` — `feature/olx-mcp-0.2.2` (від `57cbabd`, `84dac88` + `0731573`);
  `/tmp/opencode/olx-022-dev` — `_test-merge/olx-mcp-0.2.2`; `/tmp/opencode/olx-022-notes` —
  `feature/release-0.2.2-notes`; `/tmp/opencode/olx-022-rates` — `feature/olx-mcp-0.2.2-rates`.
- Історія: `57cbabd` = релізний зріз 0.2.1 `d0f7fd0` + STATUS-коміти (merge `feature/status-0.2.1-snapshot-fix`):
  0.2.0 (`98f4a3c`, тег `v0.2.0`) + 0.2.1 (merge `feature/olx-mcp-0.2.1-release`, `d0f7fd0`) + STATUS-коміти
  `01a3c59`, `8b75235`; тег `v0.2.1` (annotated, `9455130`) → `d0f7fd0`.
- `feature/release-0.2.1-notes` — STATUS-коміт про реліз 0.2.1 (запушено в `github`).
- `feature/status-0.2.1-snapshot-fix` — STATUS-коміт: уточнення, що `dev` = релізний зріз `d0f7fd0`
  + STATUS-коміти (запушено в `github`).
- `feature/local-qwen-rust-mcp` = `45fae67` (25 комітів поверх `dev`-бази `3c86aea`): Rust MCP-сервер
  `olx-mcp` 0.2.0, 164 passed; змерджено в `dev`, запушено.
- `feature/search-olx-pagination` (`4866553`) — історію містить `dev`.
- Remote: `origin` → `/home/nazar/workspace/olx_agent_tool(olx_Parser)` (локальний репозиторій,
  робоче дерево на гілці `feature/olx-mcp-rust`); `github` →
  `https://github.com/25zgzg/olx-agent-tool.git` (PUBLIC, default-гілка `dev`).
- Локальні гілки (не видалені): `feature/olx-parser-core-fixes`, `feature/web-agent-tool`,
  `feature/olx-jsonld-stats-desc`, `feature/olx-live-fixes`, `chore/repo-presentation`,
  `feature/pasted-olx-compatibility`, `feature/olx-plan-day1`, `feature/olx-plan-day2`,
  `feature/olx-risk-spec-tests`, `feature/olx-tests-hardening`, `feature/search-olx-pagination`,
  `feature/local-qwen-rust-mcp`, `feature/status-0.2.1-snapshot-fix`.
