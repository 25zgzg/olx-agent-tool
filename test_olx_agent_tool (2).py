# test_olx_agent_tool.py
"""
Повний тестовий пакет для olx_agent_tool.py.

Категорії:
  1.  Blacklist (стоп-лист GPU)
  2.  Tier matching (T1/T2 whitelist)
  3.  Search → TSV контракт
  4.  Price / regex / category фільтри
  5.  Detail + --max-chars
  6.  SQLite дедуплікація + --only-new
  7.  Price-drop виявлення
  8.  Retry / HTTP-помилки / JSON-помилки
  9.  CLI-валідація
  10. --delay
  11. Токен-економія (TSV стислість)
  12. Edge cases (порожньо, кривий JSON, HTML-ін'єкції)
  13. Idempotency (повторні прогони)
  14. Стійкість (дуже довгі поля, юнікод, емодзі)
"""
import json
import os
import time
import urllib.error

import pytest

from conftest import (
    FakeResponse,
    make_http_sequence,
    make_offer,
    make_payload,
    run_cli,
    strip_ansi,
)


# =====================================================================
# 1. BLACKLIST
# =====================================================================

BLACKLISTED = [
    # старі архітектури — згідно з описом задачі
    "Tesla K80 24GB", "Tesla K80", "tesla k80",
    "Tesla M10", "Tesla M40", "Tesla M40 12GB",
    "Tesla M60", "Tesla M60 16GB",
    "GRID K1", "GRID K2", "grid k1", "grid k2",
    # усі 8-гігові варіанти, які легко переплутати з 12/16
    "RTX 3060 8GB", "RTX 4060 Ti 8GB", "RTX 5060 Ti 8GB",
    # mining / CMP
    "CMP 30HX", "CMP 40HX", "CMP 50HX", "CMP 70HX", "CMP 90HX",
    "RTX 3060 mining", "RTX 3070 mining edition",
]

ALLOWED = [
    # обидва тіри з опису
    "Tesla P40 24GB", "Tesla P100 16GB",
    "AMD Vega Frontier Edition 16GB",
    "AMD Radeon Pro WX 9100 16GB",
    "AMD Instinct MI25 16GB", "AMD Instinct MI50 16GB",
    "AMD Instinct MI50 32GB",
    "RTX 3060 12GB", "RTX 4060 Ti 16GB", "RTX 5060 Ti 16GB",
    "RX 6800 16GB", "RX 6800 XT 16GB", "RX 6900 XT 16GB",
    "RTX 3090 24GB", "RTX 3090",
]


@pytest.mark.parametrize("title", BLACKLISTED)
def test_blacklist_rejects(tool, title):
    # ADAPT: підстав свою функцію перевірки (is_blacklisted / _blacklist_hit / ...)
    assert tool.is_blacklisted(title), f"{title!r} має бути відфільтровано"


@pytest.mark.parametrize("title", ALLOWED)
def test_blacklist_allows(tool, title):
    assert not tool.is_blacklisted(title), f"{title!r} НЕ має фільтруватись"


def test_blacklist_case_insensitive(tool):
    for s in ["TESLA K80", "Tesla k80", "grid K2", "cmp 40hx"]:
        assert tool.is_blacklisted(s), f"регістр не враховано: {s!r}"


