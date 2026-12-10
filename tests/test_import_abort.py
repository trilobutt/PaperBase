"""A failing index commit must neither kill the process nor fail the rest of the run.

Before this was handled, a commit refused with "Access is denied" escaped the worker: the
other workers then failed every remaining item against the closed HTTP client, and the
exception left QThread.run, which PyQt6 turns into a silent qFatal.
"""
import asyncio
import threading
from pathlib import Path

import httpx
import pytest

from paperbase.core import indexer as indexer_module
from paperbase.core.importer import INDEX_COMMIT_INTERVAL, ImportWorker
from paperbase.core.indexer import Indexer
from tests.conftest import make_paper


class _RefusingIndexer:
    """Every commit fails the way a held meta.json makes tantivy fail."""

    def __init__(self) -> None:
        self.added = 0
        self.rollbacks = 0

    def add_document(self, _paper, _fulltext: str) -> None:
        self.added += 1

    def commit(self) -> None:
        raise ValueError("An IO error occurred: 'Access is denied. (os error 5)'")

    def rollback(self) -> None:
        self.rollbacks += 1


def test_commit_retries_until_the_file_is_released(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(indexer_module, "_COMMIT_RETRY_DELAYS", (0.2, 0.4, 0.8, 1.6))
    ix = Indexer(tmp_path / "index")
    ix.open()
    ix.add_document(make_paper(id=1, title="trilobite one"), "")
    ix.commit()
    ix.add_document(make_paper(id=2, title="trilobite two"), "")

    # Python opens without FILE_SHARE_DELETE, so tantivy cannot rename over the file.
    held = (tmp_path / "index" / "meta.json").open("rb")
    threading.Timer(0.3, held.close).start()
    ix.commit()

    assert ix.document_count() == 2
    ix.close()


def test_refused_commit_aborts_the_run_cleanly(db, tmp_path: Path, monkeypatch) -> None:
    calls_on_closed_client: list[str] = []

    async def fake_import_url(self, url: str, _rl, client: httpx.AsyncClient):
        if client.is_closed:
            calls_on_closed_client.append(url)
        await asyncio.sleep(0)
        paper = make_paper(title=url)
        paper.id = db.insert_paper(paper)
        self._buffer(paper, "text")
        self.item_finished.emit(url, True, False)
        return True, False, False

    monkeypatch.setattr(ImportWorker, "_import_url", fake_import_url)
    refusing = _RefusingIndexer()
    items = [f"https://example.org/{i}" for i in range(INDEX_COMMIT_INTERVAL * 3)]
    worker = ImportWorker(mode="urls", items=items, db=db, indexer=refusing,
                          library_root=tmp_path, user_email="a@b.c")
    failures: list[str] = []
    finished: list[str] = []
    worker.run_failed.connect(failures.append)
    worker.item_finished.connect(lambda label, *_: finished.append(label))

    worker.run()  # must return, not raise: raising out of QThread.run is a qFatal

    assert failures and "Access is denied" in failures[0]
    assert calls_on_closed_client == []
    # The run stops near the first flush rather than draining the queue.
    assert len(finished) < INDEX_COMMIT_INTERVAL * 2
    # Each refused batch is taken back out of the writer: the in-run flush and the final one.
    assert refusing.rollbacks == 2


def test_commit_still_raises_a_lasting_fault(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(indexer_module, "_COMMIT_RETRY_DELAYS", (0.0, 0.0))
    ix = Indexer(tmp_path / "index")
    ix.open()
    ix.add_document(make_paper(id=1), "")
    held = (tmp_path / "index" / "meta.json").open("rb")
    try:
        with pytest.raises(ValueError, match="Access is denied"):
            ix.commit()
    finally:
        held.close()
    ix.rollback()
    ix.close()


def test_one_unencodable_paper_does_not_sink_its_batch(db, tmp_path: Path) -> None:
    ix = Indexer(tmp_path / "index")
    ix.open()
    worker = ImportWorker(mode="urls", items=[], db=db, indexer=ix,
                          library_root=tmp_path, user_email="a@b.c")
    good = make_paper(id=1, title="trilobite")
    bad = make_paper(id=2, title="trilobite", authors=["Ra\udcf3n, J."])  # lone surrogate
    worker._buffer(bad, "")
    worker._buffer(good, "")
    worker._flush_pending()
    assert ix.document_count() == 1
    ix.close()
