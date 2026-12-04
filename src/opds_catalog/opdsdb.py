# -*- coding: utf-8 -*-
import logging
import os
import re

from django.db import connection
from django.db.models import Count, Q
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop as _noop

from book_tools.format.util import strip_symbols
from opds_catalog import ownership, visibility
from opds_catalog.models import (
    SIZE_AUTHOR_NAME,
    SIZE_BOOK_ANNOTATION,
    SIZE_BOOK_DOCDATE,
    SIZE_BOOK_FILENAME,
    SIZE_BOOK_FORMAT,
    SIZE_BOOK_LANG,
    SIZE_BOOK_PATH,
    SIZE_BOOK_TITLE,
    SIZE_CAT_CATNAME,
    SIZE_CAT_PATH,
    SIZE_GENRE,
    SIZE_GENRE_SECTION,
    SIZE_GENRE_SUBSECTION,
    SIZE_SERIES,
    SOPDS_LANG_CODE_OTHER,
    Author,
    Book,
    Catalog,
    Genre,
    # bookshelf,
    # Counter,
    LangCodes,
    Series,
    bauthor,
    bgenre,
    bseries,
)

##########################################################################
# типы каталогов (cat_type)
#
CAT_NORMAL = 0
CAT_ZIP = 1
CAT_INPX = 2
CAT_INP = 3

##########################################################################
# Как будем искать дубликаты
#
CMP_NONE = 0
CMP_NORMAL = 1
CMP_STRONG = 2
CMP_CLEAR = 3
CMP_TITLE_FTYPE_FSIZE = 2
CMP_TITLE_AUTHORS = 1

##########################################################################
# разные константы
#
unknown_genre_en = _noop("Unknown genre")
unknown_genre = _(unknown_genre_en)

##########################################################################
# Сопоставление жанров с пользовательским деревом genres.xml (FB2Parser).
# Единственный источник классификации — этот файл, а не стандартный
# список FB2-кодов: sopds_util.py больше не грузит фикстуру genre.json.
#
_GENRES_XML_CONFIG_PATH = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "fb2_data", "settings", "config.json")
)
_genres_xml_cache = {"path": None, "mtime": None, "lookup": {}}


def _get_genres_xml_lookup():
    """Строит {lower(имя_узла): (section, subsection)} из genres.xml.

    section — имя корневого узла-предка, subsection — имя самого узла
    (для корневого узла без детей section == subsection). Кэшируется
    в памяти процесса и перестраивается только когда файл genres.xml
    реально менялся (по mtime) — правки жанров через FB2Parser UI
    подхватываются сканером без перезапуска сервиса.
    """
    from fb2parser_core.genres_manager import GenresManager
    from fb2parser_core.settings_manager import SettingsManager

    xml_path = SettingsManager(_GENRES_XML_CONFIG_PATH).get_genres_file_path()
    try:
        mtime = os.path.getmtime(xml_path) if xml_path else None
    except OSError:
        mtime = None

    if _genres_xml_cache["path"] == xml_path and _genres_xml_cache["mtime"] == mtime:
        return _genres_xml_cache["lookup"]

    lookup = {}
    if xml_path and mtime is not None:
        gm = GenresManager(xml_path)

        def _walk(node, section):
            lookup[node.name.lower()] = (section, node.name)
            for child in node.children:
                _walk(child, section)

        for root_node in gm.root_nodes:
            _walk(root_node, root_node.name)

    _genres_xml_cache["path"] = xml_path
    _genres_xml_cache["mtime"] = mtime
    _genres_xml_cache["lookup"] = lookup
    return lookup

##########################################################################
# объект который мы будем использовать для перекодироки 4х байтного UTF в 3х байтный
# пока только для аннотации, т.к. там уже "словлена" ошибка при записи в 3х байтный utf8 MYSQL
#
utfhigh = re.compile("[\U00010000-\U0010ffff]")


def pg_optimize(verbose=False):
    """TODO: Table optimizations for Postgres"""
    if connection.vendor != "postgresql":
        if verbose:
            print("No PostgreSql connection backend detected...")
    else:
        print("Start PostgreSql tables optimization...")
        with connection.cursor() as cursor:
            cursor.execute("alter table opds_catalog_book SET ( fillfactor = 100)")
            cursor.execute("VACUUM FULL opds_catalog_book")
            # Для оптимизации поиска по наименовниям книг и авторам будем использовать индекс gin
            cursor.execute("select count(*) from pg_extension where extname='pg_trgm'")
            row = cursor.fetchone()
            if row[0] == 0:
                cursor.execute("create extension pg_trgm")

                cursor.execute(
                    "create index concurrently opds_catalog_book_title_gin_idx on opds_catalog_book using gin (title gin_trgm_ops)"
                )
        print("PostgreSql tables internal structure optimized...")


