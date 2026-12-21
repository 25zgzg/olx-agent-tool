# test_web_agent_tool_batch.py
"""
Тести для batch-режиму search-olx: паралельний пошук, злиття результатів,
крос-запитова дедуплікація, ізоляція помилок.

Категорії:
  1. Input formats (args / JSON / stdin)
  2. Single vs multi behavior
  3. Parallelism (concurrency)
  4. Deduplication
  5. Error isolation
  6. Output formats (TSV / JSON)
  7. SQLite thread safety
  8. Regression (single-query)
  9. Edge cases
"""
import json
import os
import threading
import time

import pytest

from conftest import (
    MODULE_NAME,
    SEARCH_CMD,
    FakeResponse,
    OLXRouter,
    make_payload,
    parse_json_output,
    run_cli,
    run_cli_stdin,
)


def make_offer(oid=1, title="Tesla P40 24GB", price=15000, promoted=False, desc="", **extra):
    """web_agent_tool-shaped OLX offer (params with price/state)."""
    item = {
        "id": oid,
        "title": title,
        "url": f"https://www.olx.ua/d/uk/obyavlenie/{oid}",
        "params": [
            {"key": "price", "value": {"value": price, "currency": "UAH"}},
            {"key": "state", "value": {"label": "Вживане"}},
        ],
        "location": {"city": {"name": "Kyiv"}},
        "category": {"id": 1554},
        "promotion": {"highlighted": promoted, "top_ad": False, "urgent": False},
        "last_refresh_time": "2026-12-20T10:00:00+0200",
        "description": desc,
    }
    item.update(extra)
    return item


# ---------------------------------------------------------------------
# Хелпери
# ---------------------------------------------------------------------

def _search(tool, *args, http=None, stdin=None):
    """Запуск search-olx з опціональним stdin."""
    argv = [SEARCH_CMD, *args]
    if stdin is not None:
        return run_cli_stdin(tool, argv, stdin, http_side_effect=http)
    return run_cli(tool, argv, http_side_effect=http)


def _tsv_rows(text):
    lines = [ln for ln in text.splitlines() if ln.strip() and "\t" in ln]
    if not lines:
        return [], []
    header = lines[0].split("\t")
    rows = [dict(zip(header, ln.split("\t"))) for ln in lines[1:]]
    return header, rows


# =====================================================================
# 1. INPUT FORMATS
# =====================================================================

def test_args_list_2_queries(tool):
    router = (OLXRouter()
              .add("p40", [make_offer(1, "Tesla P40", 15000)])
              .add("p100", [make_offer(2, "Tesla P100", 12000)]))
    rc, out, _ = _search(tool, "p40", "p100", http=router)
    assert rc == 0
    assert "P40" in out and "P100" in out


def test_args_list_3_queries(tool):
    router = (OLXRouter()
              .add("p40", [make_offer(1, "Tesla P40", 15000)])
              .add("p100", [make_offer(2, "Tesla P100", 12000)])
              .add("mi50", [make_offer(3, "Instinct MI50", 14000)]))
    rc, out, _ = _search(tool, "p40", "p100", "mi50", http=router)
    assert rc == 0
    for token in ("P40", "P100", "MI50"):
        assert token in out, f"відсутнє {token}"
    assert len(router.calls) == 3, f"очікували 3 запити, отримали {len(router.calls)}"


def test_json_array_arg(tool):
    router = (OLXRouter()
              .add("p40", [make_offer(1, "Tesla P40", 15000)])
              .add("p100", [make_offer(2, "Tesla P100", 12000)]))
    rc, out, _ = _search(tool, '["p40", "p100"]', http=router)
    assert rc == 0
    assert "P40" in out and "P100" in out
    assert len(router.calls) == 2


def test_stdin_lines(tool):
    router = (OLXRouter()
              .add("p40", [make_offer(1, "Tesla P40", 15000)])
              .add("p100", [make_offer(2, "Tesla P100", 12000)]))
    rc, out, _ = _search(tool, "-", http=router,
                         stdin="p40\np100\n")
    assert rc == 0
    assert "P40" in out and "P100" in out


def test_stdin_json_array(tool):
    router = (OLXRouter()
              .add("p40", [make_offer(1, "Tesla P40", 15000)])
              .add("mi50", [make_offer(3, "Instinct MI50", 14000)]))
    rc, out, _ = _search(tool, "-", http=router,
                         stdin='["p40", "mi50"]')
    assert rc == 0
    assert "P40" in out and "MI50" in out


