# olx_agent_tool — статус

Оновлено: 2026-12-22

## Де зупинились
`feature/olx-risk-spec-tests`: код-коміт `36fd594` — 22 баги аудиту виправлено (+ правки за рев'ю),
додано `test_web_agent_tool_extra.py` (107 тестів, xfail маркери знято), `pytest.ini` whitelist,
оновлено `README.md`. Голий `.venv\Scripts\python.exe -m pytest -q` → **531 passed**
(240 + 117 + 48 + 19 + 107). Гілку змерджено ff у `dev` і запушено в `origin/dev`
(https://github.com/25zgzg/olx-agent-tool, приватний); `dev` = STATUS-коміт поверх `36fd594`.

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

## Відкриті питання / поза цим фіксом
- Перенаправлення на `file://` дає `HTTP_302`/exit 1 замість `INVALID_SCHEME`/exit 2; Rust PoC
  повертає `INVALID_INPUT` замість `INVALID_SCHEME`; `_url_is_promoted` — неоднозначність
  роздільника `-` (розібрати в наступній ітерації).
- Legacy-блеклист: `(?<![\d.,])` тепер не ловить десяткові ємності (`"3.5 GB"`, `"1,5 ГБ"`) —
  свідомо прийнято, записано в `bugs.md`.
- `tests/test_property_fuzz.py` (hypothesis) — текст не зберігся (перенесено в tmp-trash);
  `hypothesis` не встановлено (нові пакети — лише з дозволу). У репо лишився
  `tests/test_parity_py_vs_rust.py` (untracked, для Rust-порту).
- `stash@{0}`, `stash@{1}`, `stash@{2}` — зміни іншої сесії; не дропати.
- `rust_poc/` — untracked (у git не додавати без рішення); `riski.md` — gitignored.
- Локальні feature-гілки не видалені й не пушились (лише `dev`).
- ТЗ v1.4 — затвердження користувачем; Rust-порт (18.1, 18.3, 18.8) — рішення за користувачем.

## Як запустити
- `.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` → 531 passed (через `pytest.ini`).
- `.venv\Scripts\python.exe web_agent_tool.py --help` (`fetch`, `search-olx`, `facets-olx`,
  `detail-olx`, `cache-purge`); `olx_agent_tool.py --help` (`search`, `detail`, `gpu-watch`).
- `powershell -ExecutionPolicy Bypass -File run_tests.ps1 -Quick` → 19 passed (smoke).
- Rust PoC: `powershell -ExecutionPolicy Bypass -File rust_poc\run_poc.ps1`.

## Знімок репо
- Гілка `feature/olx-risk-spec-tests`: `2a055c9` → `36fd594` (код + тести + README) → STATUS-коміт;
  ff у `dev` і запушено в `origin/dev`.
- Remote: `origin` → https://github.com/25zgzg/olx-agent-tool (приватний, `dev` запушено).
- Локальні гілки (не видалені): `feature/olx-parser-core-fixes`, `feature/web-agent-tool`,
  `feature/olx-jsonld-stats-desc`, `feature/olx-live-fixes`, `chore/repo-presentation`,
  `feature/pasted-olx-compatibility`, `feature/olx-plan-day1`, `feature/olx-plan-day2`,
  `feature/olx-risk-spec-tests`.