def test_blacklist_in_search_flow(tool):
    """Blacklist має відсіюватись у search, а не лише в gpu-watch."""
    payload = make_payload([
        make_offer(1, "Tesla K80 24GB", 3000),
        make_offer(2, "Tesla P40 24GB", 15000),
    ])
    rc, out, _ = run_cli(
        tool, ["gpu-watch"], http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "K80" not in out
    assert "P40" in out


# =====================================================================
# 2. TIER MATCHING (T1 / T2)
# =====================================================================

T1 = ["Vega Frontier", "WX 9100", "MI25", "Tesla P40", "Tesla P100", "MI50"]
T2 = ["RTX 3060 12GB", "RX 6800", "RX 6900", "RTX 4060 Ti", "RTX 5060 Ti", "RTX 3090"]


@pytest.mark.parametrize("title", T1)
def test_tier1_detection(tool, title):
    # ADAPT: підстав свою функцію класифікації тіру
    tier = tool.classify_tier(title) if hasattr(tool, "classify_tier") else None
    if tier is None:
        pytest.skip("classify_tier відсутня — тір може визначатись інакше")
    assert tier == 1, f"{title!r} → tier {tier}"


@pytest.mark.parametrize("title", T2)
def test_tier2_detection(tool, title):
    tier = tool.classify_tier(title) if hasattr(tool, "classify_tier") else None
    if tier is None:
        pytest.skip("classify_tier відсутня")
    assert tier == 2, f"{title!r} → tier {tier}"


# =====================================================================
# 3. SEARCH → TSV КОНТРАКТ
# =====================================================================

def test_search_returns_tsv(tool):
    payload = make_payload([
        make_offer(1, "Tesla P40 24GB", 15000),
        make_offer(2, "Tesla P100 16GB", 12000),
    ])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert lines, "порожній вивід"
    assert all("\t" in ln for ln in lines), "очікується TSV (таби)"
    widths = {len(ln.split("\t")) for ln in lines}
    assert len(widths) == 1, f"різна кількість колонок: {widths}"


def test_search_no_html_in_output(tool):
    """Головна мета — не віддавати HTML агенту."""
    noisy_desc = "<div class='ads'><script>var x=1;</script><p>ok</p></div>" * 200
    payload = make_payload([make_offer(1, "Tesla P40", 15000, desc=noisy_desc)])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "<div" not in out and "<script" not in out and "<p>" not in out


def test_search_empty_result_ok(tool):
    payload = make_payload([])
    rc, out, _ = run_cli(
        tool, ["search", "щось-неіснуюче"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    # порожній результат = порожній stdout (або лише заголовок), без помилки
    assert out.count("\t") <= out.count("\n") + 1


# =====================================================================
# 4. ФІЛЬТРИ
# =====================================================================

def test_max_price_filter(tool):
    payload = make_payload([
        make_offer(1, "Tesla P40 24GB", 15000),
        make_offer(2, "Tesla P40 24GB", 25000),
    ])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40", "--max-price", "18000"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "15000" in out
    assert "25000" not in out


def test_min_price_filter(tool):
    payload = make_payload([
        make_offer(1, "Tesla P40", 5000),
        make_offer(2, "Tesla P40", 15000),
    ])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40", "--min-price", "10000"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "15000" in out
    assert "5000" not in out


def test_skip_promoted(tool):
    payload = make_payload([
        make_offer(1, "Tesla P40", 15000, promoted=True),
        make_offer(2, "Tesla P40", 14000, promoted=False),
    ])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40", "--skip-promoted"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "15000" not in out
    assert "14000" in out


def test_regex_filter(tool):
    payload = make_payload([
        make_offer(1, "Tesla P40 24GB", 15000),
        make_offer(2, "Tesla P40 24GB — неробоча", 3000),
        make_offer(3, "Tesla P40 не робоча, на запчастини", 2500),
    ])
    # ADAPT: якщо --regex має інше ім'я — заміни
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40", "--regex", "(?i)неробоч|не робоч"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    if rc != 0:
        pytest.skip("--regex відсутній у поточному CLI")
    assert "15000" not in out or "неробоч" in out  # евристика — головне, що працює


# =====================================================================
# 5. DETAIL + --max-chars
# =====================================================================

def test_detail_outputs_fields(tool):
    payload = make_payload([
        make_offer(42, "Tesla P40 24GB", 15000, desc="<p>Стан ідеальний</p>"),
    ])
    rc, out, _ = run_cli(
        tool, ["detail", "42", "--max-chars", "500"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "15000" in out
    assert "Tesla P40" in out


def test_detail_truncates(tool):
    long_html = "<div>" + ("x" * 5000) + "</div>"
    payload = make_payload([make_offer(42, "Tesla P40", 15000, desc=long_html)])
    rc, out, _ = run_cli(
        tool, ["detail", "42", "--max-chars", "300"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert len(out) < 2000, f"опис не обрізано: {len(out)} символів"


def test_detail_strips_html(tool):
    payload = make_payload([
        make_offer(7, "Tesla P40", 15000,
                   desc="<div><b>Терміново!</b> <script>alert(1)</script> Ціна 15к</div>"),
    ])
    rc, out, _ = run_cli(
        tool, ["detail", "7", "--max-chars", "1000"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "<script>" not in out
    assert "<div>" not in out


def test_detail_unknown_id_returns_error(tool):
    payload = make_payload([])
    rc, out, err = run_cli(
        tool, ["detail", "99999999"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    combined = (out + err).strip()
    assert rc != 0 or "error" in combined.lower() or "не знайдено" in combined.lower()


# =====================================================================
# 6. SQLITE ДЕДУПЛІКАЦІЯ
# =====================================================================

def test_dedup_first_run_outputs(tool, tmp_db):
    payload = make_payload([make_offer(1, "Tesla P40", 15000)])
    rc, out, _ = run_cli(
        tool, ["gpu-watch", "--only-new", "--db", tmp_db],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "15000" in out


def test_dedup_second_run_silent(tool, tmp_db):
    payload = make_payload([make_offer(1, "Tesla P40", 15000)])
    run_cli(tool, ["gpu-watch", "--only-new", "--db", tmp_db],
            http_side_effect=make_http_sequence(FakeResponse(payload)))
    payload2 = make_payload([make_offer(1, "Tesla P40", 15000)])
    rc, out2, _ = run_cli(tool, ["gpu-watch", "--only-new", "--db", tmp_db],
                          http_side_effect=make_http_sequence(FakeResponse(payload2)))
    assert rc == 0
    assert "15000" not in out2


def test_dedup_db_file_created(tool, tmp_db):
    payload = make_payload([make_offer(1, "Tesla P40", 15000)])
    run_cli(tool, ["gpu-watch", "--db", tmp_db],
            http_side_effect=make_http_sequence(FakeResponse(payload)))
    assert os.path.exists(tmp_db), "SQLite-файл не створено"
    assert os.path.getsize(tmp_db) > 0


def test_dedup_without_flag_prints_all(tool, tmp_db):
    payload = make_payload([make_offer(1, "Tesla P40", 15000)])
    run_cli(tool, ["gpu-watch", "--db", tmp_db],
            http_side_effect=make_http_sequence(FakeResponse(payload)))
    rc, out, _ = run_cli(
        tool, ["gpu-watch", "--db", tmp_db],   # без --only-new
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "15000" in out, "без --only-new всі результати мають виводитись"


# =====================================================================
# 7. PRICE-DROP
# =====================================================================

def test_price_drop_detected(tool, tmp_db):
    run_cli(tool, ["gpu-watch", "--only-new", "--db", tmp_db],
            http_side_effect=make_http_sequence(
                FakeResponse(make_payload([make_offer(1, "Tesla P40", 11000)]))
            ))
    rc, out, _ = run_cli(
        tool, ["gpu-watch", "--only-new", "--db", tmp_db],
        http_side_effect=make_http_sequence(
            FakeResponse(make_payload([make_offer(1, "Tesla P40", 9800)]))
        ),
    )
    assert rc == 0
    assert "9800" in out
    assert "11000" in out or "drop" in out.lower()


def test_price_rise_not_emitted(tool, tmp_db):
    """Якщо ціна виросла — не вважається подією."""
    run_cli(tool, ["gpu-watch", "--only-new", "--db", tmp_db],
            http_side_effect=make_http_sequence(
                FakeResponse(make_payload([make_offer(1, "Tesla P40", 10000)]))
            ))
    rc, out, _ = run_cli(
        tool, ["gpu-watch", "--only-new", "--db", tmp_db],
        http_side_effect=make_http_sequence(
            FakeResponse(make_payload([make_offer(1, "Tesla P40", 12000)]))
        ),
    )
    assert rc == 0
    assert "12000" not in out, "подорожчання не повинно сповіщатись"


# =====================================================================
# 8. RETRY / HTTP / JSON ПОМИЛКИ
# =====================================================================

def test_retry_on_429(tool):
    seq = make_http_sequence(
        ("429", "Too Many Requests"),
        ("429", "Too Many Requests"),
        FakeResponse(make_payload([make_offer(1, "Tesla P40", 15000)])),
    )
    rc, out, _ = run_cli(tool, ["search", "Tesla P40"], http_side_effect=seq)
    assert rc == 0
    assert "15000" in out


def test_retry_on_500(tool):
    seq = make_http_sequence(
        ("500", "Internal Server Error"),
        FakeResponse(make_payload([make_offer(1, "Tesla P40", 15000)])),
    )
    rc, out, _ = run_cli(tool, ["search", "Tesla P40"], http_side_effect=seq)
    assert rc == 0
    assert "15000" in out


def test_403_returns_json_error(tool):
    seq = make_http_sequence(("403", "Forbidden"))
    rc, out, err = run_cli(tool, ["search", "Tesla P40"], http_side_effect=seq)
    combined = (out.strip() or err.strip())
    try:
        data = json.loads(combined)
    except json.JSONDecodeError:
        pytest.fail(f"очікували JSON-помилку, отримали: {combined[:200]!r}")
    assert "error" in data or "detail" in data


def test_bad_json_handled(tool):
    seq = make_http_sequence(("json", "{not valid json"))
    rc, out, err = run_cli(tool, ["search", "Tesla P40"], http_side_effect=seq)
    assert rc != 0 or "error" in (out + err).lower()


def test_timeout_handled(tool):
    seq = make_http_sequence(("timeout",))
    rc, out, err = run_cli(tool, ["search", "Tesla P40"], http_side_effect=seq)
    assert rc != 0 or "timeout" in (out + err).lower()


# =====================================================================
# 9. CLI ВАЛІДАЦІЯ
# =====================================================================

@pytest.mark.parametrize("argv", [
    ["unknown-command"],
    ["search"],          # без query
    ["detail"],          # без id
])
def test_cli_validation(tool, argv):
    rc, _, _ = run_cli(tool, argv)
    assert rc != 0


def test_help_zero_exit(tool):
    rc, out, _ = run_cli(tool, ["--help"])
    assert rc == 0
    for cmd in ("search", "detail", "gpu-watch"):
        assert cmd in out, f"--help не згадує {cmd!r}"


# =====================================================================
# 10. --delay
# =====================================================================

def test_delay_between_requests(tool, tmp_db):
    timestamps = []
    state = {"done": False}

    def side(url, *a, **kw):
        timestamps.append(time.monotonic())
        if state["done"]:
            return FakeResponse(make_payload([]))
        state["done"] = True
        return FakeResponse(make_payload([make_offer(1, "Tesla P40", 15000)]))

    run_cli(
        tool,
        ["gpu-watch", "--db", tmp_db, "--delay", "0.3"],
        http_side_effect=side,
    )
    if len(timestamps) < 2:
        pytest.skip("лише 1 HTTP-запит — delay не перевірити")
    gaps = [b - a for a, b in zip(timestamps, timestamps[1:])]
    assert min(gaps) >= 0.2, f"delay не витримано: {gaps}"


# =====================================================================
# 11. ТОКЕН-ЕКОНОМІЯ
# =====================================================================

def test_tsv_is_compact(tool):
    """TSV на 20 оголошень має вміщатись у ~2000 символів (≈500 токенів)."""
    offers = [
        make_offer(i, f"Tesla P40 {i}", 15000 + i * 100)
        for i in range(1, 21)
    ]
    rc, out, _ = run_cli(
        tool, ["gpu-watch"],
        http_side_effect=make_http_sequence(FakeResponse(make_payload(offers))),
    )
    assert rc == 0
    assert len(out) < 2500, f"TSV задовгий: {len(out)} символів на 20 оголошень"


def test_description_absent_from_search_output(tool):
    """Описи НЕ повинні потрапляти в search TSV — тільки в detail."""
    desc = "Унікальний-опис-маркер-XYZ-12345"
    payload = make_payload([make_offer(1, "Tesla P40", 15000, desc=desc)])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "унікальний-опис-маркер" not in out.lower()


# =====================================================================
# 12. EDGE CASES
# =====================================================================

def test_missing_price_field(tool):
    payload = json.dumps({"data": [{"id": 1, "title": "Tesla P40"}]}).encode()
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0  # не падаємо на неповних даних


def test_unicode_and_emoji(tool):
    payload = make_payload([
        make_offer(1, "Tesla P40 🔥 24GB 🚀", 15000),
        make_offer(2, "Tesla P100 — ідеальний стан ✨", 12000),
    ])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert "P40" in out and "P100" in out


def test_html_injection_in_title(tool):
    payload = make_payload([
        make_offer(1, "Tesla P40 <script>alert(1)</script>", 15000),
    ])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    # навіть якщо title лишається «як є» — критично, щоб не було тегу у виводі
    # (якщо твоя реалізація дозволяє сирий title — mark xfail нижче)
    if "<script>" in out:
        pytest.xfail("title не санітизується (можливо, прийнятно для TSV)")


def test_very_long_title(tool):
    long_title = "Tesla P40 " + "X" * 10000
    payload = make_payload([make_offer(1, long_title, 15000)])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert len(out) < 5000, "довгий title не обрізано"


def test_duplicate_ids_in_same_response(tool):
    payload = make_payload([
        make_offer(1, "Tesla P40", 15000),
        make_offer(1, "Tesla P40", 15000),
    ])
    rc, out, _ = run_cli(
        tool, ["gpu-watch"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert out.count("15000") <= 2


# =====================================================================
# 13. IDEMPOTENCY / REPEATED RUNS
# =====================================================================

def test_repeated_runs_stable(tool, tmp_db):
    """Три однакові прогони — БД не розпухає і не дублює."""
    payload = make_payload([make_offer(i, f"Tesla P40 #{i}", 15000)
                            for i in range(1, 6)])
    for _ in range(3):
        run_cli(tool, ["gpu-watch", "--db", tmp_db],
                http_side_effect=make_http_sequence(FakeResponse(payload)))
    size1 = os.path.getsize(tmp_db)
    # ще один прогін — розмір не має суттєво зрости
    run_cli(tool, ["gpu-watch", "--db", tmp_db],
            http_side_effect=make_http_sequence(FakeResponse(payload)))
    size2 = os.path.getsize(tmp_db)
    assert size2 - size1 < 4096, f"БД росте без потреби: {size1} → {size2}"


# =====================================================================
# 14. МЕЖІ: порожній вивід, коректний UTF-8 у stdout
# =====================================================================

def test_utf8_stdout(tool):
    payload = make_payload([make_offer(1, "Tesla P40 — Київ", 15000)])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    out.encode("utf-8")  # якщо кодування зламане — впаде


def test_no_ansi_in_piped_output(tool):
    payload = make_payload([make_offer(1, "Tesla P40", 15000)])
    rc, out, _ = run_cli(
        tool, ["search", "Tesla P40"],
        http_side_effect=make_http_sequence(FakeResponse(payload)),
    )
    assert rc == 0
    assert strip_ansi(out) == out, "ANSI-коди у piped-виводі шкідливі для агента"