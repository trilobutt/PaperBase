"""Feed the citation-alert harvest into the PaperBase library, headless.

Reads alert_harvest/dois_*.txt, then urls_*.txt, and runs PaperBase's own ImportWorker
over them in chunks, with the same settings the Import dialog would use. Progress lives
in alert_harvest/import.db: an item is marked only after its chunk has been flushed to
the database and the index, so the run can be killed and restarted at any point and
re-adding the item files never duplicates work.

There is no daily call budget: every item costs at most one Unpaywall call, and URL items
rarely reach Unpaywall at all. If Unpaywall answers 429 the run sleeps to the next UTC day
and carries on from the same chunk.

Usage:
    py -3.12 tools/import_alerts.py [--harvest alert_harvest] [--chunk 500]

Create alert_harvest/STOP to end the run after the current chunk. Do not import or edit
in the PaperBase window while this runs: both write the same database and index.

A database fault (any sqlite3.DatabaseError, including a failed integrity check at the start
of each chunk) stops the run for good: nothing from that chunk is recorded, and the run is
not retried, since every retry would write into the damage.
"""
import argparse
import itertools
import logging
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PyQt6.QtCore import QCoreApplication, QEventLoop

from paperbase.core.db import Database
from paperbase.core.importer import ImportWorker
from paperbase.core.indexer import Indexer
from paperbase.core.metadata import RateLimiter
from paperbase.main import _data_dir
from paperbase.ui.settings_dialog import Settings

logger = logging.getLogger("import_alerts")

# An aborted run (the index commit failing through all its retries, say) is retried after a
# pause; this many in a row means the fault is not transient and the run stops for a look.
_MAX_ABORTS = 3
_ABORT_PAUSE_SECONDS = 60

LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    ord    INTEGER PRIMARY KEY,
    item   TEXT NOT NULL UNIQUE,
    mode   TEXT NOT NULL CHECK (mode IN ('dois', 'urls')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
    reason TEXT,
    at     TEXT
);
CREATE INDEX IF NOT EXISTS items_pending ON items(status, ord);
"""


def load_items(ledger: sqlite3.Connection, harvest: Path) -> None:
    """Queue every line of the export files; items already in the ledger are untouched."""
    for mode in ("dois", "urls"):
        for path in sorted(harvest.glob(f"{mode}_*.txt")):
            lines = path.read_text(encoding="utf-8").splitlines()
            with ledger:
                ledger.executemany(
                    "INSERT OR IGNORE INTO items (item, mode) VALUES (?, ?)",
                    ((line.strip(), mode) for line in lines if line.strip()),
                )


def next_chunk(ledger: sqlite3.Connection, size: int) -> tuple[str, list[str]]:
    """The oldest pending items, all of one mode, since a worker runs a single mode."""
    rows = ledger.execute(
        "SELECT mode, item FROM items WHERE status = 'pending' ORDER BY ord LIMIT ?", (size,)
    ).fetchall()
    if not rows:
        return "", []
    mode = rows[0][0]
    return mode, [item for _, item in itertools.takewhile(lambda r: r[0] == mode, rows)]


def run_chunk(
    mode: str, items: list[str], db: Database, indexer: Indexer, settings: Settings,
    limiter: RateLimiter,
) -> tuple[dict[str, tuple[str, str]], bool, str, str, tuple[int, ...]]:
    """Import one chunk through ImportWorker, exactly as the Import dialog starts it.

    Returns each settled item's (status, reason), whether Unpaywall refused service, why
    the run aborted ("" if it did not), the database fault that stopped it ("" if none),
    and the worker's final counts. A rate-limited item is left out of the results, so it
    stays pending and is retried; so is anything the stop request or an abort kept from
    settling.
    """
    results: dict[str, tuple[str, str]] = {}
    refused = False
    aborted = ""
    db_fault = ""
    counts: tuple[int, ...] = (0, 0, 0, 0, 0, 0)
    worker = ImportWorker(
        mode=mode,
        items=items,
        db=db,
        indexer=indexer,
        library_root=Path(settings.library_root),
        user_email=settings.user_email,
        folder_pattern=settings.folder_pattern,
        secondary_dest=Path(settings.secondary_dest) if settings.secondary_dest else None,
        rate_limiter=limiter,
    )

    def on_finished(label: str, _success: bool, _review: bool) -> None:
        results[label] = ("done", "")

    def on_failed(label: str, reason: str) -> None:
        nonlocal refused
        if reason == "rate_limited":
            refused = True
            worker.request_stop()
            return
        results[label] = ("failed", reason)

    def on_run_failed(reason: str) -> None:
        nonlocal aborted
        aborted = reason

    def on_database_failed(reason: str) -> None:
        nonlocal db_fault
        db_fault = reason

    def on_progress(*values: int) -> None:
        nonlocal counts
        counts = values

    # The worker emits from its own thread; these run queued on this one, in order, and
    # the thread's own finished signal comes after every item signal. That one rather than
    # finished_all, which an exception escaping the worker would never send.
    worker.item_finished.connect(on_finished)
    worker.item_failed.connect(on_failed)
    worker.progress.connect(on_progress)
    worker.run_failed.connect(on_run_failed)
    worker.database_failed.connect(on_database_failed)
    loop = QEventLoop()
    worker.finished.connect(loop.quit)
    worker.start()
    loop.exec()
    worker.wait()
    return results, refused, aborted, db_fault, counts


def sleep_until_tomorrow(stop_file: Path) -> bool:
    """Sleep to five minutes past the next UTC midnight. False if STOP appeared."""
    now = datetime.now(UTC)
    wake = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)
    wake += timedelta(minutes=5)
    logger.info("Unpaywall refused service; sleeping until %s UTC", wake)
    while datetime.now(UTC) < wake:
        if stop_file.exists():
            return False
        time.sleep(60)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Feed the citation-alert harvest into the PaperBase library."
    )
    parser.add_argument("--harvest", type=Path, default=Path("alert_harvest"))
    parser.add_argument("--chunk", type=int, default=500)
    args = parser.parse_args(argv)
    if args.chunk <= 0:
        parser.error("--chunk must be positive")
    harvest: Path = args.harvest.resolve()
    if not harvest.is_dir():
        parser.error(f"no harvest folder at {harvest}")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(harvest / "import.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    # Per-item download warnings would run to hundreds of thousands of lines; failures and
    # their reasons are kept in the ledger instead.
    logging.getLogger("paperbase").setLevel(logging.ERROR)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    data = _data_dir()
    settings = Settings.load(data / "settings.json")
    if not settings.is_configured() or not Path(settings.library_root).is_dir():
        logger.error("PaperBase is not configured, or its library folder is missing")
        return 1
    logger.info("Library %s; second copy %s", settings.library_root,
                settings.secondary_dest or "off")

    ledger = sqlite3.connect(harvest / "import.db")
    ledger.executescript(LEDGER_SCHEMA)
    load_items(ledger, harvest)
    stop_file = harvest / "STOP"

    app = QCoreApplication(sys.argv[:1])  # noqa: F841  (the event loop needs it alive)
    db = Database(data / "paperbase.db")
    db.open()
    indexer = Indexer(data / "index")
    indexer.open()
    aborts = 0  # consecutive aborted runs; a fault that outlasts a few is not transient
    status = 0
    try:
        while not stop_file.exists():
            mode, items = next_chunk(ledger, args.chunk)
            if not items:
                logger.info("Nothing left to import")
                break

            limiter = RateLimiter()
            started = time.monotonic()
            results, refused, aborted, db_fault, counts = run_chunk(
                mode, items, db, indexer, settings, limiter)
            if db_fault:
                # Nothing from this chunk goes into the ledger: its items stay pending, and
                # any that did reach the database count as already held on the next run.
                logger.error("Database fault (%s); stopping. Back up and repair %s "
                             "before restarting", db_fault, data / "paperbase.db")
                status = 1
                break
            aborts = aborts + 1 if aborted else 0
            if aborted:
                # The items it did settle are real results and are recorded below; the
                # chunk's remainder stays pending and the next run picks it up.
                logger.error("Run aborted (%s); %d item(s) settled, the rest stay pending",
                             aborted, len(results))
            elif not results and not refused:
                # Nothing settled and nothing refused: the same chunk would come back
                # forever, so stop and leave it for a look at the log.
                logger.error("A %s chunk settled no items; stopping", mode)
                break
            stamp = datetime.now(UTC).isoformat(timespec="seconds")
            with ledger:
                ledger.executemany(
                    "UPDATE items SET status = ?, reason = ?, at = ? WHERE item = ?",
                    ((status, reason or None, stamp, item)
                     for item, (status, reason) in results.items()),
                )
            _done, _total, imported, review, failed, held = counts
            pending = ledger.execute(
                "SELECT count(*) FROM items WHERE status = 'pending'").fetchone()[0]
            logger.info(
                "%s chunk of %d in %.0fs: imported %d (%d need review), already held %d, "
                "failed %d; %d Unpaywall calls; %d pending",
                mode, len(items), time.monotonic() - started, imported, review, held,
                failed, limiter.unpaywall_calls, pending,
            )
            if aborts >= _MAX_ABORTS:
                logger.error("%d runs in a row aborted; stopping", aborts)
                break
            if aborted:
                time.sleep(_ABORT_PAUSE_SECONDS)
            if refused:
                logger.warning("Unpaywall answered 429; resuming tomorrow")
                if not sleep_until_tomorrow(stop_file):
                    break
    finally:
        indexer.close()
        db.close()
        ledger.close()
    if stop_file.exists():
        stop_file.unlink()
        logger.info("Stopped on request")
    return status


if __name__ == "__main__":
    sys.exit(main())