def clear_all(verbose=False):
    cursor = connection.cursor()
    cursor.execute("delete from opds_catalog_bseries")
    cursor.execute("delete from opds_catalog_bauthor")
    cursor.execute("delete from opds_catalog_bgenre")
    cursor.execute("delete from opds_catalog_bookshelf")
    cursor.execute("delete from opds_catalog_book")
    cursor.execute("delete from opds_catalog_catalog")
    cursor.execute("delete from opds_catalog_author")
    cursor.execute("delete from opds_catalog_genre")
    cursor.execute("delete from opds_catalog_series")
    cursor.execute("delete from opds_catalog_counter")


def clear_genres(verbose=False):
    cursor = connection.cursor()
    cursor.execute("delete from opds_catalog_genre")


# Книги где avail=0 уже известно что удалены
# Книги где avail=2 это только что прверенные существующие книги
# Устанавливаем avail=1 для книг которые не удалены. Во время проверки
# если они не удалены им присвоится значение 2
# Книги с avail=0 проверятся не будут и будут убраны из всех выдач и всех обработок.
#
# три позиции (0,1,2) сделаны для того чтобы сделать возможным корректную работу
# cgi-скрипта во время сканирования библиотеки
#


def p(s, size):
    new = utfhigh.sub("", s[:size])
    return new


def getlangcode(s):
    """Определение кода языка переданной строки.
    Если переданная строка пустая, то возвращается 9
    Если переданная строка начинается с кириллического символа, то возвращается 1, если с латиницы - возвращается 2, если с цифры - возвращается 3
    """

    langcode = SOPDS_LANG_CODE_OTHER
    if len(s) == 0:
        return langcode
    for k in LangCodes.keys():
        if s[0] in LangCodes[k]:
            langcode = k

    return langcode


def avail_check_prepare():
    """Для всех книг, кроме удаленных, устанавливается признак наличия "1" """
    # Используется только в sopdscan
    Book.objects.exclude(avail=0).update(avail=1)


# Доля книг, пропавших за одно полное сканирование, выше которой удаление
# пропускается (и не меньше стольких книг — маленькие библиотеки не блокируем).
DELETION_GUARD_SHARE = 0.3
DELETION_GUARD_MIN_BOOKS = 100


def deletion_guard(root_lib: str) -> str:
    """Причина НЕ удалять пропавшие книги после полного сканирования ('' —
    удалять можно). Используется только в sopdscan.scan_all.

    Книги, найденные сканом, — avail=2, не найденные — avail=1 (см.
    avail_check_prepare). Нет папки библиотеки или не найдена большая часть
    книг разом — это недоступный диск/сетевая папка, а не удаление: с
    физическим удалением (SOPDS_DELETE_LOGICAL=False) каталог со всеми
    рейтингами и полками был бы потерян.
    """
    if not root_lib or not os.path.isdir(root_lib):
        return f"library folder {root_lib!r} is not available"
    missing = Book.objects.filter(avail=1).count()
    found = Book.objects.filter(avail=2).count()
    if missing > DELETION_GUARD_MIN_BOOKS and missing > (missing + found) * DELETION_GUARD_SHARE:
        return (f"{missing} of {missing + found} books were not found in one scan "
                f"(more than {DELETION_GUARD_SHARE:.0%}) — check that the library is mounted")
    return ""


def books_del_logical():
    # Используется только в sopdscan. Возможно, не используется вообще
    row_count = Book.objects.filter(avail=1).update(avail=0)
    return row_count


def books_del_phisical():
    # Используется только в sopdscan
    # Записи в bauthor/bgenre/bseries удаляются автоматически: у них
    # on_delete=CASCADE на Book, так что .delete() по Book чистит связи сам.
    # Но это не удаляет сами записи Author/Genre/Series на другой стороне
    # связи — см. cleanup_orphan_entities() ниже.
    row_count = Book.objects.filter(avail__lte=1).delete()
    return row_count


