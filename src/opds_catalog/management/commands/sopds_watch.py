"""Management command: sopds_watch

Демон реального времени для инкрементального обновления OPDS-каталога.

В отличие от sopds_scanner (полный os.walk() по всей библиотеке на каждый
прогон — не масштабируется на десятки тысяч файлов), sopds_watch:
  1. Один раз при старте делает полный scan_all() — переживает даунтайм
     демона (перезапуски/деплои), после которого что-то могло измениться
     без нашего ведома.
  2. Дальше следит за библиотекой через inotify (watchdog) и точечно
     пересобирает только реально изменившиеся папки, без полного обхода.

Ночной sopds-scan.service остаётся как есть — дешёвая страховка на случай
пропущенных событий (переполнение очереди inotify при экстремальном
всплеске, время простоя самого демона и т.п.), не заменяется этим демоном.

Запуск (аналогично sopds_scanner — под systemd, БЕЗ демонизации):
    python manage.py sopds_watch
"""
import logging
import os
import threading
import time

from django.core.management.base import BaseCommand
from django.db import connection, connections, transaction

from opds_catalog import opdsdb
from opds_catalog.sopds_config import sopds_cfg as config


def _dedup_nested(dirs) -> list:
    """Убрать из набора папки, вложенные в другие папки того же набора —
    их всё равно пересоберёт обход родительской папки."""
    ordered = sorted(dirs, key=len)
    result: list = []
    for d in ordered:
        if not any(d == kept or d.startswith(kept + os.sep) for kept in result):
            result.append(d)
    return result


def _split_scopes(d: str, root: str) -> list:
    """Разбить пересканируемую папку на части, у каждой — своя транзакция
    (баг №163).

    Папка без собственных файлов (корень библиотеки, папка жанра) заменяется
    своими подпапками — рекурсивно, пока не дойдём до папок с книгами. Плюс
    подпапки (и архивы), которые есть в каталоге, но пропали с диска: их
    книги должна снять books_del_scoped, а обход существующих подпапок их не
    увидит. Папка с файлами, пустая или несуществующая — одна часть.
    """
    if not os.path.isdir(d):
        return [d]
    try:
        entries = list(os.scandir(d))
    except OSError:
        return [d]
    if any(e.is_file(follow_symlinks=False) for e in entries):
        return [d]
    subdirs = sorted(e.path for e in entries if e.is_dir(follow_symlinks=False))
    if not subdirs:
        return [d]
    scopes: list = []
    for sub in subdirs:
        scopes.extend(_split_scopes(sub, root))
    scopes.extend(_vanished_children(d, root, {os.path.basename(s) for s in subdirs}))
    return scopes


def _vanished_children(d: str, root: str, present: set) -> list:
    """Подпапки/архивы папки d, у которых в каталоге есть книги, а на диске их нет."""
    from opds_catalog.models import Book

    rel = os.path.relpath(d, root)
    prefix = "" if rel == "." else rel + os.sep
    # с учётом регистра (баг №165): «Allig_Eri» и «Allig_eri» — разные папки
    books = Book.objects.filter(opdsdb.path_under_q(rel)) if prefix else Book.objects.all()
    names = set()
    for path in books.values_list("path", flat=True).iterator():
        rest = path[len(prefix):]
        # «.» — книги прямо в корне: часть «корень» снова была бы всей
        # библиотекой; их снимет полный скан.
        if rest and rest != ".":
            names.add(rest.split(os.sep, 1)[0])
    return [os.path.join(d, n) for n in sorted(names - present)]


