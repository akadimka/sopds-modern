"""Полный скан без запроса и записи на каждую книгу (2026-12-04).

Раньше scan_all для каждой известной книги делал Book.objects.get и
book.save() (avail=2), а каждую книгу без аннотации разбирал целиком при
каждом скане — на 23 тыс. книг это десятки секунд после каждого запуска
службы и каждой ручной синхронизации. Теперь книги загружаются одним
запросом (opdsdb.known_books), найденные помечаются порциями
(opdsdb.mark_found), а книга без аннотации перечитывается один раз
(Book.annotation_checked)."""
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from opds_catalog import opdsdb
from opds_catalog.models import Book
from opds_catalog.sopdscan import opdsScanner

_FB2 = """<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">
<description><title-info><genre>sf</genre>
<author><first-name>Иван</first-name><last-name>Петров</last-name></author>
<book-title>{title}</book-title>{ann}<lang>ru</lang></title-info></description>
<body><section><p>Текст книги.</p></section></body>
</FictionBook>
"""


def _write(root, n, ann=True):
    files = []
    for i in range(n):
        f = root / "Фантастика" / "Петров Иван" / f"Книга {i}.fb2"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(_FB2.format(title=f"Книга {i}", ann=f"<annotation><p>О книге {i}</p></annotation>" if ann else ""),
                     encoding="utf-8")
        files.append(f)
    return files


@pytest.mark.django_db
def test_rescan_does_not_query_per_book(tmp_path, override_config):
    opdsdb.clear_all()
    _write(tmp_path, 30)
    with override_config(SOPDS_ROOT_LIB=str(tmp_path)):
        opdsScanner().scan_all()
        Book.objects.update(avail=0)          # логически удалены — скан вернёт
        scanner = opdsScanner()
        with CaptureQueriesContext(connection) as ctx:
            scanner.scan_all()
    assert scanner.books_skipped == 30 and scanner.books_added == 0
    assert Book.objects.filter(avail=2).count() == 30
    assert len(ctx.captured_queries) < 30


@pytest.mark.django_db
def test_missing_book_still_deleted_and_new_book_added(tmp_path, override_config):
    opdsdb.clear_all()
    files = _write(tmp_path, 3)
    with override_config(SOPDS_ROOT_LIB=str(tmp_path), SOPDS_DELETE_LOGICAL=True):
        opdsScanner().scan_all()
        files[0].unlink()
        (tmp_path / "Фантастика" / "Петров Иван" / "Новая.fb2").write_text(
            _FB2.format(title="Новая", ann=""), encoding="utf-8")
        scanner = opdsScanner()
        scanner.scan_all()
    assert (scanner.books_added, scanner.books_skipped, scanner.books_deleted) == (1, 2, 1)
    assert sorted(Book.objects.filter(avail=2).values_list("title", flat=True)) == ["Книга 1", "Книга 2", "Новая"]
    assert Book.objects.get(title="Книга 0").avail == 0


@pytest.mark.django_db
def test_book_without_annotation_reread_once(tmp_path, override_config, monkeypatch):
    """Запись из старого каталога без аннотации — перечитывается одним сканом;
    в файле аннотации нет — следующие сканы файл не разбирают."""
    import opds_catalog.sopdscan as sopdscan

    opdsdb.clear_all()
    _write(tmp_path, 2, ann=False)
    with override_config(SOPDS_ROOT_LIB=str(tmp_path)):
        opdsScanner().scan_all()
        assert not Book.objects.filter(annotation_checked=False).exists()   # новые — уже прочитаны
        Book.objects.update(annotation_checked=False)                       # как до миграции
        real = sopdscan.create_bookfile
        reads = []
        monkeypatch.setattr(sopdscan, "create_bookfile", lambda *a: reads.append(a[1]) or real(*a))
        opdsScanner().scan_all()
        assert sorted(reads) == ["Книга 0.fb2", "Книга 1.fb2"]
        assert not Book.objects.filter(annotation_checked=False).exists()
        reads.clear()
        opdsScanner().scan_all()
    assert reads == []


@pytest.mark.django_db
def test_annotation_found_on_reread(tmp_path, override_config):
    opdsdb.clear_all()
    _write(tmp_path, 1)
    with override_config(SOPDS_ROOT_LIB=str(tmp_path)):
        opdsScanner().scan_all()
        Book.objects.update(annotation="", annotation_checked=False)
        opdsScanner().scan_all()
    book = Book.objects.get()
    assert "О книге 0" in book.annotation and book.annotation_checked
