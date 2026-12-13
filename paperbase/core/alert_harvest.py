"""AlertHarvestWorker: read the alerts label, record every citing paper, bin the mail.

Per batch of UIDs: fetch sender and received time from the headers alone; leave anything
that is not a known alert sender where it is; bin, unread, alerts received before the
ledger's `harvested_through`; read the rest in full, record their papers, commit, and only
then bin them. The commit comes first, so a crash costs a re-read, never a lost paper.
After the mailbox, click-tracking links are followed and new papers are queued.
"""

import imaplib
import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from paperbase.core.alert_ledger import AlertLedger
from paperbase.core.alert_mail import AlertMailbox, AlertMailError
from paperbase.core.alert_parse import is_alert_sender, parse_message, sent_date

logger = logging.getLogger(__name__)

HEADER_BATCH = 500   # UIDs per header fetch and per MOVE
BODY_BATCH = 50      # whole messages per fetch


class AlertHarvestWorker(QThread):
    progress    = pyqtSignal(int, int, int, int)  # read, total, papers, binned
    log_message = pyqtSignal(str)
    failed      = pyqtSignal(str)                 # a reason worded for the user

    def __init__(
        self,
        ledger_path: Path,
        library_db: Path,
        mailbox_factory: Callable[[], AlertMailbox],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._ledger_path = ledger_path
        self._library_db = library_db
        self._mailbox_factory = mailbox_factory
        self._stop_requested = False

    def request_stop(self) -> None:
        self._stop_requested = True

    def run(self) -> None:
        # A sqlite3.DatabaseError is never caught here: it leaves run() for
        # DatabaseFault's excepthook, which ends the application (see ui/fatal.py).
        ledger = AlertLedger(self._ledger_path)
        ledger.open()
        try:
            try:
                self._harvest(ledger)
            except AlertMailError as e:
                self.failed.emit(str(e))
            except (imaplib.IMAP4.error, OSError) as e:
                logger.warning("Gmail connection failed: %s", e)
                self.failed.emit(f"The connection to Gmail failed: {e}")
            except sqlite3.DatabaseError:
                raise
            except Exception:
                # Never let an exception escape QThread.run: PyQt6 turns it into qFatal.
                logger.exception("Alert harvest failed")
                self.failed.emit("The mail check stopped on an unexpected error; see the log.")
            # Whatever the mailbox did, papers already recorded get followed and queued.
            self._follow_and_queue(ledger)
        finally:
            ledger.close()

    def _follow_and_queue(self, ledger: AlertLedger) -> None:
        try:
            resolved = ledger.resolve_redirects(should_stop=lambda: self._stop_requested)
            if resolved:
                self.log_message.emit(f"Followed {resolved:,} tracking links to their papers.")
            queued = ledger.enqueue_new(self._library_db)
            self.log_message.emit(f"Queued {queued:,} new papers for import.")
        except sqlite3.DatabaseError:
            raise
        except Exception:
            logger.exception("Queueing harvested papers failed")
            self.failed.emit("Queueing the harvested papers failed; see the log.")

    def _harvest(self, ledger: AlertLedger) -> None:
        mailbox = self._mailbox_factory()
        try:
            total = mailbox.open()
            self.log_message.emit(f"{total:,} emails in the label.")
            cutoff = ledger.harvested_through()
            read = papers = binned = unparsed = 0
            self.progress.emit(read, total, papers, binned)
            for uids in mailbox.uid_batches(HEADER_BATCH):
                if self._stop_requested:
                    self.log_message.emit("Mail check stopped.")
                    return
                to_bin: list[int] = []
                to_read: list[int] = []
                for env in mailbox.envelopes(uids):
                    if not is_alert_sender(env.sender):
                        continue
                    if cutoff is not None and env.received < cutoff:
                        to_bin.append(env.uid)
                    else:
                        to_read.append(env.uid)
                for start in range(0, len(to_read), BODY_BATCH):
                    for uid, msg in mailbox.messages(to_read[start : start + BODY_BATCH]):
                        try:
                            sender, hits = parse_message(msg)
                            seen = sent_date(msg)
                        except Exception:
                            # One malformed email must not stop every run at the same
                            # batch: it stays in the label, unbinned, and is logged.
                            logger.exception("Could not parse alert UID %d; left in place", uid)
                            unparsed += 1
                            continue
                        if hits is None:
                            continue
                        for hit in hits:
                            ledger.record(hit, sender, seen)
                        papers += len(hits)
                        to_bin.append(uid)
                ledger.commit()
                if to_bin:
                    mailbox.bin(to_bin)
                    binned += len(to_bin)
                read += len(uids)
                self.progress.emit(read, total, papers, binned)
            self.log_message.emit(
                f"Read {read:,} emails: {papers:,} papers listed, {binned:,} emails binned."
            )
            if unparsed:
                self.log_message.emit(
                    f"{unparsed:,} alerts could not be read and were left in the label."
                )
        finally:
            mailbox.close()
