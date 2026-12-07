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


def _zip_books(root, n):
    import zipfile
    zips = []
    for i in range(n):
        z = root / "Фантастика" / "Петров Иван" / f"Книга {i}.fb2.zip"
        z.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr(f"Книга {i}.fb2", _FB2.format(title=f"Книга {i}", ann=f"<annotation><p>О книге {i}</p></annotation>"))
        zips.append(z)
    return zips


@pytest.mark.django_db
def test_rescan_of_unchanged_archives_does_not_query_per_archive(tmp_path, override_config):
    """Библиотека в .fb2.zip (основной сервер, зеркало): неизменившийся архив
    пропускается без своих запросов (opdsdb.arc_skip на каждый — раньше);
    изменившийся пересканируется, новый — добавляется."""
    import zipfile

    opdsdb.clear_all()
    zips = _zip_books(tmp_path, 30)
    with override_config(SOPDS_ROOT_LIB=str(tmp_path), SOPDS_ZIPSCAN=True, SOPDS_DELETE_LOGICAL=True):
        first = opdsScanner()
        first.scan_all()
        assert first.books_added == 30
        Book.objects.update(avail=0)
        scanner = opdsScanner()
        with CaptureQueriesContext(connection) as ctx:
            scanner.scan_all()
        assert (scanner.arch_skipped, scanner.books_added, scanner.books_deleted) == (30, 0, 0)
        assert Book.objects.filter(avail=2).count() == 30
        assert len(ctx.captured_queries) < 30

        with zipfile.ZipFile(zips[0], "a") as zf:                  # архив изменился — размер другой
            zf.writestr("Ещё одна.fb2", _FB2.format(title="Ещё одна", ann=""))
        zips[1].unlink()                                           # архив пропал
        _zip_books(tmp_path / "Новое", 1)                          # новый архив
        scanner = opdsScanner()
        scanner.scan_all()
    assert scanner.arch_skipped == 28 and scanner.arch_scanned == 2
    assert scanner.books_added == 2 and scanner.books_deleted == 1
    assert Book.objects.filter(avail=2).count() == 31


@pytest.mark.django_db
def test_changed_archive_is_rescanned_once(tmp_path, override_config):
    """fb2parser переписал архив (жанр, пересжатие): размер другой — скан его
    разбирает и записывает новый размер. Раньше размер в каталоге не
    обновлялся, и архив разбирался на каждом полном скане (зеркало,
    2026-12-04: 1 348 архивов каждый раз)."""
    import zipfile

    from opds_catalog.models import Catalog

    opdsdb.clear_all()
    [z] = _zip_books(tmp_path, 1)
    with override_config(SOPDS_ROOT_LIB=str(tmp_path), SOPDS_ZIPSCAN=True):
        opdsScanner().scan_all()
        content = zipfile.ZipFile(z).read("Книга 0.fb2")
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:      # пересжат — тот же текст, другой размер
            zf.writestr("Книга 0.fb2", content)
        first, second = opdsScanner(), opdsScanner()
        first.scan_all()
        second.scan_all()
    assert (first.arch_scanned, first.arch_skipped) == (1, 0)
    assert (second.arch_scanned, second.arch_skipped) == (0, 1)
    assert Catalog.objects.get(cat_name=z.name).cat_size == z.stat().st_size
    assert Book.objects.filter(avail=2).count() == 1


@pytest.mark.django_db
def test_plain_books_and_archives_in_one_scan(tmp_path, override_config):
    """Обычные .fb2 и .fb2.zip вперемешку в одной папке (так на зеркале):
    повторный скан без запросов на каждую книгу и архив; изменённый файл и
    изменённый архив перечитываются, остальное — нет."""
    import zipfile

    opdsdb.clear_all()
    plain = _write(tmp_path, 10)
    zips = _zip_books(tmp_path, 10)                # та же папка «Фантастика/…»
    with override_config(SOPDS_ROOT_LIB=str(tmp_path), SOPDS_ZIPSCAN=True, SOPDS_DELETE_LOGICAL=True):
        opdsScanner().scan_all()
        assert Book.objects.count() == 20
        scanner = opdsScanner()
        with CaptureQueriesContext(connection) as ctx:
            scanner.scan_all()
        assert (scanner.books_skipped, scanner.arch_skipped, scanner.books_added) == (10, 10, 0)
        assert len(ctx.captured_queries) < 20

        plain[0].write_text(_FB2.format(title="Книга 0, исправленная", ann=""), encoding="utf-8")
        with zipfile.ZipFile(zips[0], "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Книга 0.fb2", _FB2.format(title="Книга 0 из архива, исправленная", ann=""))
        scanner = opdsScanner()
        scanner.scan_all()
    assert (scanner.books_refreshed, scanner.arch_scanned, scanner.arch_skipped) == (2, 1, 9)
    assert Book.objects.filter(avail=2).count() == 20 and Book.objects.count() == 20
    assert set(Book.objects.filter(title__contains="исправленная").values_list("title", flat=True)) == {
        "Книга 0, исправленная", "Книга 0 из архива, исправленная"}
