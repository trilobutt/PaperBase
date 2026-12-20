"""tools/categorise.py: a headless run embeds, files and resumes like the Categorise button."""

import json
from pathlib import Path

import pytest
from PyQt6.QtCore import QCoreApplication

from paperbase.core import categoriser
from paperbase.core.db import Database
from paperbase.core.vectors import VectorStore
from tests.conftest import make_paper
from tests.test_categoriser import ABSTRACT_TEXT, FakeModel
from tools.categorise import main

APP = QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch) -> Path:
    data = tmp_path / "data"
    library = tmp_path / "library"
    data.mkdir()
    library.mkdir()
    (library / "taxonomy.txt").write_text(
        "Palaeontology: fossils and the history of life\n"
        "Palaeontology > Taphonomy: how organisms decay and fossilise\n",
        encoding="utf-8",
    )
    (data / "settings.json").write_text(
        json.dumps({
            "version": 2,
            "library_root": str(library),
            "user_email": "test@example.com",
            # Below every cosine the fake model can give, so every paper gets a label.
            "category_threshold": -1.0,
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("PAPERBASE_DATA_DIR", str(data))
    return data


@pytest.fixture
def fake_model(monkeypatch) -> FakeModel:
    model = FakeModel()
    monkeypatch.setattr(categoriser, "_load_sentence_transformer", lambda name: model)
    return model


def _seed(data: Path, count: int) -> list[int]:
    db = Database(data / "paperbase.db")
    db.open()
    try:
        return [
            db.insert_paper(make_paper(title=f"Paper {i}", abstract=ABSTRACT_TEXT))
            for i in range(count)
        ]
    finally:
        db.close()


def test_run_embeds_and_files_every_paper(data_dir: Path, fake_model: FakeModel) -> None:
    ids = _seed(data_dir, 12)

    assert main([]) == 0

    store = VectorStore(data_dir / "paper_vectors.f32",
                        model_name=categoriser.EmbeddingCategoriser.MODEL_NAME)
    store.open()
    try:
        assert all(store.has(pid) for pid in ids)
    finally:
        store.close()
    db = Database(data_dir / "paperbase.db")
    db.open()
    try:
        names = {c.id: c.name for c in db.get_collections()}
        for paper in db.get_papers_by_ids(ids):
            assert paper.collection_ids, f"paper {paper.id} was left unfiled"
            assert {names[c] for c in paper.collection_ids} <= {"Palaeontology", "Taphonomy"}
    finally:
        db.close()


def test_second_run_embeds_nothing(data_dir: Path, fake_model: FakeModel) -> None:
    _seed(data_dir, 5)
    assert main([]) == 0
    calls_after_first = len(fake_model.calls)

    assert main([]) == 0

    # Only the label matrix is encoded again on load; no paper text is.
    second_run = fake_model.calls[calls_after_first:]
    assert sum(second_run) <= 2


def test_unconfigured_settings_refuse(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PAPERBASE_DATA_DIR", str(tmp_path))
    assert main([]) == 2


def test_model_load_failure_ends_the_run(data_dir: Path, monkeypatch) -> None:
    def _raise_os_error(name):
        raise OSError("[WinError 1114] DLL initialisation failed")

    monkeypatch.setattr(categoriser, "_load_sentence_transformer", _raise_os_error)
    _seed(data_dir, 3)
    assert main([]) == 3
    assert not (data_dir / "paper_vectors.json").exists()
