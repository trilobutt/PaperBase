import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from paperbase.core import alert_ledger
from paperbase.core.alert_ledger import AlertLedger, QueueCounts
from paperbase.core.alert_parse import Hit


@pytest.fixture
def ledger(tmp_path: Path):
    led = AlertLedger(tmp_path / "alerts.db")
    led.open()
    yield led
    led.close()


def _library(tmp_path: Path, *rows: tuple[str | None, str]) -> Path:
    path = tmp_path / "library.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE papers (doi TEXT, title TEXT)")
    conn.executemany("INSERT INTO papers VALUES (?, ?)", rows)
    conn.commit()
    conn.close()
    return path


def test_queue_skips_holdings_tracking_links_and_doi_twins(ledger, tmp_path: Path) -> None:
    library = _library(tmp_path, ("10.1111/HELD", ""))
    twin = "A paper listed once by DOI and once by link"
    for hit in (
        Hit("Held already", None, "10.1111/held"),
        Hit("A new paper", None, "10.1111/new"),
        Hit("Linked only to its landing page", "https://example.org/paper/9", None),
        Hit("Still behind a tracker", "https://t.example/ls/click?x=1", None),
        Hit(twin, None, "10.1111/twin"),
        Hit(twin, "https://example.org/twin", None),
    ):
        ledger.record(hit, "s", "2026-01-01")
    assert ledger.enqueue_new(library) == 3
    assert ledger.next_chunk(10) == ("dois", ["10.1111/new", "10.1111/twin"])
    assert ledger.enqueue_new(library) == 0


def test_chunks_take_one_mode_in_queue_order(ledger) -> None:
    ledger.conn.executemany(
        "INSERT INTO queue (item, mode) VALUES (?, ?)",
        [("10.1/a", "dois"), ("10.1/b", "dois"), ("https://x.org/1", "urls")],
    )
    assert ledger.next_chunk(10) == ("dois", ["10.1/a", "10.1/b"])
    ledger.settle({"10.1/a": ("done", ""), "10.1/b": ("failed", "no_oa_pdf")},
                  "2026-12-05", 2, "2026-12-05T09:00:00+00:00")
    assert ledger.next_chunk(10) == ("urls", ["https://x.org/1"])
    assert ledger.counts() == QueueCounts(dois_done=1, dois_failed=1, urls_pending=1)


def test_budget_is_per_day_and_a_refusal_spends_it(ledger) -> None:
    assert ledger.calls_left("2026-12-05", 100) == 100
    ledger.settle({}, "2026-12-05", 40, "2026-12-05T09:00:00+00:00")
    assert ledger.calls_left("2026-12-05", 100) == 60
    ledger.spend_day("2026-12-05", 100)
    assert ledger.calls_left("2026-12-05", 100) == 0
    assert ledger.calls_left("2026-12-06", 100) == 100


def test_failures_return_after_the_wait_until_attempts_run_out(ledger) -> None:
    ledger.conn.execute("INSERT INTO queue (item, mode) VALUES ('10.1/a', 'dois')")
    old = "2026-01-01T00:00:00+00:00"
    for attempt in range(1, 5):
        ledger.settle({"10.1/a": ("failed", "no_oa_pdf")}, "2026-01-01", 1, old)
        returned = ledger.retry_due("2026-06-01T00:00:00+00:00", max_attempts=4)
        assert returned == (1 if attempt < 4 else 0)
    assert ledger.retry_due("2025-06-01T00:00:00+00:00", max_attempts=9) == 0


def test_failure_views(ledger, tmp_path: Path) -> None:
    ledger.conn.executemany(
        "INSERT INTO queue (item, mode) VALUES (?, ?)",
        [("10.1/a", "dois"), ("10.1/b", "dois"), ("https://x.org/1", "urls")],
    )
    ledger.settle({"10.1/a": ("failed", "no_oa_pdf"), "10.1/b": ("failed", "no_oa_pdf"),
                   "https://x.org/1": ("failed", "not_pdf")},
                  "2026-12-05", 3, "2026-12-05T09:00:00+00:00")
    assert ledger.failure_summary() == [("no_oa_pdf", 2), ("not_pdf", 1)]
    assert [f.item for f in ledger.recent_failures(2)] == ["https://x.org/1", "10.1/b"]
    out = tmp_path / "failures.tsv"
    assert ledger.write_failures(out) == 3
    assert out.read_text(encoding="utf-8").splitlines()[0].startswith("item\tkind\treason")


def test_harvested_through_round_trips(ledger) -> None:
    assert ledger.harvested_through() is None
    when = datetime(2026, 12, 4, tzinfo=UTC)
    ledger.set_harvested_through(when)
    assert ledger.harvested_through() == when


def test_dead_tracking_links_are_tried_once(ledger, monkeypatch) -> None:
    from paperbase.core import alert_ledger

    tried: list[str] = []

    def follow(url: str) -> str | None:
        tried.append(url)
        return "https://journal.org/doi/10.1234/abc?utm_source=x" if "x=1" in url else None

    monkeypatch.setattr(alert_ledger, "follow_redirector", follow)
    ledger.record(Hit("Leads somewhere useful", "https://t.example/ls/click?x=1", None), "s", "d")
    ledger.record(Hit("Leads nowhere at all now", "https://t.example/ls/click?x=2", None), "s", "d")
    assert ledger.resolve_redirects() == 1
    assert ledger.resolve_redirects() == 0
    assert len(tried) == 2
    rows = dict(ledger.conn.execute("SELECT title, doi FROM papers"))
    assert rows == {"Leads somewhere useful": "10.1234/abc", "Leads nowhere at all now": None}


def test_resolve_redirects_commits_each_batch_and_honours_stop(tmp_path: Path, monkeypatch) -> None:
    ledger = AlertLedger(tmp_path / "alerts.db")
    ledger.open()
    total = alert_ledger.REDIRECT_BATCH * 2
    for n in range(total):
        ledger.record(Hit(f"short {n}", f"https://m.example.org/ls/click?n={n}", None),
                      "s@example.org", "2026-12-01")
    ledger.commit()
    monkeypatch.setattr(alert_ledger, "follow_redirector",
                        lambda url: "https://doi.org/10.1234/" + url.rsplit("=", 1)[1])
    calls = iter([False, True])
    resolved = ledger.resolve_redirects(should_stop=lambda: next(calls))
    assert resolved == alert_ledger.REDIRECT_BATCH
    assert not ledger.conn.in_transaction
    other = sqlite3.connect(tmp_path / "alerts.db")
    assert other.execute("SELECT count(*) FROM papers WHERE doi IS NOT NULL").fetchone()[0] == (
        alert_ledger.REDIRECT_BATCH)
    other.close()
    ledger.close()
