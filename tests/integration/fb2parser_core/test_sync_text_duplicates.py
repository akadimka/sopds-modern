"""Дубли по тексту при синхронизации (docs/text-duplicates-design.md, 2026-12-02).

Проверка библиотеки sopds-modern-2 нашла ~1 860 лишних файлов (≈2,4 ГБ):
одна книга под разными названиями ([litres]-издания, переиздания), авторами
(«Мария Ремарк», псевдонимы), в разных папках и жанрах, тома рядом со
сборниками. Синхронизация ловила дубль только по (автор, серия, название,
номер тома) — всё это ложилось второй копией. Теперь входящая книга, текст
которой уже есть в библиотеке («тот же текст») или входит в книгу
библиотеки («входит в»), удаляется (решение пользователя); полнее
библиотечной — переносится как обычно.
"""
import os
import time

import pytest

from fb2parser_core.fb2_utils import read_fb2_bytes
from fb2parser_core.library_memory import LibraryMemory
from tests.integration.fb2parser_core.test_ownership_in_operations import (  # noqa: F401
    _sync,
    lib,
    users,
)

pytestmark = pytest.mark.django_db

OLD = time.time() - 3 * 3600
_FB2 = """<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">
<description><title-info><genre>Фантастика</genre>
<author><first-name>{first}</first-name><last-name>{last}</last-name></author>
<book-title>{title}</book-title>{seq}</title-info></description>
<body><section>{paras}</section></body>
</FictionBook>
"""


def _paras(book, start, count):
    return [f"Абзац {i} из книги «{book}», в котором достаточно слов для отпечатка текста."
            for i in range(start, start + count)]


def _book(path, paras, title, author=("Иван", "Иванов"), seq=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_FB2.format(first=author[0], last=author[1], title=title, seq=seq,
                                paras="".join(f"<p>{p}</p>" for p in paras)), encoding="utf-8")
    os.utime(path, (OLD, OLD))
    return path


def _svc(tmp_path, lib, scan):
    svc = _sync(tmp_path, lib, scan)
    svc.memory = LibraryMemory(tmp_path / "memory.db")
    return svc


NOVEL = _paras("Луна", 0, 800)


