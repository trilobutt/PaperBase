"""AlertLedger: the citation-alert record in `alerts.db`, beside `paperbase.db`.

Three tables. `papers` holds every citing paper ever harvested and is never emptied: once
the alert mail is binned it is the only record. `queue` holds what the importer still owes
(one DOI or URL per paper the library lacked when it was queued) with each item's outcome.
`budget` counts Unpaywall calls per UTC day. `meta` holds `harvested_through`, the time
before which every alert in the mailbox has already been harvested from another copy.

A second database rather than tables in `paperbase.db`: the ledger is bookkeeping for one
feature, half a million rows, and nothing in the library reads it. Its SQL lives here as
`paperbase.db`'s lives in `db.py`.
"""

import csv
import itertools
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from paperbase.core.alert_parse import (
    REDIRECTOR_RE,
    Hit,
    clean_url,
    follow_redirector,
    norm,
    url_doi,
)

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    key    TEXT PRIMARY KEY,
    doi    TEXT,
    url    TEXT,
    title  TEXT NOT NULL,
    norm   TEXT NOT NULL,
    sender TEXT NOT NULL,
    seen   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS queue (
    ord      INTEGER PRIMARY KEY,
    item     TEXT NOT NULL UNIQUE,
    mode     TEXT NOT NULL CHECK (mode IN ('dois', 'urls')),
    status   TEXT NOT NULL DEFAULT 'pending'
             CHECK (status IN ('pending', 'done', 'failed')),
    reason   TEXT,
    at       TEXT,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS queue_status ON queue(status, ord);
-- Covering indexes for counts() and recent_failures(): over half a million rows, a scan
-- for either took about a second, run on the UI thread after every batch.
CREATE INDEX IF NOT EXISTS queue_status_mode ON queue(status, mode);
CREATE INDEX IF NOT EXISTS queue_failed_at ON queue(status, at, ord);
CREATE TABLE IF NOT EXISTS budget (day TEXT PRIMARY KEY, calls INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Titles shorter than this ("Editorial", "Reply") collide across unrelated papers.
MIN_TITLE_KEY = 30
# Click links followed, and committed, per step of resolve_redirects.
REDIRECT_BATCH = 40


@dataclass(slots=True, frozen=True)
class QueueCounts:
    """Queue totals by mode and status."""

    dois_done: int = 0
    dois_failed: int = 0
    dois_pending: int = 0
    urls_done: int = 0
    urls_failed: int = 0
    urls_pending: int = 0

    @property
    def done(self) -> int:
        return self.dois_done + self.urls_done

    @property
    def failed(self) -> int:
        return self.dois_failed + self.urls_failed

    @property
    def pending(self) -> int:
        return self.dois_pending + self.urls_pending

    @property
    def total(self) -> int:
        return self.done + self.failed + self.pending


@dataclass(slots=True, frozen=True)
class FailedItem:
    item: str
    mode: str
    reason: str
    at: str
    attempts: int


def library_keys(library_db: Path) -> tuple[set[str], set[str]]:
    """DOIs (lower-cased) and normalised long titles the library holds, read-only."""
    conn = sqlite3.connect(library_db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        dois: set[str] = set()
        titles: set[str] = set()
        for doi, title in conn.execute("SELECT doi, title FROM papers"):
            if doi:
                dois.add(doi.strip().lower())
            if len(normed := norm(title or "")) >= MIN_TITLE_KEY:
                titles.add(normed)
        return dois, titles
    finally:
        conn.close()


class AlertLedger:
    """One connection to `alerts.db`. Open one per thread; WAL lets them coexist."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn: sqlite3.Connection | None = None

    def open(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        assert self._conn is not None, "AlertLedger not open"
        return self._conn

    def commit(self) -> None:
        self.conn.commit()

    # ---- harvest side ----

    def record(self, hit: Hit, sender: str, seen: str) -> None:
        """Upsert one harvested paper. Keyed by DOI, else long title, else URL."""
        normed = norm(hit.title)
        if hit.doi:
            key = "doi:" + hit.doi
        elif len(normed) >= MIN_TITLE_KEY:
            key = "title:" + normed
        else:
            key = "url:" + (hit.url or normed)
        self.conn.execute(
            "INSERT INTO papers VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "url = CASE WHEN url IS NULL OR url LIKE '%/click%' "
            "THEN coalesce(excluded.url, url) ELSE url END, "
            "title = CASE WHEN title = '' THEN excluded.title ELSE title END, "
            "norm = CASE WHEN norm = '' THEN excluded.norm ELSE norm END, "
            "seen = max(seen, excluded.seen)",
            (key, hit.doi, hit.url, hit.title, normed, sender, seen),
        )

    def resolve_redirects(
        self, should_stop: Callable[[], bool] = lambda: False, workers: int = 4
    ) -> int:
        """Follow every click-tracking link once; returns how many now lead somewhere.

        A link that leads nowhere is set to NULL, so a dead mailer link costs one request
        in its lifetime rather than one per run. Links are followed in batches, each
        committed on its own, so no write transaction stays open across network calls, a
        crash keeps what was followed, and `should_stop` is honoured between batches.
        """
        rows = self.conn.execute(
            "SELECT key, url FROM papers WHERE doi IS NULL AND url LIKE '%/click%'"
        ).fetchall()
        pending = [(key, url) for key, url in rows if REDIRECTOR_RE.match(url)]
        resolved = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for start in range(0, len(pending), REDIRECT_BATCH):
                if should_stop():
                    break
                batch = pending[start : start + REDIRECT_BATCH]
                targets = list(pool.map(follow_redirector, (url for _, url in batch)))
                updates = []
                for (key, _), target in zip(batch, targets, strict=True):
                    url = clean_url(target) if target else None
                    updates.append((url, url_doi(url) if url else None, key))
                    resolved += url is not None
                with self.conn:
                    self.conn.executemany(
                        "UPDATE papers SET url = ?, doi = ? WHERE key = ?", updates
                    )
        return resolved

    def enqueue_new(self, library_db: Path) -> int:
        """Queue a DOI or URL for every harvested paper the library lacks. Returns rows added.

        A DOI is preferred over a URL; a URL-only paper whose title matches a DOI-bearing
        one is the same paper and is skipped. Items already queued keep their status.
        """
        have_dois, have_titles = library_keys(library_db)
        doi_titles = {
            n for (n,) in self.conn.execute("SELECT norm FROM papers WHERE doi IS NOT NULL")
            if len(n) >= MIN_TITLE_KEY
        }
        rows: list[tuple[str, str]] = []
        query = "SELECT doi, url, norm FROM papers ORDER BY seen DESC, key"
        for doi, url, normed in self.conn.execute(query):
            if (doi and doi in have_dois) or normed in have_titles:
                continue
            if doi:
                rows.append((doi, "dois"))
            elif normed in doi_titles:
                continue
            elif url and not REDIRECTOR_RE.match(url):
                rows.append((url, "urls"))
        before = self.conn.total_changes
        with self.conn:
            self.conn.executemany("INSERT OR IGNORE INTO queue (item, mode) VALUES (?, ?)", rows)
        return self.conn.total_changes - before

    def harvested_through(self) -> datetime | None:
        """Alerts received before this were harvested elsewhere and need only binning."""
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'harvested_through'"
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def set_harvested_through(self, when: datetime) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta VALUES ('harvested_through', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (when.isoformat(),),
            )

    # ---- import side ----

    def retry_due(self, before: str, max_attempts: int) -> int:
        """Return failures settled before `before` (ISO UTC) to the queue. Returns the count."""
        with self.conn:
            cur = self.conn.execute(
                "UPDATE queue SET status = 'pending' "
                "WHERE status = 'failed' AND at < ? AND attempts < ?",
                (before, max_attempts),
            )
        return cur.rowcount

    def next_chunk(self, size: int) -> tuple[str, list[str]]:
        """The oldest pending items, all of one mode, since one worker runs one mode."""
        rows = self.conn.execute(
            "SELECT mode, item FROM queue WHERE status = 'pending' ORDER BY ord LIMIT ?",
            (size,),
        ).fetchall()
        if not rows:
            return "", []
        mode = rows[0][0]
        return mode, [item for _, item in itertools.takewhile(lambda r: r[0] == mode, rows)]

    def calls_left(self, day: str, budget: int) -> int:
        row = self.conn.execute("SELECT calls FROM budget WHERE day = ?", (day,)).fetchone()
        return budget - (row[0] if row else 0)

    def settle(
        self, results: dict[str, tuple[str, str]], day: str, calls: int, at: str
    ) -> None:
        """Record a finished chunk's outcomes and its Unpaywall calls in one transaction."""
        with self.conn:
            self.conn.executemany(
                "UPDATE queue SET status = ?, reason = ?, at = ?, attempts = attempts + 1 "
                "WHERE item = ?",
                ((status, reason or None, at, item)
                 for item, (status, reason) in results.items()),
            )
            self.conn.execute(
                "INSERT INTO budget (day, calls) VALUES (?, ?) "
                "ON CONFLICT(day) DO UPDATE SET calls = calls + excluded.calls",
                (day, calls),
            )

    def spend_day(self, day: str, budget: int) -> None:
        """Mark a day's budget used up, as when Unpaywall refuses service."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO budget (day, calls) VALUES (?, ?) "
                "ON CONFLICT(day) DO UPDATE SET calls = max(calls, excluded.calls)",
                (day, budget),
            )

    def counts(self) -> QueueCounts:
        found = {
            f"{mode}_{status}": n
            for mode, status, n in self.conn.execute(
                "SELECT mode, status, count(*) FROM queue GROUP BY 1, 2"
            )
        }
        return QueueCounts(**found)

    def failure_summary(self) -> list[tuple[str, int]]:
        """(reason, count) for every failure, commonest first."""
        return self.conn.execute(
            "SELECT coalesce(reason, ''), count(*) FROM queue WHERE status = 'failed' "
            "GROUP BY 1 ORDER BY 2 DESC"
        ).fetchall()

    def recent_failures(self, limit: int) -> list[FailedItem]:
        rows = self.conn.execute(
            "SELECT item, mode, coalesce(reason, ''), at, attempts FROM queue "
            "WHERE status = 'failed' ORDER BY at DESC, ord DESC LIMIT ?",
            (limit,),
        )
        return [FailedItem(*row) for row in rows]

    def write_failures(self, path: Path) -> int:
        """Write every failure to a tab-separated file. Returns the row count."""
        rows = self.conn.execute(
            "SELECT item, mode, coalesce(reason, ''), at, attempts FROM queue "
            "WHERE status = 'failed' ORDER BY at DESC, ord DESC"
        )
        count = 0
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh, delimiter="\t")
            writer.writerow(["item", "kind", "reason", "last tried (UTC)", "attempts"])
            for row in rows:
                writer.writerow(row)
                count += 1
        return count