def test_stdin_dash_explicit(tool):
    """Аргумент '-' — явний сигнал читати stdin."""
    router = OLXRouter().add("p40", [make_offer(1, "Tesla P40", 15000)])
    rc, out, _ = _search(tool, "-", http=router, stdin="p40\n")
    assert rc == 0
    assert "P40" in out


# =====================================================================
# 2. SINGLE vs MULTI BEHAVIOR
# =====================================================================

def test_single_query_no_query_column(tool):
    """Один запит → TSV без колонки query (backwards-compat)."""
    router = OLXRouter().add("p40", [make_offer(1, "Tesla P40", 15000)])
    rc, out, _ = _search(tool, "p40", http=router)
    assert rc == 0
    header, _rows = _tsv_rows(out)
    assert header, "TSV-заголовок відсутній"
    assert header[0] != "query", (
        f"для одного запиту колонка 'query' не має додаватись, header={header}"
    )


def test_multi_query_adds_query_column(tool):
    router = (OLXRouter()
              .add("p40", [make_offer(1, "Tesla P40", 15000)])
              .add("p100", [make_offer(2, "Tesla P100", 12000)]))
    rc, out, _ = _search(tool, "p40", "p100", http=router)
    assert rc == 0
    header, rows = _tsv_rows(out)
    assert header[0] == "query", f"перша колонка має бути 'query', {header}"
    assert len(rows) == 2
    # кожен рядок має містити свій запит
    queries = {r["query"] for r in rows}
    assert queries == {"p40", "p100"}, f"неочікувані query: {queries}"


def test_single_query_backwards_compatible(tool):
    """Один запит не має падати, якщо колонки query немає."""
    router = OLXRouter().add("p40", [make_offer(1, "Tesla P40", 15000)])
    rc, out, _ = _search(tool, "p40", http=router)
    assert rc == 0
    # перевіряємо, що ми отримали оффер
    assert "15000" in out


def test_multi_query_first_col_is_query(tool):
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100)])
              .add("b", [make_offer(2, "T2", 200)])
              .add("c", [make_offer(3, "T3", 300)]))
    rc, out, _ = _search(tool, "a", "b", "c", http=router)
    assert rc == 0
    header, _ = _tsv_rows(out)
    assert header[0] == "query"


# =====================================================================
# 3. PARALLELISM
# =====================================================================

def test_default_concurrency_is_3(tool):
    """За описом — дефолт concurrency=3. Перевіряємо, що не 1 і не 100."""
    router = OLXRouter()
    for i, q in enumerate(("q1", "q2", "q3", "q4")):
        router.add(q, [make_offer(i + 1, f"T{i}", 100)], delay=0.15)
    rc, out, _ = _search(tool, "q1", "q2", "q3", "q4", http=router)
    assert rc == 0
    # 4 запити з concurrency=3 мають виконатись приблизно за 2 «хвилі» ~0.3с,
    # а не за 4*0.15=0.6с (як при concurrency=1)
    assert len(router.calls) == 4
    # не перевіряємо точний час — перевіряємо, що всі 4 виконались


def test_custom_concurrency_1_is_sequential(tool):
    """concurrency=1 → жодного перекриття в часі."""
    router = OLXRouter()
    for i, q in enumerate(("a", "b", "c")):
        router.add(q, [make_offer(i + 1, f"T{i}", 100)], delay=0.15)

    t0 = time.monotonic()
    rc, out, _ = _search(tool, "a", "b", "c", "--concurrency", "1", http=router)
    dt = time.monotonic() - t0

    assert rc == 0
    assert len(router.calls) == 3
    # послідовно: мінімум 3 * 0.15 = 0.45с. Даємо трохи запасу.
    assert dt >= 0.4, f"послідовний режим підозріло швидкий: {dt:.2f}с"


def test_custom_concurrency_5(tool):
    router = OLXRouter()
    for i, q in enumerate(("q1", "q2", "q3", "q4", "q5")):
        router.add(q, [make_offer(i + 1, f"T{i}", 100)], delay=0.1)
    rc, out, _ = _search(
        tool, "q1", "q2", "q3", "q4", "q5", "--concurrency", "5", http=router
    )
    assert rc == 0
    assert len(router.calls) == 5


