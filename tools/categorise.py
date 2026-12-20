"""Run PaperBase's retroactive categorisation headless, exactly as the Categorise button does.

Takes only the papers in no collection: embeds those the vector store lacks, then assigns
collections, keyword tags and taxa from the taxonomy and taxa files the settings name, at
the settings' threshold. Papers already filed are never touched. It runs the
same CategorizationWorker the Categorisation window starts, configured through the same
configure_categoriser(), so the two cannot drift.

Close the PaperBase window first: both write the same database and vector store.

The vector store's id map is the resume record, so the run can be killed at any point and
started again; it picks up embedding where the last flushed chunk ended, and the assigning
stage re-runs over every still-unfiled paper and is idempotent.

Any uncaught exception, a sqlite3.DatabaseError above all, ends the process at once with
exit code 1, writing nothing more, for the same reason ui/fatal.py ends the window.

Usage:
    py -3.12 tools/categorise.py
"""
import argparse
import logging
import os
import sqlite3
import sys
from pathlib import Path
from types import TracebackType

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Before PyQt6: importing the package pins the System32 C++ runtime, without which torch
# fails to load once Qt has bound its own older msvcp140.dll (see paperbase/__init__.py).
import paperbase  # noqa: F401  # isort: skip
from PyQt6.QtCore import QCoreApplication, QEventLoop  # isort: skip

from paperbase.core.categoriser import (
    CategorizationWorker,
    EmbeddingCategoriser,
    configure_categoriser,
)
from paperbase.core.db import Database
from paperbase.core.vectors import VectorStore
from paperbase.main import _data_dir
from paperbase.ui.settings_dialog import Settings

logger = logging.getLogger("categorise")

# Progress is logged each time a stage passes another tenth of its total.
_PROGRESS_STEPS = 10


def _fatal_hook(
    exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
) -> None:
    """End the process on any exception escaping the worker thread or this one.

    Returning from the hook would let the worker's thread finish normally, and the run
    would exit 0 having stopped part-way.
    """
    if issubclass(exc_type, sqlite3.DatabaseError):
        logger.critical(
            "Database fault; copy paperbase.db and its -wal and -shm files somewhere safe "
            "before opening PaperBase again",
            exc_info=(exc_type, exc, tb),
        )
    else:
        logger.critical("Unhandled exception", exc_info=(exc_type, exc, tb))
    logging.shutdown()
    # os._exit rather than a clean exit: a clean exit runs pending finalisers, which may write.
    os._exit(1)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__.split("\n\n")[0]).parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
            datefmt="%H:%M:%S",
            stream=sys.stdout,
        )
    _app = QCoreApplication.instance() or QCoreApplication([])

    data = _data_dir()
    settings = Settings.load(data / "settings.json")
    if not settings.is_configured():
        logger.error("PaperBase is not configured in %s; run the window once first", data)
        return 2

    categoriser = EmbeddingCategoriser()
    configure_categoriser(categoriser, settings)
    if not categoriser.has_categories:
        logger.error("No taxonomy labels, taxa, or categories configured")
        return 2
    # The window carries on without the model, tagging only; here that would be a full
    # pass over the library that files nothing, so a model that cannot load ends the run.
    # The worker's own load_model() is then a no-op.
    if categoriser.has_embedding_targets:
        logger.info("Loading embedding model %s", EmbeddingCategoriser.MODEL_NAME)
        categoriser.load_model()
        if not categoriser.is_loaded:
            logger.error("Embedding model failed to load: %s", categoriser.load_error)
            return 3

    previous_hook = sys.excepthook
    sys.excepthook = _fatal_hook
    db = Database(data / "paperbase.db")
    db.open()
    store = VectorStore(data / "paper_vectors.f32", model_name=EmbeddingCategoriser.MODEL_NAME)
    store.open()
    try:
        worker = CategorizationWorker(db, categoriser, store)
        stage = ""
        next_mark = 0

        def on_stage(name: str) -> None:
            nonlocal stage, next_mark
            stage, next_mark = name, 0
            logger.info("Stage: %s", name)

        def on_progress(done: int, total: int) -> None:
            nonlocal next_mark
            if total and done * _PROGRESS_STEPS >= next_mark * total:
                logger.info("%s: %d / %d", stage, done, total)
                next_mark = done * _PROGRESS_STEPS // total + 1

        # The worker emits from its own thread; these run queued on this one, in order.
        # The thread's own finished signal ends the loop, since it comes after every other.
        worker.log_message.connect(logger.info)
        worker.stage_changed.connect(on_stage)
        worker.progress.connect(on_progress)
        loop = QEventLoop()
        worker.finished.connect(loop.quit)
        worker.start()
        loop.exec()
        worker.wait()
    finally:
        store.close()
        db.close()
        sys.excepthook = previous_hook
    return 0


if __name__ == "__main__":
    sys.exit(main())
