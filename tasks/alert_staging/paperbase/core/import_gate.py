"""ImportGate: one ImportWorker at a time across the Import and Citation alerts windows.

Both windows run `ImportWorker`s against the one `Database` and the one `Indexer`, and two
workers flushing into the same Tantivy writer from two threads is not safe. The gate is a
token held by whichever window is running a worker. Main thread only, so it needs no lock.

The Import window has priority: when it wants the gate while the alerts import holds it,
it calls `request_yield`, the alerts import stops its current batch early, releases the
gate, and waits for `released` before taking it back.
"""

from PyQt6.QtCore import QObject, pyqtSignal


class ImportGate(QObject):
    released = pyqtSignal()
    yield_requested = pyqtSignal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._holder: str | None = None

    @property
    def holder(self) -> str | None:
        return self._holder

    def try_acquire(self, owner: str) -> bool:
        if self._holder not in (None, owner):
            return False
        self._holder = owner
        return True

    def release(self, owner: str) -> None:
        if self._holder != owner:
            return
        self._holder = None
        self.released.emit()

    def request_yield(self) -> None:
        self.yield_requested.emit()
