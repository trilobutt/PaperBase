import email.message
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from paperbase.core.alert_harvest import AlertHarvestWorker
from paperbase.core.alert_ledger import AlertLedger
from paperbase.core.alert_mail import AlertMailError, Envelope
from paperbase.core.alert_parse import Hit

SCHOLAR = "scholaralerts-noreply@google.com"
OLD = datetime(2026, 1, 1, tzinfo=UTC)
NEW = datetime(2026, 12, 5, tzinfo=UTC)


def _scholar(link: str, title: str) -> email.message.EmailMessage:
    msg = email.message.EmailMessage()
    msg["From"] = SCHOLAR
    msg["Date"] = "Sat, 05 Dec 2026 10:10:55 +0000"
    msg.set_content(f'<h3><a href="{link}">{title}</a></h3>', subtype="html")
    return msg


class FakeMailbox:
    def __init__(self, mail: dict[int, tuple[str, datetime]], fail_at_open: bool = False):
        self.mail = mail
        self.fail_at_open = fail_at_open
        self.binned: list[int] = []
        self.read: list[int] = []
        self.closed = False

    def open(self) -> int:
        if self.fail_at_open:
            raise AlertMailError("Gmail refused the sign-in for me@gmail.com.")
        return len(self.mail)

    def close(self) -> None:
        self.closed = True

    def uid_batches(self, size: int):
        uids = sorted(self.mail)
        for i in range(0, len(uids), size):
            yield uids[i : i + size]

    def envelopes(self, uids: list[int]) -> list[Envelope]:
        return [Envelope(u, self.mail[u][0], self.mail[u][1]) for u in uids]

    def messages(self, uids: list[int]):
        self.read.extend(uids)
        return [(u, _scholar(f"https://example.org/paper/{u}", f"A citing paper number {u}"))
                for u in uids]

    def bin(self, uids: list[int]) -> None:
        self.binned.extend(uids)


def _run(tmp_path: Path, mailbox: FakeMailbox, cutoff: datetime | None = None):
    ledger_path = tmp_path / "alerts.db"
    if cutoff is not None:
        led = AlertLedger(ledger_path)
        led.open()
        led.set_harvested_through(cutoff)
        led.close()
    library = tmp_path / "library.db"
    conn = sqlite3.connect(library)
    conn.execute("CREATE TABLE papers (doi TEXT, title TEXT)")
    conn.close()
    worker = AlertHarvestWorker(ledger_path, library, lambda: mailbox)
    failures: list[str] = []
    worker.failed.connect(failures.append)
    worker.run()
    led = AlertLedger(ledger_path)
    led.open()
    queue = [item for (item,) in led.conn.execute("SELECT item FROM queue ORDER BY ord")]
    led.close()
    return queue, failures


def test_alerts_are_recorded_then_binned_and_other_mail_stays(tmp_path: Path) -> None:
    mailbox = FakeMailbox({
        1: (SCHOLAR, OLD),                     # harvested from another copy: bin unread
        2: (SCHOLAR, NEW),                     # new alert: read, record, bin
        3: ("iczn-list@lists.example.org", NEW),  # not an alert: leave
    })
    queue, failures = _run(tmp_path, mailbox, cutoff=datetime(2026, 12, 4, tzinfo=UTC))
    assert failures == []
    assert mailbox.read == [2]
    assert sorted(mailbox.binned) == [1, 2]
    assert queue == ["https://example.org/paper/2"]
    assert mailbox.closed


def test_a_mailbox_failure_still_queues_what_the_ledger_holds(tmp_path: Path) -> None:
    led = AlertLedger(tmp_path / "alerts.db")
    led.open()
    led.record(Hit("Harvested on an earlier run", None, "10.1/earlier"), SCHOLAR, "2026-12-01")
    led.commit()
    led.close()
    queue, failures = _run(tmp_path, FakeMailbox({}, fail_at_open=True))
    assert failures == ["Gmail refused the sign-in for me@gmail.com."]
    assert queue == ["10.1/earlier"]