def path_under_q(rel_path: str) -> Q:
    """Путь книги лежит ВНУТРИ папки rel_path (начинается с «rel_path/»),
    с учётом регистра.

    Баг №165: `path__startswith` — это LIKE, а LIKE в SQLite не различает
    регистр латиницы: пересборка «Фантастика/Allig_eri» захватывала книги
    соседней папки «Фантастика/Allig_Eri», не находила их на диске в своей
    папке и с физическим удалением стирала (вместе с рейтингами). В SQLite —
    сравнение диапазоном (двоичное, по индексу): все строки, начинающиеся с
    «rel_path/», лежат в [«rel_path/», «rel_path0») — '0' следует за '/'.
    В других СУБД (PostgreSQL) LIKE регистр учитывает.
    """
    prefix = rel_path + os.sep
    if connection.vendor == "sqlite":
        return Q(path__gte=prefix, path__lt=rel_path + chr(ord(os.sep) + 1))
    return Q(path__startswith=prefix)


def _path_scope_q(rel_path: str) -> Q:
    """Книга находится в папке rel_path или любой её подпапке.

    Книги хранятся с path = путь к СОДЕРЖАЩЕЙ папке (см. addbook), так что
    точечная пересборка одной папки (см. sopds_watch) должна ловить и её
    прямые файлы, и файлы во вложенных подсериях.
    """
    return Q(path=rel_path) | path_under_q(rel_path)


def avail_check_prepare_scoped(rel_path: str) -> int:
    """Точечный аналог avail_check_prepare() — только для одной папки библиотеки.

    Используется sopds_watch для пересборки конкретной "грязной" папки без
    прохода по всей библиотеке (см. avail_check_prepare для полной версии).
    """
    return Book.objects.filter(_path_scope_q(rel_path)).exclude(avail=0).update(avail=1)


def books_del_logical_scoped(rel_path: str) -> int:
    """Точечный аналог books_del_logical() — только для одной папки библиотеки."""
    return Book.objects.filter(_path_scope_q(rel_path), avail=1).update(avail=0)


def books_del_phisical_scoped(rel_path: str):
    """Точечный аналог books_del_phisical() — только для одной папки библиотеки."""
    return Book.objects.filter(_path_scope_q(rel_path), avail__lte=1).delete()


def books_del_scoped(rel_path: str, logical: bool):
    """Пропавшие с диска книги одной папки — по SOPDS_DELETE_LOGICAL, как в
    полном скане: скрыть (avail=0) или удалить из БД. Логическое удаление
    защищает каталог, если папка временно пропала (переименована,
    отключён диск) — физическое стёрло бы все её книги."""
    if logical:
        return books_del_logical_scoped(rel_path)
    return books_del_phisical_scoped(rel_path)


def cleanup_orphan_entities():
    """Удаляет записи Author/Genre/Series, у которых после удаления книг
    (books_del_phisical) не осталось ни одной привязанной книги.

    CASCADE на bauthor/bgenre/bseries чистит только связи, а не записи
    на стороне Author/Genre/Series — без этой функции они остаются
    "осиротевшими" в базе навсегда.

    Returns:
        tuple[int, int, int]: (удалено авторов, удалено жанров, удалено серий)
    """
    orphan_authors = Author.objects.annotate(_book_count=Count("book")).filter(_book_count=0)
    authors_deleted = orphan_authors.count()
    orphan_authors.delete()

    orphan_genres = Genre.objects.annotate(_book_count=Count("book")).filter(_book_count=0)
    genres_deleted = orphan_genres.count()
    orphan_genres.delete()

    orphan_series = Series.objects.annotate(_book_count=Count("book")).filter(_book_count=0)
    series_deleted = orphan_series.count()
    orphan_series.delete()

    # Конец скана: что видят пользователи, могло измениться.
    visibility.invalidate()
    return authors_deleted, genres_deleted, series_deleted


def arc_skip(arcpath, arcsize):
    """
    Выясняем изменялся ли архив (ZIP или INP-файл)
    если нет, то пытаемся пропустить сканирование, устанавливая для всех книг из
    архива avail=2
    Если не одной такой книги не нашлось, то считаем что пропуск сканирования не удался
    и возвращаем 0
    Если книги из искомого каталога имелись и для них установлен avail=2, то пропуск возможен
    и возвращаем 1 (или row_count)
    """
    # TODO: рефакторинг arc_skip для упрощения работы
    catalog = findcat(arcpath)

    # Если такого каталога еще нет в БД, то значит считаем что ZIP изменен и пропуск невозможен
    if catalog is None:
        return 0

    # Если каталог в БД найден и его размер совпадает с текущим, то считаем что файл архива не менялся
    # Поэтому делаем update всех книг из этого архива, однако если ни одного изменения не произошло, то
    # таких книг нет, поэтому видимо нужно пересканировать архив
    if arcsize == catalog.cat_size:
        row_count = Book.objects.filter(path=arcpath).update(avail=2)
        return row_count

    # Здесь мы оказываемся если размеры архива в БД и в наличии разные, поэтому считаем что изменения в архиве есть
    # и пропуск сканирования невозможен
    return 0


