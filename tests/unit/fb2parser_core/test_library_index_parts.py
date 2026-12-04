"""Индекс библиотеки пишется порциями и показывает прогресс (2026-12-04).

Первое построение на основном сервере шло ~6 часов (docs/text-duplicates-design.md,
«Открытое»). refresh() копил всё в памяти и писал одной транзакцией в конце:
перезапуск служб или сбой терял всё прочитанное, а порция во «Входящих»
часами показывала одну и ту же строку. Теперь — порции по
INDEX_CHUNK_BOOKS книг (или раз в INDEX_CHUNK_SECONDS), прочитанное до сбоя
сохраняется, следующий запуск продолжает с того же места; прогресс идёт в
статус задачи «Входящих» строкой index_progress_text.
"""
import pytest

from fb2parser_core import library_memory
from fb2parser_core.autosync_service import _index_progress
from fb2parser_core.library_memory import LibraryMemory, index_progress_text

_FB2 = """<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">
<description><title-info><genre>sf</genre>
<author><first-name>Иван</first-name><last-name>Иванов</last-name></author>
<book-title>Книга {n}</book-title></title-info></description>
<body><section>{paras}</section></body>
</FictionBook>
"""


def _library(root, n):
    for i in range(n):
        path = root / "Фантастика" / "Иванов Иван" / f"Книга {i}.fb2"
        path.parent.mkdir(parents=True, exist_ok=True)
        paras = "".join(f"<p>Книга {i}, абзац {k}: длинный текст, который идёт в отпечаток книги.</p>"
                        for k in range(30))
        path.write_text(_FB2.format(n=i, paras=paras), encoding="utf-8")


def _indexed(memory):
    with memory._connect() as conn:
        return (conn.execute("SELECT COUNT(*) FROM books").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM prints").fetchone()[0])


def test_interrupted_build_keeps_read_books_and_resumes(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    _library(lib, 7)
    memory = LibraryMemory(tmp_path / "mem.db")
    monkeypatch.setattr(library_memory, "INDEX_CHUNK_BOOKS", 2)
    real = library_memory.read_many
    written = []
    real_write = memory._write_index
    monkeypatch.setattr(memory, "_write_index", lambda rows, *a: written.append(len(rows)) or real_write(rows, *a))

    def crash_after_five(root, rels):
        for i, item in enumerate(real(root, rels)):
            if i == 5:
                raise RuntimeError("службу перезапустили")
            yield item

    monkeypatch.setattr(library_memory, "read_many", crash_after_five)
    with pytest.raises(RuntimeError):
        memory.refresh(lib)
    assert written == [2, 2, 1]                 # две порции по ходу и прочитанное до сбоя
    assert _indexed(memory) == (5, 5)

    monkeypatch.setattr(library_memory, "read_many", real)
    assert memory.refresh(lib) == {"total": 7, "updated": 2, "removed": 0, "pending": 0}
    assert _indexed(memory) == (7, 7)
    assert memory.refresh(lib)["updated"] == 0


def test_refresh_reports_progress(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    _library(lib, 5)
    monkeypatch.setattr(library_memory, "PROGRESS_BOOKS", 2)
    calls = []
    LibraryMemory(tmp_path / "mem.db").refresh(lib, progress=lambda done, total: calls.append((done, total)))
    assert calls == [(0, 5), (2, 5), (4, 5), (5, 5)]


def test_progress_text_warns_on_long_build():
    assert index_progress_text(9000, 23362) == (
        "Индекс библиотеки: 9 000 из 23 362 — читается вся библиотека, первое построение может занять часы")
    assert index_progress_text(23362, 23362) == "Индекс библиотеки: 23 362 из 23 362"
    assert index_progress_text(40, 120) == "Индекс библиотеки: 40 из 120"


def test_inbox_status_gets_index_progress(tmp_path):
    """Решение порции во «Входящих» и автосинхронизация передают прогресс
    индекса в статус задачи (раньше refresh() вызывался без него)."""
    lib = tmp_path / "lib"
    _library(lib, 3)
    said = []
    LibraryMemory(tmp_path / "mem.db").refresh(lib, progress=_index_progress(said.append))
    assert said[0] == "Индекс библиотеки: 0 из 3" and said[-1] == "Индекс библиотеки: 3 из 3"
    assert _index_progress(None) is None
