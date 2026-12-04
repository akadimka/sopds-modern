# -*- coding: utf-8 -*-

import datetime
import logging
import os
import re
import time
import zipfile

from django.utils.translation import gettext as _

from book_tools.format import create_bookfile
from book_tools.format.util import MAX_BOOK_FILE_SIZE, strip_symbols
from opds_catalog import inpx_parser, opdsdb
from opds_catalog.models import Book
from opds_catalog.sopds_config import sopds_cfg as config

# Книга известна каталогу и не изменилась (opdsScanner._existing_book).
_UNCHANGED = object()


class opdsScanner:
    def __init__(self, logger=None):
        if logger:
            self.logger = logger
        else:
            self.logger = logging.getLogger("scanner")
        self.init_stats()

    def init_stats(self) -> None:
        """Сброс статистических параметров"""
        self.t1 = datetime.timedelta(seconds=time.time())
        self.t2 = self.t1
        self.t3 = self.t1
        self.books_added = 0
        self.books_skipped = 0
        self.books_refreshed = 0
        self.books_deleted = 0
        self.arch_scanned = 0
        self.arch_skipped = 0
        self.bad_archives = 0
        self.bad_books = 0
        self.books_in_archives = 0
        # Полный скан: книги каталога, загруженные одним запросом
        # (opdsdb.known_books), и найденные на диске — avail=2 порциями.
        self._known = None
        self._found = []
        # Полный скан: архивы каталога и книги по пути архива — для пропуска
        # неизменившихся zip без запросов (_arc_skip).
        self._archives = None
        self._ids_by_path = None
        # Настройки, нужные на каждую книгу, — один раз на обход (scan_path):
        # каждое обращение к config проверяет время изменения двух файлов
        # настроек, а книг десятки тысяч.
        self._snap = None

    def log_options(self) -> None:
        """Вывод в лог параметров контекста запуска сканера"""
        # TODO: Вынести это в вызывающий код
        self.logger.info(" ***** Starting sopds-scan...")
        self.logger.debug("OPTIONS SET")
        if config.SOPDS_ROOT_LIB is not None:
            self.logger.debug("root_lib = %s" % config.SOPDS_ROOT_LIB)
        if config.SOPDS_FB2TOEPUB is not None:
            self.logger.debug("fb2toepub = %s" % config.SOPDS_FB2TOEPUB)
        if config.SOPDS_FB2TOMOBI is not None:
            self.logger.debug("fb2tomobi = %s" % config.SOPDS_FB2TOMOBI)
        if config.SOPDS_TEMP_DIR is not None:
            self.logger.debug("temp_dir = %s" % config.SOPDS_TEMP_DIR)
        if config.SOPDS_FB2SAX is not None:
            self.logger.info("FB2SAX = %s" % config.SOPDS_FB2SAX)

    def log_stats(self) -> None:
        """Вывод в лог статистики работы сканера"""
        # TODO: Вынести это в вызывающий код
        self.t2 = datetime.timedelta(seconds=time.time())
        self.logger.info("Books added      : " + str(self.books_added))
        self.logger.info("Books skipped    : " + str(self.books_skipped))
        self.logger.info("Books refreshed  : " + str(self.books_refreshed))
        self.logger.info("Bad books        : " + str(self.bad_books))
        if config.SOPDS_DELETE_LOGICAL:
            self.logger.info("Books deleted    : " + str(self.books_deleted))
        else:
            self.logger.info("Books DB entries deleted : " + str(self.books_deleted))
        authors_del, genres_del, series_del = getattr(self, "orphans_deleted", (0, 0, 0))
        self.logger.info(
            f"Orphan entries deleted : authors={authors_del} genres={genres_del} series={series_del}"
        )
        self.logger.info("Books in archives: " + str(self.books_in_archives))
        self.logger.info("Archives scanned : " + str(self.arch_scanned))
        self.logger.info("Archives skipped : " + str(self.arch_skipped))
        self.logger.info("Bad archives     : " + str(self.bad_archives))

        t = self.t2 - self.t1
        seconds = t.seconds % 60
        minutes = ((t.seconds - seconds) // 60) % 60
        hours = t.seconds // 3600
        self.logger.info(
            "Time estimated:"
            + str(hours)
            + " hours, "
            + str(minutes)
            + " minutes, "
            + str(seconds)
            + " seconds."
        )

    def scan_path(self, root_dir) -> None:
        """Обойти root_dir и обработать найденные файлы (inpx/zip/книги).

        Тело обхода не зависит от того, с какого каталога начат os.walk —
        все относительные пути (processfile/processzip/processinpx) считаются
        от config.SOPDS_ROOT_LIB, а не от root_dir. Поэтому этот метод одинаково
        годится и для полного скана всей библиотеки (см. scan_all), и для
        точечного пересканирования одной "грязной" подпапки (см. sopds_watch).

        В отличие от scan_all(), НЕ трогает avail_check_prepare/
        books_del_phisical/cleanup_orphan_entities — вызывающий код сам решает,
        в каком объёме (вся библиотека или один путь) применять эту bookkeeping-логику.
        """
        outer = self._snap is None
        if outer:
            self._snap = (config.SOPDS_ROOT_LIB, config.SOPDS_BOOK_EXTENSIONS.split(),
                          config.SOPDS_ZIPSCAN, config.SOPDS_INPX_ENABLE)
        try:
            self._walk(root_dir)
        finally:
            self._flush_found()
            if outer:
                self._snap = None

    def _root_and_extensions(self):
        if self._snap is not None:
            return self._snap[0], self._snap[1]
        return config.SOPDS_ROOT_LIB, config.SOPDS_BOOK_EXTENSIONS.split()

    def _walk(self, root_dir) -> None:
        _root_lib, _extensions, zipscan, inpx_enable = self._snap
        self.logger.debug(f"ZipScan: {zipscan}")
        for full_path, dirs, files in os.walk(root_dir, followlinks=True):
            # Если разрешена обработка inpx, то при нахождении inpx обрабатываем его и прекращаем обработку текущего каталога
            if inpx_enable:
                inpx_files = [
                    inpx for inpx in files if re.match(".*(.inpx|.INPX)$", inpx)
                ]
                # Пропускаем обработку файлов в текущем каталоге, если найдены inpx
                if inpx_files:
                    for inpx_file in inpx_files:
                        file = os.path.join(full_path, inpx_file)
                        self.processinpx(inpx_file, full_path, file)
                    continue

            for name in files:
                file = os.path.join(full_path, name)
                (n, e) = os.path.splitext(name)
                if e.lower() == ".zip":
                    if zipscan:
                        self.logger.info(f"Process zip file {file}")
                        self.processzip(name, full_path, file)
                else:
                    self.logger.info("Process regular file {file}")
                    file_size = os.path.getsize(file)
                    try:
                        self.processfile(name, full_path, file, None, 0, file_size)
                    except Exception as err:
                        self.logger.error(f"Skipping broken file {file}: {err}")

    def _flush_found(self) -> None:
        if self._found:
            opdsdb.mark_found(self._found)
            self._found = []

    def _arc_skip(self, rel_file, zsize) -> int:
        """Как opdsdb.arc_skip: архив не изменился (размер тот же) — его книги
        помечаются найденными (пачкой, _flush_found), сканировать не надо;
        возвращает число книг (0 — сканировать). При полном скане — по
        словарям known_archives/book_ids_by_path, без запросов."""
        if self._archives is None:
            return opdsdb.arc_skip(rel_file, zsize)
        size = self._archives.get(opdsdb.cat_key(rel_file))
        if size is opdsdb.AMBIGUOUS:
            return opdsdb.arc_skip(rel_file, zsize)
        if size is None or size != zsize:
            return 0                     # архива нет в каталоге или он изменился
        ids = self._ids_by_path.get(rel_file) or []
        self._found.extend(ids)
        if len(self._found) >= opdsdb.MARK_FOUND_CHUNK:
            self._flush_found()
        return len(ids)

    def _existing_book(self, name, rel_path, file_size):
        """Книга каталога для файла: None — новая; _UNCHANGED — известна и
        перечитывать нечего (только пометка «найдена»); иначе — запись Book.

        При полном скане ответ берётся из словаря known_books без запросов;
        нет в словаре (или ключ неоднозначен) — findbook, как раньше."""
        known = self._known.get(opdsdb.book_key(name, rel_path)) if self._known is not None else None
        if known is None:
            return opdsdb.findbook(name, rel_path, 1)
        pk, size, retry_annotation = known
        self._found.append(pk)
        if len(self._found) >= opdsdb.MARK_FOUND_CHUNK:
            self._flush_found()
        if (file_size and size != file_size) or retry_annotation:
            # Запись могли удалить после known_books — тогда как раньше.
            return Book.objects.filter(pk=pk).first() or opdsdb.findbook(name, rel_path, 1)
        return _UNCHANGED

    def scan_all(self):
        """Запуск сканирования библиотеки"""
        self.init_stats()
        self.log_options()
        self.inp_cat = None
        self.zip_file = None
        self.rel_path = None

        opdsdb.avail_check_prepare()
        self._known = opdsdb.known_books()
        self._archives = opdsdb.known_archives()
        self._ids_by_path = opdsdb.book_ids_by_path()
        try:
            self.scan_path(config.SOPDS_ROOT_LIB)
        finally:
            self._known = self._archives = self._ids_by_path = None

        guard = opdsdb.deletion_guard(config.SOPDS_ROOT_LIB)
        if guard:
            # Библиотека недоступна / пропала большая её часть — скорее
            # отвалился диск или сетевая папка, чем книги удалены: записи и
            # рейтинги не трогаем (с физическим удалением их было бы не вернуть).
            self.logger.warning(f"Books deletion skipped: {guard}")
            self.books_deleted = 0
        elif config.SOPDS_DELETE_LOGICAL:
            self.books_deleted = opdsdb.books_del_logical()
        else:
            self.books_deleted = opdsdb.books_del_phisical()
        self.orphans_deleted = opdsdb.cleanup_orphan_entities()

        self.log_stats()

    def inpskip_callback(self, inpx, inp_file, inp_size) -> int:
        """Проверка необходимости обработки найденного inxp файла
        :inpx: найденный файл
        :inp_file:
        :inp_size: размер inp файла

        :returns: 0 если файл требуется обработать, 1 если обработка не требуется
        """
        self.rel_path = os.path.relpath(
            os.path.join(inpx, inp_file), config.SOPDS_ROOT_LIB
        )

        if config.SOPDS_INPX_SKIP_UNCHANGED and opdsdb.inp_skip(
            self.rel_path, inp_size
        ):
            self.logger.info(f"INP metafile {inp_file} not changed, skipping.")
            result = 1
        else:
            self.inp_cat = opdsdb.addcattree(self.rel_path, opdsdb.CAT_INPX, inp_size)
            self.logger.info(
                f"INP metafile {inp_file} stored as catalog {self.inp_cat}"
            )
            result = 0

        return result

    def inpx_callback(self, inpx, inp, meta_data):
        self.logger.info(f"Append book {meta_data[inpx_parser.sTitle]} to database")
        name = "%s.%s" % (
            meta_data[inpx_parser.sFile],
            meta_data[inpx_parser.sExt],
        )

        lang = meta_data[inpx_parser.sLang].strip(strip_symbols)
        title = meta_data[inpx_parser.sTitle].strip(strip_symbols)
        annotation = ""
        docdate = meta_data[inpx_parser.sDate].strip(strip_symbols)

        rel_path_current = os.path.join(self.rel_path, meta_data[inpx_parser.sFolder])
        self.logger.debug(f"Library book path is {rel_path_current}")
        if opdsdb.findbook(name, rel_path_current, 1) is None:
            self.logger.info(f"Book {name} is new, store to database")
            cat = opdsdb.addcattree(rel_path_current, opdsdb.CAT_INP)
            book = opdsdb.addbook(
                name,
                rel_path_current,
                cat,
                meta_data[inpx_parser.sExt],
                title,
                annotation,
                docdate,
                lang,
                meta_data[inpx_parser.sSize],
                opdsdb.CAT_INP,
            )
            self.books_added += 1
            self.books_in_archives += 1
            self.logger.debug("Book " + rel_path_current + "/" + name + " Added ok.")

            for a in meta_data[inpx_parser.sAuthor]:
                author = opdsdb.addauthor(a.replace(",", " "))
                opdsdb.addbauthor(book, author)

            for g in meta_data[inpx_parser.sGenre]:
                opdsdb.addbgenre(book, opdsdb.addgenre(g.lower().strip(strip_symbols)))

            for s in meta_data[inpx_parser.sSeries]:
                ser = opdsdb.addseries(s.strip())
                opdsdb.addbseries(book, ser, 0)

    def processinpx(self, name, full_path, file):
        self.logger.info(f"Start processing INPX file {name}")
        self.logger.debug(f"Full path =  {full_path}")

        rel_file = os.path.relpath(file, config.SOPDS_ROOT_LIB)
        inpx_size = os.path.getsize(file)
        if config.SOPDS_INPX_SKIP_UNCHANGED and opdsdb.inpx_skip(rel_file, inpx_size):
            self.logger.info(f"INPX file {file} is not changed. Skipping")
        else:
            self.logger.info(f"Create catalog for INPX file {file}")
            opdsdb.addcattree(rel_file, opdsdb.CAT_INPX, inpx_size)
            inpx = inpx_parser.Inpx(file, self.inpx_callback, self.inpskip_callback)
            # FIXME: Неизвестные атрибуты inpx_parser
            inpx.INPX_TEST_ZIP = config.SOPDS_INPX_TEST_ZIP
            inpx.INPX_TEST_FILES = config.SOPDS_INPX_TEST_FILES
            inpx.parse()

    def processzip(self, name, full_path, file):
        self.logger.info(f"Start processing zipfile {name}")
        self.logger.debug(f"File directory: {full_path}")
        self.logger.debug(f"Full file path: {file}")
        rel_file = os.path.relpath(file, self._root_and_extensions()[0])
        zsize = os.path.getsize(file)
        if self._arc_skip(rel_file, zsize):
            self.arch_skipped += 1
            self.logger.info(f"Skip ZIP archive {rel_file}. Already scanned.")
        else:
            # TODO:Обработка файлов в ФС должна быть описана в одном месте
            self.logger.info(f"Process ZIP archive {rel_file}")
            zip_process_error = 0
            try:
                z = zipfile.ZipFile(file, "r", allowZip64=True)
                filelist = z.namelist()
                cat = opdsdb.addcattree(rel_file, opdsdb.CAT_ZIP, zsize)
                for n in filelist:
                    try:
                        file_size = z.getinfo(n).file_size
                        if file_size > MAX_BOOK_FILE_SIZE:
                            self.logger.warning(
                                f"Skip '{n}' in ZIP file '{file}': declares {file_size} "
                                f"bytes uncompressed (> {MAX_BOOK_FILE_SIZE}), looks like a zip bomb"
                            )
                            continue
                        bookfile = z.open(n)
                        self.processfile(
                            n, file, bookfile, cat, opdsdb.CAT_ZIP, file_size
                        )
                        bookfile.close()
                    except zipfile.BadZipFile as e:
                        self.logger.warning(
                            f"Error processing  book file '{n}' in ZIP file '{file}': {e}"
                        )
                        zip_process_error = 1
                z.close()
                if not zip_process_error:
                    # Архив изменился (fb2parser поправил теги, пересжал) —
                    # новый размер в каталог: иначе arc_skip считает его
                    # изменившимся на каждом полном скане и разбирает снова
                    # (на зеркале 2026-12-04 — 1 348 архивов каждый раз).
                    opdsdb.set_cat_size(cat, zsize)
                self.arch_scanned += 1
            except zipfile.BadZipFile as e:
                self.logger.error(
                    f"Error while read ZIP archive. File {file} corrupt: {e}"
                )
                zip_process_error = 1
            self.bad_archives += zip_process_error

    def processfile(self, name, full_path, file, cat, archive=0, file_size=0):
        self.logger.info(f"Start processing file {name}")
        self.logger.debug(f"File directory: {full_path}")
        self.logger.debug(f"File path: {file}")
        self.logger.debug(f"Catalog type: {cat}")
        self.logger.debug(f"Archive: {archive}")
        self.logger.debug(f"File size: {file_size}")
        (n, e) = os.path.splitext(name)
        root_lib, extensions = self._root_and_extensions()
        if e.lower() in extensions:
            rel_path = os.path.relpath(full_path, root_lib)
            self.logger.debug(f"Attempt to add book {rel_path}/{name}")
            try:
                existing_book = self._existing_book(name, rel_path, file_size)
                if existing_book is _UNCHANGED:
                    pass
                elif existing_book is not None and file_size and existing_book.filesize != file_size:
                    # Файл на месте, но изменился (fb2parser поправил теги и т.п.) —
                    # название и аннотация в каталоге перечитываются из файла.
                    self.logger.info(f"Book {name} changed on disk, refreshing metadata")
                    try:
                        book_data = create_bookfile(file, name)
                    except Exception as err:
                        book_data = None
                        self.logger.warning(f"Could not refresh metadata for {name}: {err}")
                    if book_data:
                        title = book_data.title.strip(strip_symbols) if book_data.title else n
                        ann = book_data.description or ""
                        if isinstance(ann, bytes):
                            ann = ann.decode("utf-8")
                        opdsdb.refreshbook(existing_book, title, ann.strip(strip_symbols), file_size)
                        self.books_refreshed += 1
                elif (existing_book is not None and not existing_book.annotation
                      and not existing_book.annotation_checked):
                    # Книга уже в БД, но аннотация пустая и нынешним разборщиком
                    # не читалась — попробуем один раз; нет в файле — больше не
                    # перечитываем (до изменения файла).
                    self.logger.info(f"Book {name} exists without annotation, refreshing metadata")
                    try:
                        book_data = create_bookfile(file, name)
                        if book_data and book_data.description:
                            ann = book_data.description
                            if isinstance(ann, bytes):
                                ann = ann.decode("utf-8")
                            ann = ann.strip(strip_symbols)
                            if ann:
                                existing_book.annotation = ann[:10000]
                                self.logger.info(f"Updated annotation for {name}")
                    except Exception as err:
                        self.logger.warning(f"Could not refresh annotation for {name}: {err}")
                    existing_book.annotation_checked = True
                    existing_book.save(update_fields=["annotation", "annotation_checked"])
                if existing_book is None:
                    self.logger.info(f"Book {name} is new")
                    if archive == 0:
                        self.logger.info(f"Add new catalog {rel_path}")
                        cat = opdsdb.addcattree(rel_path, archive)

                    try:
                        self.logger.info(f"Extracting book metadata from {name}")
                        book_data = create_bookfile(file, name)
                    except Exception as err:
                        book_data = None
                        self.logger.error(
                            f"{rel_path} - {name} book parse error, skipping. Error was: {err}"
                        )
                        self.bad_books += 1

                    # TODO: объект BookData должен сам выполнять валидацию своих полей при создании
                    if book_data:
                        lang = (
                            book_data.language_code.strip(strip_symbols)
                            if book_data.language_code
                            else ""
                        )
                        title = (
                            book_data.title.strip(strip_symbols)
                            if book_data.title
                            else n
                        )
                        annotation = book_data.description or ""
                        annotation = (
                            annotation.strip(strip_symbols)
                            if isinstance(annotation, str)
                            else annotation.decode("utf8").strip(strip_symbols)
                        )
                        docdate = book_data.docdate or ""

                        self.logger.info(f"Store book '{name}' metainfo in database")
                        book = opdsdb.addbook(
                            name,
                            rel_path,
                            cat,
                            e[1:],
                            title,
                            annotation,
                            docdate,
                            lang,
                            file_size,
                            archive,
                        )
                        self.books_added += 1

                        if archive != 0:
                            self.books_in_archives += 1
                        self.logger.info(
                            f"Book {rel_path}/{name}  metadata successfully writed to database."
                        )

                        self.logger.info(
                            f"Store authors metadata for {name} in database"
                        )
                        # Author is taken from the folder structure (level 2: genre/author/...)
                        # Для книги из архива rel_path кончается именем самого
                        # zip — это не уровень папок: иначе «Жанр/сборник.zip»
                        # давал автора «сборник.zip».
                        folder_rel = os.path.dirname(rel_path) if archive else rel_path
                        path_parts = [p for p in folder_rel.replace("\\", "/").split("/") if p not in ("", ".")]
                        author_name = path_parts[1] if len(path_parts) >= 2 else _("Unknown author")
                        self.logger.debug(f"Author from path: {author_name}")
                        author = opdsdb.addauthor(author_name)
                        self.logger.debug(f"Link {book} to {author}")
                        opdsdb.addbauthor(book, author)
                        self.logger.info("Authors metadata stored succesfully")

                        self.logger.info(
                            f"Store genres metadata for {name} in database"
                        )
                        # Жанр берётся из папки 1-го уровня (genre/author/...), а не
                        # из тегов FB2 — папка авторитетнее: библиотека организована
                        # по жанровым папкам, и переименование папки должно менять
                        # жанр книг внутри неё даже если теги файла не совпадают.
                        genre_folder = path_parts[0] if path_parts and path_parts[0] not in ("", ".") else None
                        genre = opdsdb.addgenre_from_folder(genre_folder)
                        opdsdb.addbgenre(book, genre)
                        self.logger.info("Genres metadata stored successfully")

                        # FIXME: series_info определяется только по наличию названия серии, номер в серии устанавливается в 0 если не указан
                        if book_data.series_info:
                            ser = opdsdb.addseries(book_data.series_info["title"])
                            ser_no = book_data.series_info["index"] or "0"
                            ser_no = int(ser_no) if ser_no.isdigit() else 0
                            opdsdb.addbseries(book, ser, ser_no)
                else:
                    self.books_skipped += 1
                    self.logger.info(f"Book {rel_path}/{name} already in database.")
            except UnicodeEncodeError as err:
                self.logger.error(
                    f"{rel_path} - {name} book UnicodeEncodeError error, skipping. Error was: {err}"
                )
                self.bad_books += 1
