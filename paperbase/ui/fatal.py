"""Any SQLite error ends the application.

A database that has raised is not written to again by this process. The alert import that
caught "database disk image is malformed" per item kept going for two hours, failed 2,077
items, and left each one's PDF in the library with no row. DatabaseFault takes the error from
wherever it surfaces (an uncaught exception on any thread, a coroutine on the qasync loop, an
ImportWorker's database_failed signal), says so, and exits without running any more Python.
"""
import asyncio
import logging
import os
import sqlite3
import sys
from pathlib import Path
from types import TracebackType
from typing import Any

from PyQt6.QtCore import QObject, pyqtSignal, qFatal
from PyQt6.QtWidgets import QMessageBox

logger = logging.getLogger(__name__)


class DatabaseFault(QObject):
    """Built on the main thread; fail() may be called from any thread."""

    _raised = pyqtSignal(str)

    def __init__(self, db_path: Path) -> None:
        super().__init__()
        self._db_path = db_path
        self._ending = False
        # AutoConnection: direct when fail() runs on the main thread, queued from a worker,
        # so the message box is always built on the thread that owns the widgets.
        self._raised.connect(self._end)

    def fail(self, reason: str) -> None:
        self._raised.emit(reason)

    def install(self) -> None:
        """Route every uncaught sqlite3.DatabaseError, from any thread or slot, to fail()."""
        sys.excepthook = self._excepthook

    def watch(self, loop: asyncio.AbstractEventLoop) -> None:
        """Route a sqlite3.DatabaseError leaving a coroutine to fail()."""
        loop.set_exception_handler(self._loop_handler)

    def _excepthook(
        self,
        exc_type: type[BaseException],
        exc: BaseException,
        tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, sqlite3.DatabaseError):
            logger.critical("Database fault", exc_info=(exc_type, exc, tb))
            self.fail(f"{exc_type.__name__}: {exc}")
            return
        # PyQt6 aborts on an unhandled exception only while sys.excepthook is the default;
        # replacing the hook would otherwise leave every other exception printed and ignored.
        sys.__excepthook__(exc_type, exc, tb)
        qFatal("Unhandled Python exception")

    def _loop_handler(
        self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        exc = context.get("exception")
        if isinstance(exc, sqlite3.DatabaseError):
            logger.critical("Database fault in %s", context.get("message", "a coroutine"),
                            exc_info=exc)
            self.fail(f"{type(exc).__name__}: {exc}")
            return
        loop.default_exception_handler(context)

    def _end(self, reason: str) -> None:
        # A second fault queued while the box is open would otherwise open a second box.
        if self._ending:
            return
        self._ending = True
        folder = self._db_path.parent
        QMessageBox.critical(
            None,
            "Library database error",
            f"PaperBase stopped because the library database reported an error, and has "
            f"to close so nothing more is written to it.\n\n{reason}\n\n"
            f"Before reopening PaperBase, copy {self._db_path.name} and any "
            f"{self._db_path.name}-wal and -shm files beside it in\n{folder}\n"
            f"somewhere safe.",
        )
        logging.shutdown()
        # os._exit rather than a clean quit: a clean quit runs every pending slot and
        # finaliser, and any of them may write.
        os._exit(1)
