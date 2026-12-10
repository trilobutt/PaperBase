import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from paperbase.core.alert_ledger import AlertLedger, QueueCounts
from tools import migrate_alert_ledger


def _harvest(folder: Path) -> None:
    folder.mkdir()
    h = sqlite3.connect(folder / "harvest.db")
    h.execute("CREATE TABLE papers (key TEXT PRIMARY KEY, doi TEXT, url TEXT, title TEXT NOT "
              "NULL, norm TEXT NOT NULL, sender TEXT NOT NULL, seen TEXT NOT NULL)")
    h.executemany("INSERT INTO papers VALUES (?, ?, ?, ?, ?, ?, ?)", [
        ("doi:10.1/a", "10.1/a", None, "A", "a", "s", "2026-01-01"),
        ("title:x", None, "https://t.example/ls/click?x=1", "X", "x", "s", "2026-01-01"),
    ])
    h.commit()
    h.close()
    i = sqlite3.connect(folder / "import.db")
    i.execute("CREATE TABLE items (ord INTEGER PRIMARY KEY, item TEXT UNIQUE NOT NULL, mode "
              "TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', reason TEXT, at TEXT)")
    i.execute("CREATE TABLE budget (day TEXT PRIMARY KEY, calls INTEGER NOT NULL)")
    i.executemany("INSERT INTO items (item, mode, status, reason, at) VALUES (?, ?, ?, ?, ?)", [
        ("10.1/a", "dois", "failed", "no_oa_pdf", "2026-12-05T09:00:00+00:00"),
        ("10.1/b", "dois", "pending", None, None),
    ])
    i.execute("INSERT INTO budget VALUES ('2026-12-05', 3519)")
    i.commit()
    i.close()


def test_migration_keeps_status_budget_and_marks_the_cutoff(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PAPERBASE_DATA_DIR", str(tmp_path / "data"))
    _harvest(tmp_path / "alert_harvest")
    args = ["--harvest", str(tmp_path / "alert_harvest")]
    assert migrate_alert_ledger.main(args) == 0
    assert migrate_alert_ledger.main(args) == 1  # refuses a second run

    ledger = AlertLedger(tmp_path / "data" / "alerts.db")
    ledger.open()
    assert ledger.counts() == QueueCounts(dois_failed=1, dois_pending=1)
    assert ledger.calls_left("2026-12-05", 90_000) == 90_000 - 3519
    assert ledger.harvested_through() == datetime(2026, 12, 4, tzinfo=UTC)
    assert ledger.conn.execute("SELECT url FROM papers WHERE key = 'title:x'").fetchone() == (None,)
    assert ledger.retry_due("2027-12-01T00:00:00+00:00", max_attempts=2) == 1
    ledger.close()