def test_same_text_under_another_title_and_author_is_removed(tmp_path, lib, users):
    kept = _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Луна.fb2",
                 NOVEL, "Луна")
    scan = tmp_path / "in"
    dup = _book(scan / "Петров Пётр" / "Ночное светило [litres].fb2", NOVEL[:-5] + ["Реклама магазина."],
                "Ночное светило", author=("Пётр", "Петров"))

    stats = _svc(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Петров Пётр")})

    assert not dup.exists()
    assert sorted(p.name for p in lib.rglob("*.fb2*")) == [kept.name]
    assert stats["duplicates_by_text"] == 1
    [note] = stats["text_duplicate_notes"]
    assert note["kind"] == "same" and note["in_library"] and note["deleted"]
    assert note["match"] == "Фантастика/Иванов Иван/Иванов Иван - Луна.fb2" and note["share"] >= 90


def test_volume_inside_a_library_compilation_is_removed(tmp_path, lib, users):
    vol1, vol2 = _paras("Звезды 1", 0, 600), _paras("Звезды 2", 0, 600)
    _book(lib / "Фантастика" / "Иванов Иван" / "Звезды" / "Иванов Иван - Звезды (Дилогия).fb2",
          vol1 + vol2, "Звезды. Дилогия")
    scan = tmp_path / "in"
    single = _book(scan / "Иванов Иван" / "Звезды" / "2. Звезды 2.fb2", vol2, "Звезды 2",
                   seq='<sequence name="Звезды" number="2"/>')

    stats = _svc(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Иванов Иван")})

    assert not single.exists()
    [note] = stats["text_duplicate_notes"]
    assert note["kind"] == "inside" and note["in_library"]


def test_fuller_book_and_unrelated_book_are_moved(tmp_path, lib, users):
    _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Луна.fb2", NOVEL[:400], "Луна")
    scan = tmp_path / "in"
    _book(scan / "Иванов Иван" / "Луна (полная).fb2", NOVEL, "Луна. Полное издание")   # библиотечная внутри неё
    _book(scan / "Иванов Иван" / "Солнце.fb2", _paras("Солнце", 0, 800), "Солнце")

    stats = _svc(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Иванов Иван")})

    assert stats["text_duplicate_notes"] == [] and stats["files_moved"] == 2
    assert len(list(lib.rglob("*.fb2*"))) == 3


def test_same_text_twice_in_one_batch_keeps_the_fuller_one(tmp_path, lib, users):
    scan = tmp_path / "in"
    short = _book(scan / "Иванов Иван" / "Луна.fb2", NOVEL[:780], "Луна")
    full = _book(scan / "Иванов Иван" / "Луна [litres].fb2", NOVEL, "Луна (издание магазина)")

    stats = _svc(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Иванов Иван")})

    assert not short.exists() and not full.exists()
    [note] = stats["text_duplicate_notes"]
    assert note["file_path"].replace("\\", "/") == "Иванов Иван/Луна.fb2"
    assert not note["in_library"] and note["match"].replace("\\", "/") == "Иванов Иван/Луна [litres].fb2"
    [placed] = lib.rglob("*.fb2*")
    assert "Абзац 799" in read_fb2_bytes(placed).decode("utf-8")


def test_held_files_and_sync_without_index_are_not_checked(tmp_path, lib, users):
    _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Луна.fb2", NOVEL, "Луна")
    scan = tmp_path / "in"
    held = _book(scan / "Петров Пётр" / "Ночное светило.fb2", NOVEL, "Ночное светило", author=("Пётр", "Петров"))
    stats = _svc(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Петров Пётр")},
                                                  hold_files={"Петров Пётр/Ночное светило.fb2".replace("/", os.sep)})
    assert held.exists() and stats["text_duplicate_notes"] == []

    stats = _sync(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Петров Пётр")})   # без индекса
    assert not held.exists() and stats["files_moved"] == 1 and stats["text_duplicate_notes"] == []


def test_fuller_version_of_the_same_book_still_replaces_it(tmp_path, lib, users):
    """«Полнее, чем в библиотеке» по ключу (автор, серия, название) — замена,
    а не дубль по тексту (test_sync_compresses)."""
    seq = '<sequence name="Звезды" number="1"/>'
    scan = tmp_path / "in"
    _book(scan / "Иванов Иван" / "Звезды" / "1. Звезды 1.fb2", NOVEL, "Звезды 1", seq=seq)
    _svc(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Иванов Иван")})
    [placed] = lib.rglob("*.fb2.zip")

    fuller = tmp_path / "fuller"
    _book(fuller / "Иванов Иван" / "Звезды" / "1. Звезды 1.fb2", NOVEL + ["Послесловие автора к изданию."],
          "Звезды 1", seq=seq)
    stats = _svc(tmp_path, lib, fuller).synchronize(allowed_folders={str(fuller / "Иванов Иван")})

    assert stats["text_duplicate_notes"] == []
    assert list(lib.rglob("*.fb2*")) == [placed]
    assert "Послесловие автора" in read_fb2_bytes(placed).decode("utf-8")


def test_manual_sync_and_autosync_check_against_the_library_index(tmp_path, monkeypatch):
    from fb2parser_core.autosync_service import AutosyncService
    from fb2parser_web import fb2parser_bridge as bridge

    monkeypatch.setattr(bridge, "_memory_path", lambda: str(tmp_path / "memory.db"))
    assert bridge.get_sync_service().memory.db_path == str(tmp_path / "memory.db")

    class FakeSync:
        memory = None
        library_path = tmp_path / "lib"

        def synchronize(self, **kwargs):
            return {}

    fake = FakeSync()
    svc = AutosyncService(bridge._config_path(), LibraryMemory(tmp_path / "auto.db"), None,
                          lock_path=str(tmp_path / "sync.lock"), sync_factory=lambda: fake,
                          compile_fn=lambda *a, **k: {})
    svc._assign_and_sync(tmp_path, {}, set(), set(), "user", None)
    assert fake.memory is svc.memory


def test_reports_list_removed_text_duplicates():
    from django.template.loader import render_to_string
    from django.utils import translation

    from fb2parser_core.autosync_service import run_details

    assert run_details((set(), set()), {"duplicates_deleted": 3, "duplicates_by_text": 2}, [])["dup_text"] == 2
    notes = [{"file_path": "Петров Пётр/Ночное светило [litres].fb2", "kind": "same", "share": 97,
              "match": "Фантастика/Иванов Иван/Иванов Иван - Луна.fb2.zip", "in_library": True, "deleted": True},
             {"file_path": "Иванов Иван/Луна.fb2", "kind": "inside", "share": 100,
              "match": "Иванов Иван/Луна [litres].fb2", "in_library": False, "deleted": False}]
    with translation.override("ru"):
        sync_page = render_to_string("fb2parser/sync_status.html", {"state": {"done": True, "text_duplicate_notes": notes}})
        totals = render_to_string("fb2parser/inbox_run_totals.html", {"r": {
            "s": {"removed": 3, "dup_library": 3, "dup_text": 2, "dup_compilation": 0}, "has_details": True,
            "text_duplicates": notes}})
    for page in (sync_page, totals):
        assert "Удалены как дубли по тексту (2)" in page
        assert "Ночное светило [litres].fb2" in page and "Иванов Иван - Луна.fb2.zip" in page
        assert "тот же текст, 97%" in page and "входит в, 100%" in page
        assert "в этой же синхронизации" in page and "не удалось удалить" in page
    assert "из них тот же текст под другим именем или внутри книги библиотеки: 2" in totals


def test_library_volumes_inside_an_arriving_compilation_are_removed(tmp_path, lib, users, monkeypatch):
    """Пришёл сборник, а его тома уже лежат в библиотеке (под другим
    написанием автора, в корне автора) — тома удаляются, владельцы и отзывы
    переходят к сборнику (решение пользователя 2026-12-02)."""
    from fb2parser_core import ownership_hooks

    vol1, vol2 = _paras("Звезды 1", 0, 600), _paras("Звезды 2", 0, 600)
    old1 = _book(lib / "Фантастика" / "Иван Иванов" / "Иван Иванов - Звезды 1.fb2", vol1, "Звезды 1")
    old2 = _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Звезды 2.fb2", vol2, "Звезды 2")
    other = _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Луна.fb2", NOVEL, "Луна")
    scan = tmp_path / "in"
    _book(scan / "Иванов Иван" / "Звезды. Дилогия.fb2", vol1 + vol2, "Звезды. Дилогия")
    merged = []
    real_merge = ownership_hooks.merge
    monkeypatch.setattr(ownership_hooks, "merge",
                        lambda src, dst, keep_sources=False: (merged.append((src, dst)), real_merge(src, dst))[1])

    stats = _svc(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Иванов Иван")})

    assert stats["files_moved"] == 1 and stats["library_inside_removed"] == 2
    assert not old1.exists() and not old2.exists() and other.exists()
    assert not (lib / "Фантастика" / "Иван Иванов").exists()            # пустая папка убрана
    [new] = [m["path"].replace("\\", "/") for m in stats["moved_books"]]
    notes = {n["path"]: n for n in stats["library_inside_notes"]}
    assert set(notes) == {"Фантастика/Иван Иванов/Иван Иванов - Звезды 1.fb2",
                          "Фантастика/Иванов Иван/Иванов Иван - Звезды 2.fb2"}
    assert all(n["removed"] and n["into"] == new and n["share"] >= 90 for n in notes.values())
    assert {d for _s, d in merged} == {lib / new}


def test_library_book_someone_reads_is_left_for_a_decision(tmp_path, lib, users, monkeypatch):
    from fb2parser_core import ownership_hooks

    vol1, vol2 = _paras("Звезды 1", 0, 600), _paras("Звезды 2", 0, 600)
    read = _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Звезды 1.fb2", vol1, "Звезды 1")
    gone = _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Звезды 2.fb2", vol2, "Звезды 2")
    scan = tmp_path / "in"
    _book(scan / "Иванов Иван" / "Звезды. Дилогия.fb2", vol1 + vol2, "Звезды. Дилогия")
    monkeypatch.setattr(ownership_hooks, "in_use", lambda path: path.name == read.name)

    stats = _svc(tmp_path, lib, scan).synchronize(allowed_folders={str(scan / "Иванов Иван")})

    assert read.exists() and not gone.exists() and stats["library_inside_removed"] == 1
    notes = {n["path"].rsplit("/", 1)[1]: (n["removed"], n["reason"]) for n in stats["library_inside_notes"]}
    assert notes == {read.name: (False, "in_use"), gone.name: (True, "")}


def test_catalog_knows_which_library_file_someone_reads(lib, users):
    from opds_catalog import ownership
    from opds_catalog.models import Book, Catalog, bookshelf

    cat = Catalog.objects.create(cat_name="Иванов Иван", path="Фантастика/Иванов Иван")
    zipped = Book.objects.create(filename="Иванов Иван - Луна.fb2", path="Фантастика/Иванов Иван/Иванов Иван - Луна.fb2.zip",
                                 catalog=cat, cat_type=1, format="fb2", docdate="", lang="ru", title="Луна",
                                 search_title="ЛУНА", annotation="", lang_code=1)
    Book.objects.create(filename="Иванов Иван - Солнце.fb2", path="Фантастика/Иванов Иван", catalog=cat,
                        format="fb2", docdate="", lang="ru", title="Солнце", search_title="СОЛНЦЕ",
                        annotation="", lang_code=1)
    bookshelf.objects.create(user=users[1], book=zipped)
    assert ownership.in_use("Фантастика/Иванов Иван/Иванов Иван - Луна.fb2.zip")
    assert not ownership.in_use("Фантастика/Иванов Иван/Иванов Иван - Солнце.fb2")
    hooks = ownership.LibraryOwnershipHooks()
    assert hooks.in_use(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Луна.fb2.zip")
    assert not hooks.in_use(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Солнце.fb2")


def test_reports_list_library_books_that_went_into_new_ones():
    from django.template.loader import render_to_string
    from django.utils import translation

    notes = [{"path": "Фантастика/Иван Иванов/Иван Иванов - Звезды 1.fb2", "into": "Фантастика/Иванов Иван/Звезды.fb2.zip",
              "share": 100, "removed": True, "reason": ""},
             {"path": "Фантастика/Иванов Иван/Иванов Иван - Звезды 2.fb2", "into": "Фантастика/Иванов Иван/Звезды.fb2.zip",
              "share": 98, "removed": False, "reason": "in_use"}]
    with translation.override("ru"):
        pages = [render_to_string("fb2parser/sync_status.html", {"state": {"done": True, "library_inside_notes": notes}}),
                 render_to_string("fb2parser/inbox_run_totals.html", {"r": {"s": {}, "library_inside": notes}})]
    for page in pages:
        assert "Книги библиотеки, вошедшие в новые (2)" in page
        assert "Иван Иванов - Звезды 1.fb2" in page and "Звезды.fb2.zip" in page and "98%" in page
        assert "её читают — оставлена на месте" in page