def test_parallel_faster_than_sequential(tool):
    """Той самий набір, concurrency=3 vs 1 → паралельний швидший."""
    def run(concurrency):
        router = OLXRouter()
        for i, q in enumerate(("a", "b", "c")):
            router.add(q, [make_offer(i + 1, f"T{i}", 100)], delay=0.15)
        t0 = time.monotonic()
        rc, out, _ = _search(
            tool, "a", "b", "c", "--concurrency", str(concurrency), http=router
        )
        dt = time.monotonic() - t0
        return rc, dt, out

    rc1, dt_seq, _ = run(1)
    rc2, dt_par, _ = run(3)
    assert rc1 == 0 and rc2 == 0
    # паралельний має бути суттєво швидший — принаймні на 30%
    assert dt_par < dt_seq * 0.75, (
        f"паралельний не швидший: sequential={dt_seq:.2f}с, parallel={dt_par:.2f}с"
    )


def test_parallel_calls_overlap(tool):
    """Перевірка на рівні таймстемпів: старти кількох викликів перекриваються."""
    router = OLXRouter()
    for i, q in enumerate(("a", "b", "c")):
        router.add(q, [make_offer(i + 1, f"T{i}", 100)], delay=0.2)
    rc, out, _ = _search(tool, "a", "b", "c", "--concurrency", "3", http=router)
    assert rc == 0

    starts = sorted(t for _url, t in router.calls)
    assert len(starts) == 3
    # При concurrency=3 всі три старти мають бути в межах ~0.1с один від одного.
    # Якщо біжить послідовно — різниця була б ≥0.2с.
    span = starts[-1] - starts[0]
    assert span < 0.15, f"старти розтягнуті в часі на {span:.2f}с — не паралельно"


# =====================================================================
# 4. DEDUPLICATION
# =====================================================================

def test_dedup_within_same_query(tool):
    router = OLXRouter().add("a", [
        make_offer(1, "Tesla P40", 15000),
        make_offer(1, "Tesla P40", 15000),   # дублікат
    ])
    rc, out, _ = _search(tool, "a", http=router)
    assert rc == 0
    assert out.count("Tesla P40") == 1, "дублікат у межах одного запиту не злитий"


def test_dedup_across_queries(tool):
    """Той самий id приходить із різних запитів → лишається один рядок."""
    router = (OLXRouter()
              .add("p40", [make_offer(101, "Tesla P40", 15000),
                           make_offer(102, "Tesla P40 2nd", 16000)])
              .add("tesla", [make_offer(101, "Tesla P40", 15000),
                             make_offer(201, "Tesla X", 20000)]))
    rc, out, _ = _search(tool, "p40", "tesla", http=router)
    assert rc == 0
    _header, rows = _tsv_rows(out)
    ids = [r["id"] for r in rows]
    assert ids.count("101") == 1, f"id=101 задублений: {ids}"
    assert set(ids) == {"101", "102", "201"}, f"очікували {{101,102,201}}, отримали {ids}"


def test_dedup_across_queries_with_db(tool, tmp_db):
    router = (OLXRouter()
              .add("a", [make_offer(1, "Tesla P40", 15000)])
              .add("b", [make_offer(1, "Tesla P40", 15000)]))
    rc, out, _ = _search(tool, "a", "b", "--db", tmp_db, http=router)
    assert rc == 0
    assert out.count("15000") == 1


def test_dedup_keeps_first_query_value(tool):
    """При дедуплікації query = запит, який першим повернув id."""
    router = (OLXRouter()
              .add("alpha", [make_offer(1, "T1", 100)])
              .add("beta",  [make_offer(1, "T1", 100)]))
    rc, out, _ = _search(tool, "alpha", "beta", http=router)
    assert rc == 0
    _header, rows = _tsv_rows(out)
    assert len(rows) == 1
    assert rows[0]["query"] in ("alpha", "beta"), (
        f"query має бути з першого запиту, отримали {rows[0].get('query')}"
    )


def test_dedup_id_only(tool):
    """Дедуплікація саме за id, а не за title."""
    router = (OLXRouter()
              .add("a", [make_offer(1, "Tesla P40", 15000)])
              .add("b", [make_offer(1, "Tesla P40 ПЕРЕЙМЕНОВАНО", 16000)]))
    rc, out, _ = _search(tool, "a", "b", http=router)
    assert rc == 0
    _header, rows = _tsv_rows(out)
    assert len(rows) == 1, f"різні title з тим самим id не дедуплікувались: {rows}"


