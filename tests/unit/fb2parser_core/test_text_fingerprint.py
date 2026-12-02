"""Отпечаток текста и индекс библиотеки для дублей по тексту
(docs/text-duplicates-design.md)."""
import os

import pytest

from fb2parser_core import library_memory, text_fingerprint
from fb2parser_core.library_memory import LibraryMemory
from fb2parser_core.text_fingerprint import (
    KIND_INSIDE,
    KIND_OVERLAP,
    KIND_SAME,
    classify,
    text_print,
)


def _fb2(paras, title="Книга"):
    body = "".join(f"<p>{p}</p>" for p in paras)
    return (f'<?xml version="1.0" encoding="utf-8"?><FictionBook><description><title-info>'
            f'<book-title>{title}</book-title></title-info></description><body>{body}</body>'
            f'<binary id="c">QUJD</binary></FictionBook>').encode("utf-8")


def _paras(book, count, start=0):
    return [f"Абзац {i} из книги «{book}», в котором достаточно слов для отпечатка." for i in range(start, start + count)]


def test_print_ignores_markup_case_and_short_lines():
    a = text_print(_fb2(_paras("А", 600) + ["* * *", "Глава 1"]))
    b = text_print(_fb2([f"<strong>{p.upper()}</strong>" for p in _paras("А", 600)], title="Другое"))
    assert a.paras == b.paras == 600 and a.sample == b.sample and a.comparable
    assert a.title == "Книга" and b.title == "Другое"


def test_cp1251_book_has_the_same_print():
    paras = _paras("А", 400)
    utf = _fb2(paras)
    cp = utf.replace(b'encoding="utf-8"', b'encoding="windows-1251"').decode("utf-8").encode("cp1251")
    assert text_print(cp).sample == text_print(utf).sample


@pytest.mark.parametrize("shared, a, b, kind", [
    (95, 100, 100, KIND_SAME),
    (95, 100, 300, KIND_INSIDE),       # a почти целиком в b
    (95, 300, 100, KIND_INSIDE),       # b почти целиком в a
    (60, 100, 100, KIND_OVERLAP),
    (40, 100, 100, None),
    (2, 2, 2, None),                   # меньше MIN_SHARED общих
])
def test_classify(shared, a, b, kind):
    found = classify(shared, a, b)
    assert (found[0] if found else None) == kind


def _write(root, rel, data):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_index_finds_book_and_follows_library_changes(tmp_path):
    lib = tmp_path / "lib"
    _write(lib, "Фантастика/Иванов Иван/Луна.fb2", _fb2(_paras("Луна", 800)))
    _write(lib, "Фантастика/Иванов Иван/Солнце.fb2", _fb2(_paras("Солнце", 800)))
    mem = LibraryMemory(tmp_path / "m.db")
    assert mem.refresh(lib)["updated"] == 2
    assert mem.refresh(lib)["updated"] == 0                   # без изменений — ничего не читается

    probe = text_print(_fb2(_paras("Луна", 800)))
    [m] = mem.text_matches(probe.sample)
    assert m.path == "Фантастика/Иванов Иван/Луна.fb2" and m.shared == m.sampled == len(probe.sample)

    os.remove(lib / "Фантастика/Иванов Иван/Луна.fb2")
    assert mem.refresh(lib)["removed"] == 1 and mem.text_matches(probe.sample) == []


def test_index_rereads_everything_when_print_version_changes(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    _write(lib, "Фантастика/Иванов Иван/Луна.fb2", _fb2(_paras("Луна", 800)))
    mem = LibraryMemory(tmp_path / "m.db")
    mem.refresh(lib)
    monkeypatch.setattr(text_fingerprint, "VERSION", text_fingerprint.VERSION + 1)
    assert mem.refresh(lib)["updated"] == 1
    assert len(mem.text_matches(text_print(_fb2(_paras("Луна", 800))).sample)) == 1


def test_template_paragraphs_do_not_make_books_duplicates(tmp_path, monkeypatch):
    """Абзац, который есть у многих книг (реклама раздачи), — не общий текст."""
    monkeypatch.setattr(text_fingerprint, "MAX_SHARED", 3)
    ads = _paras("реклама", 400)
    lib = tmp_path / "lib"
    for n in range(3):
        _write(lib, f"Фантастика/Автор/Книга {n}.fb2", _fb2(ads + _paras(f"Книга {n}", 400)))
    mem = LibraryMemory(tmp_path / "m.db")
    mem.refresh(lib)
    assert mem.text_matches(text_print(_fb2(ads + _paras("Новая", 400))).sample) == []


def test_old_memory_database_gets_the_new_tables(tmp_path):
    import sqlite3
    db = tmp_path / "m.db"
    with sqlite3.connect(db) as conn:          # память до появления отпечатков текста
        conn.execute("CREATE TABLE books (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, fingerprint TEXT, "
                     "genre TEXT, author TEXT, series TEXT, pubseq TEXT)")
        conn.execute("INSERT INTO books VALUES ('Фантастика/А/Б.fb2', 1, 1.0, NULL, 'Фантастика', 'А', '', '')")
    lib = tmp_path / "lib"
    _write(lib, "Фантастика/А/Б.fb2", _fb2(_paras("Б", 800)))
    mem = LibraryMemory(db)
    assert mem.refresh(lib)["updated"] == 1
    assert library_memory.LibraryMemory(db).text_matches(text_print(_fb2(_paras("Б", 800))).sample)