def inp_skip(arcpath, arcsize):
    """
    Выясняем изменялся ли INPX-файл)
    если нет, то пытаемся пропустить сканирование, устанавливая для всех книг из
    INPX avail=2
    Если не одной такой книги не нашлось, то считаем что пропуск сканирования не удался
    и возвращаем 0
    Если книги из искомого INPX имелись и для них установлен avail=2, то пропуск возможен
    и возвращаем 1 (или row_count)
    """
    # TODO: рефакторинг inp_skip для упрощения работы
    catalog = findcat(arcpath)

    # Если такого INPX еще нет в БД, то значит считаем что INPX изменен и пропуск невозможен
    if catalog is None:
        return 0

    # Если INPX в БД найден и его размер совпадает с текущим, то считаем что файл INPX не менялся
    # Поэтому делаем update всех книг из этого INPX, однако если ни одного изменения не произошло, то
    # таких книг нет, поэтому видимо нужно пересканировать архив
    if arcsize == catalog.cat_size:
        row_count = Book.objects.filter(catalog__parent=catalog).update(avail=2)
        return row_count

    # Здесь мы оказываемся если размеры INPX в БД и в наличии разные, поэтому считаем что изменения в архиве есть
    # и пропуск сканирования невозможен
    return 0


def inpx_skip(arcpath, arcsize):
    """
    Выясняем изменялся ли INPX-файл)
    если нет, то пытаемся пропустить сканирование, устанавливая для всех книг из
    INPX avail=2
    Если не одной такой книги не нашлось, то считаем что пропуск сканирования не удался
    и возвращаем 0
    Если книги из искомого INPX имелись и для них установлен avail=2, то пропуск возможен
    и возвращаем 1 (или row_count)
    """
    # TODO: рефакторинг inpx_skip для упрощения работы
    catalog = findcat(arcpath)

    # Если такого INPX еще нет в БД, то значит считаем что INPX изменен и пропуск невозможен
    if catalog is None:
        return 0

    # Если INPX в БД найден и его размер совпадает с текущим, то считаем что файл INPX не менялся
    # Поэтому делаем update всех книг из этого INPX, однако если ни одного изменения не произошло, то
    # таких книг нет, поэтому видимо нужно пересканировать архив
    if arcsize == catalog.cat_size:
        row_count = Book.objects.filter(catalog__parent__parent=catalog).update(avail=2)
        return row_count

        # Здесь мы оказываемся если размеры INPX в БД и в наличии разные, поэтому считаем что изменения в архиве есть
    # и пропуск сканирования невозможен
    return 0


def set_cat_size(catalog: Catalog, size: int) -> None:
    """Размер архива в каталоге — тот, что сейчас на диске (см. arc_skip)."""
    if catalog.cat_size != size:
        Catalog.objects.filter(pk=catalog.pk).update(cat_size=size)
        catalog.cat_size = size


def findcat(cat_name: str) -> Catalog | None:
    """Поиск каталога по его имени в базе данных"""
    (head, tail) = os.path.split(cat_name)
    try:
        catalog = Catalog.objects.get(
            cat_name=tail[:SIZE_CAT_CATNAME], path=cat_name[:SIZE_CAT_PATH]
        )
    except Catalog.DoesNotExist:
        catalog = None

    return catalog


def addcattree(cat_name: str, archive: int = 0, size: int = 0) -> Catalog:
    catalog = findcat(cat_name)
    if catalog:
        return catalog
    if cat_name in ("", "."):
        return Catalog.objects.get_or_create(
            parent=None, cat_name=".", path=".", cat_type=0
        )[0]
    (head, tail) = os.path.split(cat_name)
    parent = addcattree(head)
    new_cat = Catalog.objects.create(
        parent=parent,
        cat_name=tail[:SIZE_CAT_CATNAME],
        path=cat_name[:SIZE_CAT_PATH],
        cat_type=archive,
        cat_size=size,
    )

    return new_cat