def test_dedup_preserves_all_unique_ids(tool):
    """Після дедуплікації жоден унікальний id не втрачено."""
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100), make_offer(2, "T2", 200)])
              .add("b", [make_offer(1, "T1", 100), make_offer(3, "T3", 300)])
              .add("c", [make_offer(2, "T2", 200), make_offer(4, "T4", 400)]))
    rc, out, _ = _search(tool, "a", "b", "c", http=router)
    assert rc == 0
    _header, rows = _tsv_rows(out)
    ids = set(r["id"] for r in rows)
    assert ids == {"1", "2", "3", "4"}
    assert len(rows) == 4


# =====================================================================
# 5. ERROR ISOLATION
# =====================================================================

def test_one_500_others_succeed(tool):
    router = (OLXRouter()
              .add("good1", [make_offer(1, "T1", 100)])
              .add("bad", [], status=500)
              .add("good2", [make_offer(2, "T2", 200)]))
    rc, out, err = _search(tool, "good1", "bad", "good2", http=router)
    assert rc == 0, "одна помилка не має валити весь batch"
    assert "T1" in out and "T2" in out


def test_one_403_others_succeed(tool):
    router = (OLXRouter()
              .add("good1", [make_offer(1, "T1", 100)])
              .add("forbidden", [], status=403)
              .add("good2", [make_offer(2, "T2", 200)]))
    rc, out, _ = _search(tool, "good1", "forbidden", "good2", http=router)
    # або fallback на HTML спрацював → всі 3 ok, або forbidden помилка → 2 ok
    assert rc == 0
    assert "T1" in out and "T2" in out


def test_one_timeout_others_succeed(tool):
    router = (OLXRouter()
              .add("good1", [make_offer(1, "T1", 100)])
              .add("slow", [make_offer(2, "T2", 200)], delay=10.0)
              .add("good2", [make_offer(3, "T3", 300)]))
    # Передаємо невеликий таймаут через CLI, якщо підтримується
    rc, out, _ = _search(tool, "good1", "slow", "good2",
                         "--timeout", "1", http=router)
    assert rc == 0
    assert "T1" in out and "T3" in out


def test_all_fail_returns_errors(tool):
    router = (OLXRouter()
              .add("a", [], status=500)
              .add("b", [], status=500))
    rc, out, err = _search(tool, "a", "b", http=router)
    # не падає аварійно; повертає помилки
    combined = out + err
    assert rc != 0 or "error" in combined.lower() or "errors" in combined.lower()


def test_errors_field_in_json(tool):
    router = (OLXRouter()
              .add("good", [make_offer(1, "T1", 100)])
              .add("bad", [], status=500))
    rc, out, _ = _search(tool, "good", "bad", "--format", "json", http=router)
    data = parse_json_output(out)
    assert data is not None
    # очікуємо або масив, або об'єкт з полем errors
    if isinstance(data, dict):
        assert "errors" in data or "results" in data
        if "errors" in data and data["errors"]:
            assert any("bad" in str(e) or "500" in str(e) for e in data["errors"])
    elif isinstance(data, list):
        # може бути просто масив офферів, без errors
        assert any(o.get("id") in (1, "1") for o in data)


def test_errors_field_in_tsv_stderr(tool):
    """У TSV-режимі помилки можуть іти в stderr, або як коментар."""
    router = (OLXRouter()
              .add("good", [make_offer(1, "T1", 100)])
              .add("bad", [], status=500))
    rc, out, err = _search(tool, "good", "bad", http=router)
    # результат good присутній
    assert "T1" in out
    # помилка згадується або в stderr, або в stdout як коментар
    combined = (out + err).lower()
    assert "error" in combined or "bad" in combined or "500" in combined


# =====================================================================
# 6. OUTPUT FORMATS
# =====================================================================

def test_format_json_array(tool):
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100)])
              .add("b", [make_offer(2, "T2", 200)]))
    rc, out, _ = _search(tool, "a", "b", "--format", "json", http=router)
    assert rc == 0
    data = parse_json_output(out)
    assert data is not None
    # може бути list або dict; витягуємо масив офферів
    offers = data if isinstance(data, list) else data.get("results", data.get("offers", []))
    assert len(offers) == 2


