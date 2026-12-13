"""One-off: merge the command-line harvest's ledgers into PaperBase's alerts.db.

Copies `<harvest>/harvest.db` (papers) and `<harvest>/import.db` (queue and Unpaywall
budget) into `alerts.db` in the PaperBase data directory, keeping every item's status, and
records that all alert mail received before `--cutoff` was already harvested, so the first
Gmail run bins that mail without downloading it. Click-tracking links the harvest already
failed to follow are cleared. Refuses to run over a queue that already holds items. Run it
with PaperBase closed and the command-line import stopped.

    py -3.12 tools/migrate_alert_ledger.py --harvest alert_harvest
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paperbase.core.alert_ledger import AlertLedger
from paperbase.main import _data_dir

# The Thunderbird copy the harvest read held every alert received before this instant.
DEFAULT_CUTOFF = "2026-12-04T00:00:00+00:00"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Merge the alert harvest into alerts.db.")
    parser.add_argument("--harvest", type=Path, required=True)
    parser.add_argument("--cutoff", default=DEFAULT_CUTOFF)
    args = parser.parse_args(argv)
    harvest_db = args.harvest / "harvest.db"
    import_db = args.harvest / "import.db"
    for path in (harvest_db, import_db):
        if not path.is_file():
            parser.error(f"not found: {path}")
    cutoff = datetime.fromisoformat(args.cutoff)
    if cutoff.tzinfo is None:
        parser.error("--cutoff needs a UTC offset, e.g. 2026-12-04T00:00:00+00:00")

    ledger = AlertLedger(_data_dir() / "alerts.db")
    ledger.open()
    try:
        conn = ledger.conn
        if conn.execute("SELECT count(*) FROM queue").fetchone()[0]:
            print("alerts.db already holds a queue; nothing changed", file=sys.stderr)
            return 1
        conn.execute("ATTACH DATABASE ? AS h", (str(harvest_db.resolve()),))
        conn.execute("ATTACH DATABASE ? AS i", (str(import_db.resolve()),))
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO papers (key, doi, url, title, norm, sender, seen) "
                "SELECT key, doi, url, title, norm, sender, seen FROM h.papers"
            )
            conn.execute(
                "UPDATE papers SET url = NULL WHERE doi IS NULL "
                "AND (url LIKE '%/ls/click%' OR url LIKE '%/wf/click%')"
            )
            conn.execute(
                "INSERT INTO queue (ord, item, mode, status, reason, at, attempts) "
                "SELECT ord, item, mode, status, reason, at, "
                "CASE status WHEN 'pending' THEN 0 ELSE 1 END FROM i.items"
            )
            conn.execute("INSERT OR REPLACE INTO budget SELECT day, calls FROM i.budget")
            # In the same transaction as the queue: a filled queue with no cutoff would make
            # a rerun refuse and the first Gmail run download every old alert in full.
            conn.execute(
                "INSERT INTO meta VALUES ('harvested_through', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (cutoff.isoformat(),),
            )
        conn.execute("DETACH DATABASE h")
        conn.execute("DETACH DATABASE i")
        papers = conn.execute("SELECT count(*) FROM papers").fetchone()[0]
        counts = ledger.counts()
        print(f"papers {papers}; queue {counts.total} (done {counts.done}, "
              f"failed {counts.failed}, pending {counts.pending}); "
              f"harvested through {ledger.harvested_through().isoformat()}")
    finally:
        ledger.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
