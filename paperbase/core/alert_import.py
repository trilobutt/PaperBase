"""AlertImportController: works through the alert queue one ImportWorker batch at a time.

Main-thread and event-driven: each batch is an ordinary `ImportWorker`, started exactly as
the Import window starts one, and its outcome is written to the ledger when it finishes.
Unpaywall asks callers to stay under 100,000 calls a day; every item costs at most one,
so each batch is sized to the calls left in today's (UTC) budget, and the controller sleeps
to just after the next UTC midnight once it is spent or Unpaywall answers 429. The budget
stops short of the limit to leave room for imports run from the Import window.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QCoreApplication, QObject, QTimer, pyqtSignal

from paperbase.core.alert_ledger import AlertLedger
from paperbase.core.categoriser import EmbeddingCategoriser
from paperbase.core.db import Database
from paperbase.core.import_gate import ImportGate
from paperbase.core.importer import ImportWorker
from paperbase.core.indexer import Indexer
from paperbase.core.metadata import RateLimiter
from paperbase.core.vectors import VectorStore

if TYPE_CHECKING:  # core must not import ui at run time
    from paperbase.ui.settings_dialog import Settings

logger = logging.getLogger(__name__)

DAILY_UNPAYWALL_BUDGET = 90_000
CHUNK_SIZE = 500
RETRY_AFTER = timedelta(days=90)
MAX_ATTEMPTS = 4
WAKE_AFTER_MIDNIGHT = timedelta(minutes=5)
GATE_OWNER = "alerts"


def _now() -> datetime:
    return datetime.now(UTC)


def next_wake(now: datetime) -> datetime:
    """Just after the next UTC midnight, when a new day's budget starts."""
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)
    return midnight + WAKE_AFTER_MIDNIGHT