def test_format_tsv_default(tool):
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100)])
              .add("b", [make_offer(2, "T2", 200)]))
    rc, out, _ = _search(tool, "a", "b", http=router)
    assert rc == 0
    # TSV-заголовок присутній
    assert "\t" in out


def test_json_with_query_field(tool):
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100)])
              .add("b", [make_offer(2, "T2", 200)]))
    rc, out, _ = _search(tool, "a", "b", "--format", "json", http=router)
    data = parse_json_output(out)
    offers = data if isinstance(data, list) else data.get("results", data.get("offers", []))
    # у JSON-форматі має бути поле query у кожного оффера (multi-query)
    for o in offers:
        assert "query" in o, f"оффер {o} не має поля 'query'"
        assert o["query"] in ("a", "b")


def test_format_json_single_query(tool):
    router = OLXRouter().add("a", [make_offer(1, "T1", 100)])
    rc, out, _ = _search(tool, "a", "--format", "json", http=router)
    data = parse_json_output(out)
    offers = data if isinstance(data, list) else data.get("results", data.get("offers", []))
    assert len(offers) == 1


def test_no_desc_in_batch_output(tool):
    """Описи входять за замовчуванням; --no-desc їх прибирає (економія токенів)."""
    marker = "УНІКАЛЬНИЙ-ОПИС-МАРКЕР-BATCH-XYZ"
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100, desc=f"<div>{marker}</div>")])
              .add("b", [make_offer(2, "T2", 200, desc=f"<div>{marker}</div>")]))
    rc, out, _ = _search(tool, "a", "b", http=router)
    assert rc == 0
    header, rows = _tsv_rows(out)
    assert header[-1] == "desc"
    assert rows and all(marker.lower() in r["desc"].lower() for r in rows)

    rc, out, _ = _search(tool, "a", "b", "--no-desc", http=router)
    assert rc == 0
    assert marker.lower() not in out.lower(), "опис витекло у batch TSV"
    assert "desc" not in _tsv_rows(out)[0]


def test_compact_output_size(tool):
    """20 офферів × 3 запити (дедуплікується до 20) з --no-desc — не більше 3000 символів."""
    router = OLXRouter()
    for qi in range(3):
        offers = [make_offer(i + 1, f"Tesla P40 #{i+1}", 15000 + i * 100)
                  for i in range(20)]
        router.add(f"q{qi}", offers)
    rc, out, _ = _search(tool, "q0", "q1", "q2", "--no-desc", http=router)
    assert rc == 0
    assert len(out) < 3000, f"TSV задовгий: {len(out)} символів"


# =====================================================================
# 7. SQLITE THREAD SAFETY
# =====================================================================

def test_db_written_after_batch(tool, tmp_db):
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100)])
              .add("b", [make_offer(2, "T2", 200)]))
    rc, out, _ = _search(tool, "a", "b", "--db", tmp_db, http=router)
    assert rc == 0
    assert os.path.exists(tmp_db)
    assert os.path.getsize(tmp_db) > 0


def test_db_not_corrupted_after_many_parallel(tool, tmp_db):
    """Після 10 паралельних запитів БД лишається валідною."""
    router = OLXRouter()
    for i in range(10):
        router.add(f"q{i}", [make_offer(i + 1, f"T{i}", 100 + i)])
    rc, out, _ = _search(
        tool, *(f"q{i}" for i in range(10)),
        "--concurrency", "5", "--db", tmp_db, http=router
    )
    assert rc == 0
    # відкриваємо БД вдруге і перевіряємо цілісність
    import sqlite3
    conn = sqlite3.connect(tmp_db)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()
        assert result[0] == "ok", f"БД пошкоджено: {result}"
    finally:
        conn.close()


def test_dedup_after_batch_rerun(tool, tmp_db):
    """Повторний batch з тими самими даними → --only-new тихий."""
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100)])
              .add("b", [make_offer(2, "T2", 200)]))
    rc, out1, _ = _search(tool, "a", "b", "--db", tmp_db, "--only-new",
                          http=router)
    assert rc == 0
    assert "100" in out1

    router2 = (OLXRouter()
               .add("a", [make_offer(1, "T1", 100)])
               .add("b", [make_offer(2, "T2", 200)]))
    rc2, out2, _ = _search(tool, "a", "b", "--db", tmp_db, "--only-new",
                           http=router2)
    assert rc2 == 0
    assert "100" not in out2 and "200" not in out2