scan_logger = logging.getLogger("scanner")


def book_key(name: str, path: str) -> tuple:
    """Ключ книги, как его ищет findbook (имя и путь, обрезанные по полю)."""
    return name[:SIZE_BOOK_FILENAME], path[:SIZE_BOOK_PATH]


def known_books() -> dict:
    """Все книги каталога одним запросом — для полного скана:
    book_key → (id, filesize, перечитать ли аннотацию). Ключ с несколькими
    записями — None: такую книгу скан ищет через findbook, как раньше."""
    retry = set(Book.objects.filter(annotation="", annotation_checked=False).values_list("id", flat=True))
    known: dict = {}
    for pk, name, path, size in Book.objects.values_list("id", "filename", "path", "filesize").iterator():
        key = (name, path)
        known[key] = None if key in known else (pk, size, pk in retry)
    return known


def known_archives() -> dict:
    """Каталоги каталога одним запросом — для arc_skip при полном скане:
    (cat_name, path) → cat_size, как их ищет findcat. Ключ с несколькими
    записями — AMBIGUOUS: такой архив скан проверяет через arc_skip, как раньше."""
    known: dict = {}
    for name, path, size in Catalog.objects.values_list("cat_name", "path", "cat_size").iterator():
        key = (name, path)
        known[key] = AMBIGUOUS if key in known else size
    return known


AMBIGUOUS = object()


def cat_key(cat_name: str) -> tuple:
    """Ключ каталога, как его ищет findcat."""
    return os.path.split(cat_name)[1][:SIZE_CAT_CATNAME], cat_name[:SIZE_CAT_PATH]


def book_ids_by_path() -> dict:
    """path → id книг с этим путём (у книг из архива path — путь архива)."""
    by_path: dict = {}
    for pk, path in Book.objects.values_list("id", "path").iterator():
        by_path.setdefault(path, []).append(pk)
    return by_path


MARK_FOUND_CHUNK = 500


def mark_found(ids) -> None:
    """Книги найдены сканом (avail=2) — одним UPDATE на порцию, как
    findbook(setavail=1) по одной."""
    ids = list(ids)
    for i in range(0, len(ids), MARK_FOUND_CHUNK):
        Book.objects.filter(id__in=ids[i:i + MARK_FOUND_CHUNK]).update(avail=2)


def findbook(name: str, path: str, setavail=0) -> Book | None:
    # Здесь специально не делается проверка avail, т.к. если удаление было логическим,
    # а книга была восстановлена в своем старом месте
    # то произойдет восстановление записи об этой книги а не добавится новая
    scan_logger.info(f"Checking book {name} metadata in database")
    scan_logger.debug(f"Book path = {path}")
    scan_logger.debug(f"Set available = {setavail}")
    try:
        book = Book.objects.get(
            filename=name[:SIZE_BOOK_FILENAME], path=path[:SIZE_BOOK_PATH]
        )
    except Book.DoesNotExist:
        scan_logger.info("Book not found in database")
        book = None

    if book and setavail:
        scan_logger.info("Updating book availability in database")
        book.avail = 2
        book.save()

    return book


def addbook(
    name, path, cat, exten, title, annotation, docdate, lang, size=0, archive=0
):
    """Добавление книги в коллекцию"""
    book = Book.objects.create(
        filename=name[:SIZE_BOOK_FILENAME],
        path=path[:SIZE_BOOK_PATH],
        catalog=cat,
        filesize=size,
        format=exten.lower()[:SIZE_BOOK_FORMAT],
        title=title[:SIZE_BOOK_TITLE],
        search_title=title.upper()[:SIZE_BOOK_TITLE],
        annotation=p(annotation, SIZE_BOOK_ANNOTATION),
        annotation_checked=True,
        docdate=docdate[:SIZE_BOOK_DOCDATE],
        lang=lang[:SIZE_BOOK_LANG],
        cat_type=archive,
        avail=2,
        lang_code=getlangcode(title),
    )
    # Владельцы новой записи — владельцы её файла (docs/multiuser-design.md).
    ownership.link_book(book)
    return book