class AlertImportController(QObject):
    counts_changed = pyqtSignal(object)      # QueueCounts
    batch_progress = pyqtSignal(int, int)    # done, total within the current batch
    state_changed  = pyqtSignal(str)         # one line for the window's state label
    log_message    = pyqtSignal(str)
    database_failed = pyqtSignal(str)        # forwarded from the worker; fatal to the app
    finished       = pyqtSignal()

    def __init__(
        self,
        ledger_path: Path,
        db: Database,
        indexer: Indexer,
        settings: "Settings",
        gate: ImportGate,
        categoriser: EmbeddingCategoriser | None = None,
        vector_store: VectorStore | None = None,
        worker_factory: Callable[..., ImportWorker] = ImportWorker,
        clock: Callable[[], datetime] = _now,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._ledger = AlertLedger(ledger_path)
        self._db = db
        self._indexer = indexer
        self._settings = settings
        self._gate = gate
        self._categoriser = categoriser
        self._vector_store = vector_store
        self._worker_factory = worker_factory
        self._clock = clock
        self._worker: ImportWorker | None = None
        self._limiter: RateLimiter | None = None
        self._results: dict[str, tuple[str, str]] = {}
        self._refused = False
        self._batch_fault: str | None = None   # run_failed or database_failed this batch
        self._sleep_state = ""
        self._running = False
        self._paused = False
        self._stopping = False
        self._yielding = False
        self._waiting_for_gate = False
        self._wake_timer = QTimer(self)
        self._wake_timer.setSingleShot(True)
        self._wake_timer.timeout.connect(self._next)
        gate.released.connect(self._on_gate_released)
        gate.yield_requested.connect(self._on_yield_requested)

    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._paused = self._stopping = self._waiting_for_gate = False
        self._ledger.open()
        before = (self._clock() - RETRY_AFTER).isoformat(timespec="seconds")
        retried = self._ledger.retry_due(before, MAX_ATTEMPTS)
        if retried:
            self.log_message.emit(
                f"Trying {retried:,} papers again that failed more than 90 days ago."
            )
        self.counts_changed.emit(self._ledger.counts())
        self._next()

    def pause(self) -> None:
        if not self._running or self._paused:
            return
        self._paused = True
        if self._worker is not None:
            self._worker.request_pause()
        self.state_changed.emit("Paused")

    def resume(self) -> None:
        if not self._running or not self._paused:
            return
        self._paused = False
        if self._worker is not None:
            self._worker.request_resume()
            self.state_changed.emit("Importing")
        elif self._wake_timer.isActive():
            # Still asleep on the day's budget: say so again, since pause() replaced it.
            self.state_changed.emit(self._sleep_state)
        else:
            self._next()

    def stop(self) -> None:
        if not self._running:
            return
        self._stopping = True
        self._wake_timer.stop()
        if self._worker is not None:
            self._worker.request_stop()
            self.state_changed.emit("Stopping after the papers in hand")
        else:
            self._finish("Stopped")

    def shutdown(self, timeout_ms: int = 90_000) -> None:
        """For application exit: stop, wait for the batch to flush, record what settled."""
        if not self._running:
            return
        self.stop()
        if self._worker is not None:
            if not self._worker.wait(timeout_ms):
                # _finish closes the ledger below; _on_batch_done, should the worker end
                # later, finds the run over and settles nothing, so the batch stays pending.
                logger.warning("Alert import batch still running after %d ms at exit",
                               timeout_ms)
            # Deliver the worker's queued signals, including finished, so the batch's
            # outcomes reach the ledger before it closes.
            QCoreApplication.sendPostedEvents()
        if self._running:
            self._finish("Stopped")

    # ------------------------------------------------------------------

    def _next(self) -> None:
        if not self._running:
            return
        if self._stopping:
            self._finish("Stopped")
            return
        if self._paused:
            self.state_changed.emit("Paused")
            return
        now = self._clock()
        left = self._ledger.calls_left(now.date().isoformat(), DAILY_UNPAYWALL_BUDGET)
        if left <= 0:
            wake = next_wake(now)
            self._wake_timer.start(max(int((wake - now).total_seconds() * 1000), 1000))
            self._sleep_state = (
                "Sleeping on Unpaywall's daily limit until "
                f"{wake.astimezone().strftime('%H:%M')}"
            )
            self.state_changed.emit(self._sleep_state)
            return
        mode, items = self._ledger.next_chunk(min(CHUNK_SIZE, left))
        if not items:
            self._finish("Finished: nothing left to import")
            return
        if not self._gate.try_acquire(GATE_OWNER):
            self._waiting_for_gate = True
            self.state_changed.emit("Waiting for the Import window to finish")
            return
        self._waiting_for_gate = False
        self._start_batch(mode, items)

    def _start_batch(self, mode: str, items: list[str]) -> None:
        settings = self._settings
        self._results = {}
        self._refused = False
        self._batch_fault = None
        self._yielding = False
        self._limiter = RateLimiter()
        worker = self._worker_factory(
            mode=mode,
            items=items,
            db=self._db,
            indexer=self._indexer,
            library_root=Path(settings.library_root),
            user_email=settings.user_email,
            folder_pattern=settings.folder_pattern,
            secondary_dest=Path(settings.secondary_dest) if settings.secondary_dest else None,
            categoriser=self._categoriser if settings.auto_categorise else None,
            vector_store=self._vector_store,
            rate_limiter=self._limiter,
        )
        worker.item_finished.connect(self._on_item_finished)
        worker.item_failed.connect(self._on_item_failed)
        worker.progress.connect(self._on_worker_progress)
        worker.run_failed.connect(self._on_run_failed)
        worker.database_failed.connect(self._on_database_failed)
        # The thread's own finished, not finished_all, which an exception escaping the
        # worker would never send.
        worker.finished.connect(self._on_batch_done)
        self._worker = worker
        self.state_changed.emit("Importing")
        worker.start()

    def _on_item_finished(self, label: str, _success: bool, _review: bool) -> None:
        self._results[label] = ("done", "")

    def _on_item_failed(self, label: str, reason: str) -> None:
        if reason == "rate_limited":
            # Unpaywall refused service: the item stays pending, and the day is over.
            self._refused = True
            if self._worker is not None:
                self._worker.request_stop()
            return
        self._results[label] = ("failed", reason)

    def _on_worker_progress(
        self, done: int, total: int, _ok: int, _review: int, _failed: int, _dupes: int
    ) -> None:
        self.batch_progress.emit(done, total)

    def _on_run_failed(self, reason: str) -> None:
        self._batch_fault = reason
        self.log_message.emit(f"The import batch stopped on an error: {reason}")

    def _on_database_failed(self, reason: str) -> None:
        self._batch_fault = reason
        self.database_failed.emit(reason)

    def _on_batch_done(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.deleteLater()
        if not self._running:
            # shutdown() gave up waiting and closed the ledger: nothing is settled, so
            # the batch's items stay pending for the next run.
            return
        if self._batch_fault is not None:
            # The worker stopped part-way (a failed index commit, or a database fault),
            # so what it reported may not be durable. Settle nothing and stop: the items
            # stay pending, and any that did land are found as duplicates next run.
            self._gate.release(GATE_OWNER)
            self._finish("Halted: the import batch failed; see the log")
            return
        now = self._clock()
        day = now.date().isoformat()
        calls = self._limiter.unpaywall_calls if self._limiter else 0
        self._ledger.settle(self._results, day, calls, now.isoformat(timespec="seconds"))
        if self._refused:
            self._ledger.spend_day(day, DAILY_UNPAYWALL_BUDGET)
            self.log_message.emit("Unpaywall refused further requests today.")
        self._gate.release(GATE_OWNER)
        counts = self._ledger.counts()
        self.counts_changed.emit(counts)
        done = sum(1 for status, _ in self._results.values() if status == "done")
        self.log_message.emit(
            f"Batch of {len(self._results):,}: {done:,} added or already held, "
            f"{len(self._results) - done:,} failed; {counts.pending:,} left."
        )
        if not self._results and not (self._refused or self._stopping or self._yielding):
            # Nothing settled and nothing refused: the same batch would come back forever.
            self._finish("Halted: a batch settled no papers; see the log")
            return
        QTimer.singleShot(0, self._next)

    def _on_gate_released(self) -> None:
        if self._running and self._waiting_for_gate and self._worker is None:
            self._next()

    def _on_yield_requested(self) -> None:
        if self._worker is not None:
            self._yielding = True
            self._worker.request_stop()
            self.state_changed.emit("Pausing for the Import window")

    def _finish(self, state: str) -> None:
        self._wake_timer.stop()
        self._running = False
        self._waiting_for_gate = False
        self.state_changed.emit(state)
        self._ledger.close()
        self.finished.emit()