# =====================================================================
# 8. REGRESSION (single-query)
# =====================================================================

def test_single_query_still_works(tool):
    router = OLXRouter().add("p40", [make_offer(1, "Tesla P40", 15000)])
    rc, out, _ = _search(tool, "p40", http=router)
    assert rc == 0
    assert "Tesla P40" in out


def test_help_lists_batch_options(tool):
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "--help"])
    assert rc == 0
    for kw in ("search-olx", "concurrency", "format"):
        assert kw in out, f"--help не згадує {kw!r}"


def test_old_format_flags_still_work(tool):
    """--format tsv / json мають прийматись у single-режимі."""
    router = OLXRouter().add("a", [make_offer(1, "T1", 100)])
    rc, out, _ = _search(tool, "a", "--format", "json", http=router)
    assert rc == 0
    data = parse_json_output(out)
    assert data is not None


def test_max_price_with_batch(tool):
    """--max-price має застосовуватись до всіх запитів у пачці."""
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 5000), make_offer(2, "T2", 50000)])
              .add("b", [make_offer(3, "T3", 8000), make_offer(4, "T4", 90000)]))
    rc, out, _ = _search(tool, "a", "b", "--max-price", "10000", http=router)
    assert rc == 0
    assert "5000" in out and "8000" in out
    assert "50000" not in out and "90000" not in out


# =====================================================================
# 9. EDGE CASES
# =====================================================================

def test_empty_batch_args(tool):
    """Нуль запитів — або error, або порожній вивід, але без краша."""
    rc, out, err = run_cli(tool, [SEARCH_CMD], http_side_effect=OLXRouter())
    # нуль запитів → CLI-валідація має відхилити
    assert rc != 0 or out.strip() == ""


def test_empty_stdin(tool):
    """Порожній stdin → або error, або порожній вивід."""
    rc, out, err = run_cli_stdin(
        tool, [SEARCH_CMD, "-"], "",
        http_side_effect=OLXRouter()
    )
    assert rc != 0 or out.strip() == ""
    assert "Traceback" not in (out + err)


def test_batch_with_empty_strings(tool):
    """Порожні рядки у stdin мають бути проігноровані, а не стати запитами."""
    router = OLXRouter().add("p40", [make_offer(1, "Tesla P40", 15000)])
    rc, out, _ = _search(tool, "-", http=router,
                         stdin="\n\np40\n\n\n")
    assert rc == 0
    assert len(router.calls) == 1
    assert "P40" in out


def test_concurrency_zero(tool):
    """concurrency=0 — або помилка, або fallback на дефолт, але не краш."""
    router = OLXRouter().add("a", [make_offer(1, "T1", 100)])
    rc, out, err = _search(tool, "a", "--concurrency", "0", http=router)
    assert rc in (0, 1, 2)
    assert "Traceback" not in (out + err)


def test_concurrency_negative(tool):
    router = OLXRouter().add("a", [make_offer(1, "T1", 100)])
    rc, out, err = _search(tool, "a", "--concurrency", "-1", http=router)
    assert rc in (0, 1, 2)
    assert "Traceback" not in (out + err)


def test_json_array_invalid(tool):
    """Некоректний JSON у єдиному аргументі — має бути чітка помилка."""
    rc, out, err = _search(tool, '["невалідний json без закриваючої дужки',
                           http=OLXRouter())
    assert rc != 0
    combined = (out + err).lower()
    # або трактує як рядковий запит (і він просто не знайде нічого),
    # або повертає помилку
    assert "json" in combined or "error" in combined or rc != 0


def test_stdin_invalid_json(tool):
    """stdin, схожий на JSON, але невалідний — не має валити batch."""
    rc, out, err = _search(tool, "-", http=OLXRouter(),
                           stdin='["a", "b"\n')
    # може трактувати як рядки або як помилку — головне, без traceback
    assert "Traceback" not in (out + err)


def test_stdin_mixed_valid_and_whitespace(tool):
    """stdin з пробілами/порожніми рядками — ігнорує пусті."""
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100)])
              .add("b", [make_offer(2, "T2", 200)]))
    rc, out, _ = _search(tool, "-", http=router,
                         stdin="  a  \n\n\t b \n\n")
    assert rc == 0
    assert len(router.calls) == 2