def refreshbook(book, title, annotation, size):
    """Обновить у книги то, что читается из файла: файл на диске изменился."""
    book.title = title[:SIZE_BOOK_TITLE]
    book.search_title = title.upper()[:SIZE_BOOK_TITLE]
    book.lang_code = getlangcode(title)
    if annotation:
        book.annotation = p(annotation, SIZE_BOOK_ANNOTATION)
    book.filesize = size
    book.annotation_checked = True
    book.save(update_fields=["title", "search_title", "lang_code", "annotation", "filesize",
                             "annotation_checked"])


def addauthor(full_name):
    author, created = Author.objects.get_or_create(
        full_name=full_name[:SIZE_AUTHOR_NAME],
        defaults={
            "search_full_name": full_name.upper()[:SIZE_AUTHOR_NAME],
            "lang_code": getlangcode(full_name),
        },
    )
    return author


def addbauthor(book, author):
    ba = bauthor(book=book, author=author)
    ba.save()


_CORRUPTED_GENRE_PLACEHOLDER_RE = re.compile(r'^\?+$')


def _sanitize_genre_subsection(raw: str) -> str:
    """Жанр в метаданных некоторых старых FB2-файлов испорчен на уровне
    исходника — `<genre>??????????</genre>` (старый конвертер не смог
    записать кириллицу и подставил литеральные '?'). Такой код не находится
    в genres.xml и раньше попадал в "Unknown genre" КАК ЕСТЬ — панель
    жанров в fb2parser показывала его отдельной, нечитаемой категорией
    ("??????????": N) вместо "Unknown genre" (docs/quality-roadmap.md,
    баг №76 — тот же артефакт, что и баг №44/75, здесь в реальном
    OPDS-сканере, а не в fb2parser-инструментах).
    """
    if _CORRUPTED_GENRE_PLACEHOLDER_RE.match(raw.strip()):
        return str(unknown_genre)
    return raw


def addgenre(genre):
    # TODO: функция addgenre используется только в sopdscan
    genre_code = genre[:SIZE_GENRE]

    # Уже сопоставлялся раньше (не важно, успешно или в Unknown) — переиспользуем.
    try:
        return Genre.objects.get(genre=genre_code)
    except Genre.DoesNotExist:
        pass

    # Единственный источник классификации — дерево genres.xml (FB2Parser).
    # iexact ненадёжен для кириллицы в SQLite (UPPER() только ASCII), поэтому
    # сравниваем в Python по уже приведённому к lower() имени узла.
    genre_lower = genre_code.lower()
    section, subsection = _get_genres_xml_lookup().get(genre_lower, (None, None))
    if section is not None:
        obj, _ = Genre.objects.get_or_create(
            genre=genre_code,
            defaults={"section": section, "subsection": subsection},
        )
        return obj

    # Не найден в genres.xml — помещаем в Unknown genre как есть.
    obj, _ = Genre.objects.get_or_create(
        genre=genre_code,
        defaults={
            "section": unknown_genre,
            "subsection": _sanitize_genre_subsection(genre[:SIZE_GENRE_SUBSECTION]),
        },
    )
    return obj


def addgenre_from_folder(folder_name: str) -> Genre:
    """Жанр по имени папки 1-го уровня библиотеки (genre/author/...), а не по
    внутренним тегам FB2-файла — библиотека организована так, что верхняя
    папка уже И ЕСТЬ жанр книги, и должна быть источником истины, даже если
    теги файла отсутствуют, устарели или книгу просто переложили в другую
    папку. Имя папки используется как есть, без сверки с genres.xml."""
    folder_name = (folder_name or "").strip(strip_symbols) or str(unknown_genre)
    genre_code = folder_name[:SIZE_GENRE]
    try:
        return Genre.objects.get(genre=genre_code)
    except Genre.DoesNotExist:
        pass
    obj, _ = Genre.objects.get_or_create(
        genre=genre_code,
        defaults={"section": folder_name[:SIZE_GENRE_SECTION], "subsection": ""},
    )
    return obj


def addbgenre(book, genre):
    # TODO: функция addbgenre используется только в sopdscan
    bg = bgenre(book=book, genre=genre)
    bg.save()


def addseries(ser):
    # TODO: addseries используется только в sopdscan
    series, created = Series.objects.get_or_create(
        ser=ser[:SIZE_SERIES],
        defaults={
            "search_ser": ser.upper()[:SIZE_SERIES],
            "lang_code": getlangcode(ser),
        },
    )
    return series


def addbseries(book, ser, ser_no):
    # TODO: addbseries используется только в sopdscan
    bs = bseries(book=book, ser=ser, ser_no=ser_no)
    bs.save()


