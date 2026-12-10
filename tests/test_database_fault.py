"""A database fault ends an import at once and is never counted as one item's failure.

The alert import once caught "database disk image is malformed" per item and kept going for
two hours: 2,077 items marked failed, each leaving its placed PDF in the library with no row.
"""
import asyncio
import os
import sqlite3
from pathlib import Path

import pytest

from paperbase.core.db import Database
from paperbase.core.importer import INDEX_COMMIT_INTERVAL, ImportWorker
from tests.conftest import make_paper


class _CountingIndexer:
    def __init__(self) -> None:
        self.added = 0
        self.commits = 0

    def add_document(self, _paper, _fulltext: str) -> None:
        self.added += 1

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        pass


def _corrupt_title_index(path: Path) -> None:
    """Overwrite the root page of idx_papers_title with noise, as the real fault did."""
    database = Database(path)
    database.open()
    for i in range(400):
        database.insert_paper(make_paper(title=f"Trilobite number {i}"))
    database.close()  # the last connection checkpoints the WAL into the main file

    conn = sqlite3.connect(str(path))
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    root = conn.execute(
        "SELECT rootpage FROM sqlite_master WHERE name = 'idx_papers_title'"
    ).fetchone()[0]
    conn.close()
    with path.open("r+b") as fh:
        fh.seek((root - 1) * page_size)
        fh.write(os.urandom(page_size))


def test_an_intact_database_passes(db: Database) -> None:
    db.insert_paper(make_paper())
    db.require_intact()


def test_a_damaged_index_fails_the_check(tmp_path: Path) -> None:
    path = tmp_path / "damaged.db"
    _corrupt_title_index(path)
    database = Database(path)
    database.open()
    try:
        with pytest.raises(sqlite3.DatabaseError):
            database.require_intact()
    finally:
        database.close()


def test_an_import_will_not_start_on_a_damaged_database(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "damaged.db"
    _corrupt_title_index(path)
    database = Database(path)
    database.open()
    touched: list[str] = []

    async def fake_import_url(self, url: str, _rl, _client):
        touched.append(url)
        return True, False, False

    monkeypatch.setattr(ImportWorker, "_import_url", fake_import_url)
    worker = ImportWorker(mode="urls", items=["https://example.org/1"], db=database,
                          indexer=_CountingIndexer(), library_root=tmp_path,
                          user_email="a@b.c")
    faults: list[str] = []
    aborts: list[str] = []
    worker.database_failed.connect(faults.append)
    worker.run_failed.connect(aborts.append)
    try:
        worker.run()
    finally:
        database.close()

    assert faults and "integrity check" in faults[0]
    assert aborts == []
    assert touched == []


def test_a_fault_mid_run_stops_everything(db: Database, tmp_path: Path, monkeypatch) -> None:
    fault_at = 5
    started: list[str] = []

    async def fake_import_url(self, url: str, _rl, _client):
        started.append(url)
        await asyncio.sleep(0)
        if len(started) == fault_at:
            raise sqlite3.DatabaseError("database disk image is malformed")
        paper = make_paper(title=url)
        paper.id = self._db.insert_paper(paper)
        self._buffer(paper, "text")
        self.item_finished.emit(url, True, False)
        return True, False, False

    monkeypatch.setattr(ImportWorker, "_import_url", fake_import_url)
    indexer = _CountingIndexer()
    total = INDEX_COMMIT_INTERVAL * 3
    items = [f"https://example.org/{i}" for i in range(total)]
    worker = ImportWorker(mode="urls", items=items, db=db, indexer=indexer,
                          library_root=tmp_path, user_email="a@b.c")
    faults: list[str] = []
    failed: list[tuple[str, str]] = []
    worker.database_failed.connect(faults.append)
    worker.item_failed.connect(lambda label, reason: failed.append((label, reason)))

    worker.run()  # returns: raising out of QThread.run is a qFatal

    assert len(faults) == 1 and "malformed" in faults[0]
    assert failed == []                       # never one item's failure
    assert len(started) < 2 * fault_at        # the queue is not drained
    # Nothing written after the fault: no flush to the index, no state lines.
    assert indexer.added == 0 and indexer.commits == 0
    assert not (tmp_path / "import_state.json").exists()