class LibraryDirtyTracker:
    """Копит "грязные" (изменившиеся) папки библиотеки между вызовами take_ready().

    Обработчики событий watchdog вызываются в отдельном потоке observer'а и
    не должны трогать БД напрямую (см. docstring модуля) — они только
    отмечают путь как грязный. Реальная пересборка происходит в отдельном
    потоке-воркере, батчем, после того как поток событий "утихнет".
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._dirty: set[str] = set()
        self._last_event = 0.0

    def mark(self, path: str, is_directory: bool) -> None:
        from fb2parser_core.sync_lock import LIBRARY_LOCK_NAME

        # Общая блокировка в корне библиотеки обновляется раз в минуту, пока
        # идёт синхронизация или чистка: это не книга — иначе корень библиотеки
        # был бы «грязным» каждую минуту, а очередь никогда не утихала бы.
        # Обновляется она через временный «.sopds-sync.lock.<pid>.tmp» и
        # переименование — его тоже пропускаем (2026-11-26: корень пересканировался
        # каждые ~2 минуты синхронизации, 12 тыс. транзакций подряд, и запись
        # владельцев и рейтингов падала с «database is locked»).
        if not is_directory and os.path.basename(path).startswith(LIBRARY_LOCK_NAME):
            return
        d = path if is_directory else os.path.dirname(path)
        with self._lock:
            self._dirty.add(d)
            self._last_event = time.monotonic()

    def take_ready(self, quiet_seconds: float):
        """Вернуть накопленные грязные папки, если события не приходили
        последние quiet_seconds — иначе None (ещё не "утихло")."""
        with self._lock:
            if self._dirty and time.monotonic() - self._last_event >= quiet_seconds:
                snapshot, self._dirty = self._dirty, set()
                return snapshot
            return None


def _make_event_handler(tracker: LibraryDirtyTracker):
    from watchdog.events import FileSystemEventHandler

    class _LibraryEventHandler(FileSystemEventHandler):
        def on_created(self, event):
            tracker.mark(event.src_path, event.is_directory)

        def on_modified(self, event):
            # «Изменилась папка» приходит вместе с событиями о том, что в ней
            # создано/удалено/переименовано, — те и так помечают нужное. Сама по
            # себе она пересканировала бы папку целиком (новая папка автора —
            # вся «Фантастика», файл блокировки — вся библиотека).
            if event.is_directory:
                return
            tracker.mark(event.src_path, event.is_directory)

        def on_deleted(self, event):
            tracker.mark(event.src_path, event.is_directory)

        def on_moved(self, event):
            tracker.mark(event.src_path, event.is_directory)
            tracker.mark(event.dest_path, event.is_directory)

    return _LibraryEventHandler()


class Command(BaseCommand):
    help = "Real-time incremental library watcher (inotify) — replaces periodic full scans."

    def handle(self, *args, **options):
        from watchdog.observers import Observer

        from opds_catalog.sopdscan import opdsScanner

        scanner = opdsScanner()

        self.stdout.write(f"Startup: full reconciliation scan of {config.SOPDS_ROOT_LIB} ...")
        self._reconnect_if_needed()
        scanner.scan_all()
        self.stdout.write(
            f"Startup scan complete: added={scanner.books_added} "
            f"deleted={scanner.books_deleted} skipped={scanner.books_skipped}"
        )
        # Разбудить фетчеры рейтингов сразу, если стартовый скан нашёл новые
        # книги — без этого им пришлось бы ждать своего собственного
        # 24-часового idle-цикла. Тот же приём, что у ручной кнопки "Scan
        # library" в веб-UI (см. sopds_web_backend.views._run_sopds_scan) —
        # раньше он был подключён только там; ни этот демон, ни ночной
        # sopds-scan.service новые книги фетчерам не анонсировали вообще.
        if scanner.books_added:
            from opds_catalog.ratings_fetchers import poke_fetchers_for_new_books
            poke_fetchers_for_new_books()
        # Индекс библиотеки для дублей по тексту неполон (первое построение,
        # новая версия отпечатка, прерванное построение) — строится в фоне
        # отдельным процессом, а не во время первой синхронизации
        # (docs/text-duplicates-design.md, «Индекс»). Только на машине с папкой
        # наблюдения: на зеркале он не нужен.
        try:
            from fb2parser_web.fb2parser_bridge import ensure_index_build
            if ensure_index_build():
                self.stdout.write("Library text index is incomplete: building it in the background")
        except Exception as exc:
            self.stderr.write(f"Library text index check failed: {exc}")

        tracker = LibraryDirtyTracker()
        observer = Observer()
        observer.schedule(_make_event_handler(tracker), config.SOPDS_ROOT_LIB, recursive=True)
        observer.start()
        self.stdout.write(f"Watching {config.SOPDS_ROOT_LIB} for changes...")

        try:
            self._flush_loop(tracker, scanner)
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            observer.stop()
            observer.join()

    def _reconnect_if_needed(self) -> None:
        # Тот же приём, что и в sopds_scanner.py: долгоживущий процесс может
        # унаследовать неиспользуемое соединение к БД.
        if connection.connection and not connection.is_usable():
            del connections._connections.default

    def _flush_loop(self, tracker: LibraryDirtyTracker, scanner) -> None:
        while True:
            time.sleep(2)
            quiet_seconds = config.SOPDS_WATCH_DEBOUNCE_SECONDS
            dirty = tracker.take_ready(quiet_seconds)
            if not dirty:
                continue
            try:
                self._flush(_dedup_nested(dirty), scanner)
            except Exception:
                # Ловим здесь любую ошибку, до которой не добрался per-directory
                # try/except ниже (например саму database is locked, которая
                # рвёт transaction.atomic() целиком) — демон не должен падать и
                # терять inotify-подписку из-за одной неудачной пересборки.
                # Папки, не попавшие в этот батч, останутся "грязными" и будут
                # подхвачены следующим успешным циклом, а страховкой на случай
                # если и это не поможет остаётся ночной sopds-scan.service.
                logging.getLogger(__name__).exception(
                    "Flush of dirty folders failed, will retry on next change"
                )

    def _flush(self, dirs: list, scanner) -> None:
        if not os.path.isdir(config.SOPDS_ROOT_LIB):
            # Пропала вся библиотека (диск/сетевая папка) — не повод удалять
            # книги «исчезнувших» папок (см. opdsdb.deletion_guard); сверку
            # сделает следующий полный скан.
            self.stdout.write(f"Library {config.SOPDS_ROOT_LIB} is not available — rescan skipped")
            return
        self._reconnect_if_needed()
        self.stdout.write(f"Rescanning {len(dirs)} changed folder(s)...")
        books_added_before = scanner.books_added
        for d in dirs:
            if not os.path.isdir(d):
                # Папка целиком исчезла (переименована/удалена) — всё
                # равно нужно пройти books_del_scoped ниже,
                # scan_path() по несуществующему пути просто ничего не найдёт.
                self.stdout.write(f"  {d} (папка больше не существует)")
            else:
                self.stdout.write(f"  {d}")
            scopes = _split_scopes(d, config.SOPDS_ROOT_LIB)
            if len(scopes) > 1:
                self.stdout.write(f"    по частям: {len(scopes)}")
            for scope in scopes:
                # Своя транзакция на каждую часть (баг №163): одна на весь
                # набор папок держала базу минутами — на сервере 2 при первой
                # индексации (вся библиотека — одна «папка») 15 минут, сайт не
                # отвечал; при сжатии (№161) другие процессы не могли писать.
                try:
                    with transaction.atomic():
                        rel_path = os.path.relpath(scope, config.SOPDS_ROOT_LIB)
                        opdsdb.avail_check_prepare_scoped(rel_path)
                        if os.path.isdir(scope):
                            scanner.scan_path(scope)
                        opdsdb.books_del_scoped(rel_path, config.SOPDS_DELETE_LOGICAL)
                except OSError:
                    # Файл/папка исчезли между inotify-событием и этим
                    # пересканом (например их как раз переименовывает
                    # синхронизация fb2parser) — гонка, не баг; просто
                    # пропускаем эту папку, её подхватит следующий цикл.
                    logging.getLogger(__name__).exception(
                        f"Skipping {scope}: race with a concurrent filesystem change"
                    )
        with transaction.atomic():
            opdsdb.cleanup_orphan_entities()
        # Та же логика, что при стартовом скане выше — новые книги от точечных
        # inotify-пересканов иначе никогда не анонсируются фетчерам рейтингов.
        # books_added — кумулятивный счётчик на всё время жизни scanner (см.
        # sopdscan.py), поэтому сравниваем со значением до этого батча.
        if scanner.books_added > books_added_before:
            from opds_catalog.ratings_fetchers import poke_fetchers_for_new_books
            poke_fetchers_for_new_books()
