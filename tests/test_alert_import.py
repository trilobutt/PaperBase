from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

import pytest
from PyQt6.QtCore import QCoreApplication, QObject, pyqtSignal

from paperbase.core.alert_import import (
    DAILY_UNPAYWALL_BUDGET,
    AlertImportController,
    next_wake,
)
from paperbase.core.alert_ledger import AlertLedger
from paperbase.core.import_gate import ImportGate
from paperbase.ui.settings_dialog import Settings

NOW = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
APP = QCoreApplication.instance() or QCoreApplication([])


class FakeWorker(QObject):
    """Stands in for ImportWorker: settles each item by the script, synchronously."""

    item_finished = pyqtSignal(str, bool, bool)
    item_failed = pyqtSignal(str, str)
    progress = pyqtSignal(int, int, int, int, int, int)
    run_failed = pyqtSignal(str)
    database_failed = pyqtSignal(str)
    finished = pyqtSignal()
    made: ClassVar[list["FakeWorker"]] = []

    def __init__(self, script: dict[str, str], hold: bool, **kwargs) -> None:
        super().__init__()
        self.items: list[str] = kwargs["items"]
        self.limiter = kwargs["rate_limiter"]
        self.script = script
        self.hold = hold
        self.stop_requested = False
        FakeWorker.made.append(self)

    def start(self) -> None:
        if not self.hold:
            self.complete()

    def complete(self) -> None:
        for item in self.items:
            outcome = self.script.get(item, "done")
            self.limiter.unpaywall_calls += 1
            if outcome == "done":
                self.item_finished.emit(item, True, False)
            else:
                self.item_failed.emit(item, outcome)
                if outcome == "rate_limited":
                    break
        self.finished.emit()

    def request_stop(self) -> None:
        self.stop_requested = True

    def fail(self, signal: str, settled: int) -> None:
        """Report the first `settled` items done, then stop on a run or database fault."""
        for item in self.items[:settled]:
            self.item_finished.emit(item, True, False)
        getattr(self, signal).emit("ValueError: An IO error occurred")
        self.finished.emit()

    def request_pause(self) -> None: ...
    def request_resume(self) -> None: ...
    def wait(self, _ms: int) -> bool:
        return not self.hold


@pytest.fixture
def setup(tmp_path: Path):
    FakeWorker.made.clear()
    path = tmp_path / "alerts.db"
    led = AlertLedger(path)
    led.open()
    led.conn.executemany("INSERT INTO queue (item, mode) VALUES (?, ?)",
                         [("10.1/a", "dois"), ("10.1/b", "dois"), ("https://x.org/1", "urls")])
    led.conn.commit()
    led.close()
    return path, ImportGate()


def _controller(path: Path, gate: ImportGate, script=None, hold=False):
    ctl = AlertImportController(
        path, db=None, indexer=None, settings=Settings(), gate=gate,  # type: ignore[arg-type]
        worker_factory=lambda **kw: FakeWorker(script or {}, hold, **kw),
        clock=lambda: NOW,
    )
    states: list[str] = []
    ctl.state_changed.connect(states.append)
    return ctl, states


def _settle_events() -> None:
    for _ in range(20):
        QCoreApplication.processEvents()


def _statuses(path: Path) -> dict[str, tuple[str, str | None]]:
    led = AlertLedger(path)
    led.open()
    rows = {i: (s, r) for i, s, r in led.conn.execute("SELECT item, status, reason FROM queue")}
    led.close()
    return rows


def test_works_through_the_queue_one_mode_per_batch(setup) -> None:
    path, gate = setup
    ctl, states = _controller(path, gate, script={"10.1/b": "no_oa_pdf"})
    ctl.start()
    _settle_events()
    assert [w.items for w in FakeWorker.made] == [["10.1/a", "10.1/b"], ["https://x.org/1"]]
    assert _statuses(path) == {"10.1/a": ("done", None), "10.1/b": ("failed", "no_oa_pdf"),
                               "https://x.org/1": ("done", None)}
    assert states[-1] == "Finished: nothing left to import"
    assert gate.holder is None and not ctl.is_running()


def test_a_refusal_leaves_the_item_pending_and_sleeps(setup) -> None:
    path, gate = setup
    ctl, states = _controller(path, gate, script={"10.1/b": "rate_limited"})
    ctl.start()
    _settle_events()
    assert _statuses(path)["10.1/b"] == ("pending", None)
    assert states[-1].startswith("Sleeping on Unpaywall's daily limit until ")
    assert len(FakeWorker.made) == 1
    ctl.stop()
    assert states[-1] == "Stopped"


def test_a_spent_budget_starts_no_batch(setup) -> None:
    path, gate = setup
    led = AlertLedger(path)
    led.open()
    led.spend_day(NOW.date().isoformat(), DAILY_UNPAYWALL_BUDGET)
    led.close()
    ctl, states = _controller(path, gate)
    ctl.start()
    assert FakeWorker.made == []
    assert states[-1].startswith("Sleeping")
    ctl.stop()


def test_waits_for_the_import_window_and_yields_to_it(setup) -> None:
    path, gate = setup
    assert gate.try_acquire("manual")
    ctl, states = _controller(path, gate, hold=True)
    ctl.start()
    assert states[-1] == "Waiting for the Import window to finish"
    gate.release("manual")
    assert gate.holder == "alerts" and len(FakeWorker.made) == 1
    gate.request_yield()
    assert FakeWorker.made[0].stop_requested
    ctl.stop()
    FakeWorker.made[0].complete()
    _settle_events()
    assert gate.holder is None and states[-1] == "Stopped"


def test_wakes_just_after_utc_midnight() -> None:
    assert next_wake(NOW) == datetime(2026, 12, 6, 0, 5, tzinfo=UTC)


def test_resume_during_the_budget_sleep_says_it_is_still_asleep(setup) -> None:
    path, gate = setup
    led = AlertLedger(path)
    led.open()
    led.spend_day(NOW.date().isoformat(), DAILY_UNPAYWALL_BUDGET)
    led.close()
    ctl, states = _controller(path, gate)
    ctl.start()
    sleeping = states[-1]
    ctl.pause()
    assert states[-1] == "Paused"
    ctl.resume()
    assert states[-1] == sleeping and sleeping.startswith("Sleeping")
    ctl.stop()


@pytest.mark.parametrize("signal", ["run_failed", "database_failed"])
def test_a_failed_batch_settles_nothing_and_halts(setup, signal: str) -> None:
    path, gate = setup
    ctl, states = _controller(path, gate, hold=True)
    faults: list[str] = []
    ctl.database_failed.connect(faults.append)
    ctl.start()
    FakeWorker.made[0].fail(signal, settled=1)
    _settle_events()
    # The item reported done before the fault may not be durable: it stays pending.
    assert {s for s, _ in _statuses(path).values()} == {"pending"}
    assert states[-1] == "Halted: the import batch failed; see the log"
    assert len(FakeWorker.made) == 1 and gate.holder is None and not ctl.is_running()
    assert faults == (["ValueError: An IO error occurred"] if signal == "database_failed" else [])


def test_a_batch_outliving_shutdown_settles_nothing(setup) -> None:
    path, gate = setup
    ctl, states = _controller(path, gate, hold=True)
    ctl.start()
    ctl.shutdown(timeout_ms=1)   # the held worker never finishes in time
    assert states[-1] == "Stopped" and not ctl.is_running()
    FakeWorker.made[0].complete()   # ends after the ledger closed: no settle, no crash
    _settle_events()
    assert {s for s, _ in _statuses(path).values()} == {"pending"}
