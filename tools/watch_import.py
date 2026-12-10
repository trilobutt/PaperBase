"""Live progress view for tools/import_alerts.py, refreshed every 30 seconds.

Reads alert_harvest/import.db read-only and the tail of alert_harvest/import.log, and
says plainly when the import has finished, is sleeping on the Unpaywall budget, or has
stopped. Safe to close and reopen at any time; it never touches the import itself.

Usage:
    py -3.12 tools/watch_import.py [--harvest alert_harvest]
"""
import argparse
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

REFRESH_SECONDS = 30
RATE_WINDOW = timedelta(hours=6)  # recent throughput the time-left estimate is based on
STALL_SECONDS = 15 * 60    # no log line for this long while "running" means it died
BAR_WIDTH = 40


def counts(db: Path) -> tuple[dict[tuple[str, str], int], int]:
    """Items per (mode, status), and how many were settled within RATE_WINDOW."""
    since = (datetime.now(UTC) - RATE_WINDOW).isoformat(timespec="seconds")
    conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        rows = conn.execute("SELECT mode, status, count(*) FROM items GROUP BY 1, 2")
        by_status = {(mode, status): n for mode, status, n in rows}
        recent = conn.execute("SELECT count(*) FROM items WHERE at >= ?", (since,)).fetchone()
        return by_status, recent[0]
    finally:
        conn.close()


def last_event(log: Path) -> tuple[str, float]:
    """The last line the import itself wrote, and the log's age in seconds."""
    with log.open("rb") as fh:
        fh.seek(max(log.stat().st_size - 20_000, 0))
        lines = fh.read().decode("utf-8", "replace").splitlines()
    own = [line for line in lines if " import_alerts: " in line]
    return (own[-1] if own else ""), time.time() - log.stat().st_mtime


def state_of(event: str, age: float) -> tuple[str, bool]:
    """A one-line state, and whether the import is over for good."""
    if "Nothing left to import" in event:
        return "FINISHED", True
    if "Stopped on request" in event:
        return "STOPPED (STOP file). Restart: py -3.12 tools/import_alerts.py", False
    if "settled no items" in event:
        return "HALTED on an error: see alert_harvest/import.log", False
    if "sleeping until" in event:
        return "Unpaywall refused service; sleeping until " + event.split("until ")[-1], False
    if age > STALL_SECONDS:
        return f"NOT RUNNING? No log line for {age / 60:.0f} min", False
    return "Running", False


def bar(fraction: float) -> str:
    filled = round(fraction * BAR_WIDTH)
    return "[" + "#" * filled + "-" * (BAR_WIDTH - filled) + f"] {fraction:6.1%}"


def render(c: dict[tuple[str, str], int], recent: int, event: str, state: str) -> str:
    out = [f"PaperBase alert import    {datetime.now():%Y-%m-%d %H:%M:%S}", ""]
    total_all = sum(c.values())
    pending_all = sum(n for (_, s), n in c.items() if s == "pending")
    for mode, label in (("dois", "DOIs"), ("urls", "URLs")):
        done, failed, pending = (c.get((mode, s), 0) for s in ("done", "failed", "pending"))
        total = done + failed + pending
        if total:
            out.append(f"{label:5} {bar((done + failed) / total)}  "
                       f"{done + failed:,} of {total:,}")
            out.append(f"      added or already held {done:,}   failed {failed:,}   "
                       f"left {pending:,}")
    out += ["", f"All   {bar((total_all - pending_all) / max(total_all, 1))}"]
    if pending_all and recent:
        per_hour = recent / (RATE_WINDOW.total_seconds() / 3600)
        out.append(f"      about {pending_all / per_hour:.0f} hours left at "
                   f"{per_hour:,.0f} items an hour (last {RATE_WINDOW.seconds // 3600} h)")
    out += ["", f"State: {state}"]
    if event:
        out.append("Last:  " + event.split(" import_alerts: ", 1)[-1][:150])
    out += ["", "Stop after the current batch: create alert_harvest\\STOP"]
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description="Live progress of the alert import.")
    parser.add_argument("--harvest", type=Path, default=Path("alert_harvest"))
    harvest: Path = parser.parse_args().harvest.resolve()
    db, log = harvest / "import.db", harvest / "import.log"
    if not db.exists() or not log.exists():
        print(f"No import has run in {harvest} yet")
        return 1
    sys.stdout.reconfigure(encoding="utf-8")  # pyright: ignore[reportAttributeAccessIssue]
    while True:
        try:
            c, recent = counts(db)
            event, age = last_event(log)
        except sqlite3.OperationalError as e:  # the import holds a write lock briefly
            print(f"(retrying: {e})")
            time.sleep(5)
            continue
        state, over = state_of(event, age)
        # Clear and redraw in place; pwsh leaves VT sequences enabled for its children.
        print("\x1b[2J\x1b[H" + render(c, recent, event, state), flush=True)
        if over:
            print("\a\nThe import has finished. Open PaperBase to see the new papers.")
            return 0
        time.sleep(REFRESH_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
