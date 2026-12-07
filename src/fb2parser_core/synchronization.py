#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Synchronization Service - Move and organize FB2 files into library structure.

Handles:
- CSV generation from last_scan_path
- Duplicate detection (author + series + title)
- Folder structure creation (genre/author/series/)
- File movement to library_path
- Database recording
- Empty folder cleanup
- Progress reporting and statistics
"""

import hashlib
import html as _html_mod
import os
import re
import shutil
import sqlite3
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import ownership_hooks, text_fingerprint
from .fb2_utils import (
    decode_mislabeled_utf8,
    fb2_body_text,
    long_path,
    norm_encoding,
    read_fb2_bytes,
    replace_control_chars,
    set_xml_encoding,
    write_fb2_bytes,
)
from .fb2_utils import has_fb2_files as _has_fb2_util
from .library_memory import index_progress_text, is_book_file, read_many
from .logger import Logger
from .path_safety import is_within
from .regen_csv import RegenCSVService
from .settings_manager import SettingsManager

# Символы, недопустимые в имени файла/папки на Windows.
_ILLEGAL_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*]')

# Лимит файловой системы на ОДИН компонент пути, в байтах UTF-8 — тот же
# класс ограничения, что и SynchronizationService._MAX_NAME_BYTES для имени
# файла (см. _shorten_filename_for_path_limit), но применяется раньше, к
# самим именам папок (жанр/автор/серия/подсерия).
_MAX_PATH_COMPONENT_BYTES = 255


def _sanitize_path_component(value: str, fallback: str) -> str:
    """Убрать недопустимые для Windows-путей символы из сегмента пути.

    Реальный случай (docs/quality-roadmap.md, баг №44): жанр в метаданных
    некоторых FB2-файлов оказался буквально испорчен на уровне ИСХОДНОГО
    файла — `<genre>??????????</genre>` (10 литеральных '?', вероятно
    старый конвертер не смог записать кириллицу и подставил заполнитель).
    `_build_folder_structure()`/`_move_files()` использовали такое значение
    НАПРЯМУЮ как имя папки → `target_dir.mkdir()` падал с WinError 123
    ("синтаксическая ошибка в имени файла... "), и ВСЯ синхронизация
    (даже не связанные с этим файлом записи) останавливалась с ошибкой.
    Здесь недопустимые символы вырезаются; если после этого сегмент пуст
    (как в случае "??????????" → '') — используется fallback.
    """
    cleaned = _ILLEGAL_PATH_CHARS_RE.sub('', replace_control_chars(value)).strip().strip('.')
    return cleaned or fallback


def _shorten_path_component(value: str) -> str:
    """Укоротить ОДИН сегмент пути (жанр/автор/серия/подсерия), если он сам
    превышает лимит байт файловой системы на компонент — независимо от
    MAX_PATH и от количества символов (кириллица — 2 байта на символ).

    Реальный случай: антологии со множеством соавторов конкатенируют ВСЕ
    имена через запятую в одно имя папки автора ("Абрамович Евгений,
    Артемьев Михаил, ... Хмелева Наталья" — 17 имён, 274 символа / 499
    байт UTF-8) — `target_dir.mkdir()` падал с WinError 123 ещё на уровне
    самой папки автора, до того как дело доходило до имени файла внутри
    неё (которое уже отдельно защищено — см. _shorten_filename_for_path_limit).
    """
    if len(value.encode('utf-8')) <= _MAX_PATH_COMPONENT_BYTES:
        return value
    keep = len(value)
    while keep > 1 and len((value[:keep].rstrip(' .,') + '…').encode('utf-8')) > _MAX_PATH_COMPONENT_BYTES:
        keep -= 1
    return value[:keep].rstrip(' .,') + '…'


# Постоянный (не-эфемерный, в отличие от JobState-кэша) список файлов,
# которые пользователь явно попросил больше не помечать как "требует
# сверки" (см. reconciliation_notes ниже и fb2parser_web.views
# sync_reconciliation_resolve, действие "Пропустить"). Ключ — относительный
# incoming_file_path (тот же, что в reconciliation_notes и что использует
# _move_files() для сборки source_file = last_scan_path / file_path), так
# что запись остаётся валидной, пока файл физически не переместили/не
# удалили — а любое из ЭТИХ действий и так снимает файл с рассмотрения.
_RECONCILIATION_SKIP_PATH = Path(__file__).parent / '.reconciliation_skip.json'


def _load_reconciliation_skip_set() -> set:
    try:
        import json
        with open(_RECONCILIATION_SKIP_PATH, encoding='utf-8') as f:
            return set(json.load(f))
    except Exception:
        return set()


def _add_to_reconciliation_skip_set(file_path: str) -> None:
    import json
    skip = _load_reconciliation_skip_set()
    skip.add(file_path)
    # Ошибку записи не глотаем: иначе интерфейс сообщал «отложено», а пара
    # всплывала снова на следующей синхронизации.
    with open(_RECONCILIATION_SKIP_PATH, 'w', encoding='utf-8') as f:
        json.dump(sorted(skip), f, ensure_ascii=False, indent=2)


_CREATE_BOOKS_SQL = """
    CREATE TABLE IF NOT EXISTS books (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        author TEXT,
        author_source TEXT,
        series TEXT,
        series_source TEXT,
        series_number TEXT DEFAULT '',
        subseries TEXT DEFAULT '',
        title TEXT,
        file_path TEXT UNIQUE,
        file_hash TEXT,
        genre TEXT,
        added_date TEXT,
        updated_date TEXT,
        last_sync_check TEXT
    )
"""

# Вставка записи библиотеки; запись с тем же file_path — обновление (баг №143).
_UPSERT_BOOK_SQL = """
    INSERT INTO books (
        author, author_source, series, series_source,
        series_number, subseries, title, file_path, file_hash, genre,
        added_date, updated_date, last_sync_check
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(file_path) DO UPDATE SET
        author = excluded.author,
        author_source = excluded.author_source,
        series = excluded.series,
        series_source = excluded.series_source,
        series_number = excluded.series_number,
        subseries = excluded.subseries,
        title = excluded.title,
        file_hash = excluded.file_hash,
        genre = excluded.genre,
        updated_date = excluded.updated_date,
        last_sync_check = excluded.last_sync_check
"""


def _ensure_books_table(cursor) -> None:
    cursor.execute(_CREATE_BOOKS_SQL)
    try:
        cursor.execute("ALTER TABLE books ADD COLUMN series_number TEXT DEFAULT ''")
    except Exception:
        pass  # Column already exists


class SynchronizationService:
    """Service for synchronizing FB2 library into organized structure."""
    
    def __init__(self, config_path: str = 'config.json'):
        """Initialize the service.
        
        Args:
            config_path: Path to config.json
        """
        self.config_path = Path(config_path)
        self.settings = SettingsManager(config_path)
        self.logger = Logger()
        self.csv_service = RegenCSVService(config_path)
        
        # Get paths from config
        self.library_path = Path(self.settings.get_library_path())
        _last = self.settings.get_last_scan_path()
        self.last_scan_path = Path(_last) if _last else None
        
        # Database is in project root, not in library
        self.db_path = Path(__file__).parent / '.library_cache.db'
        
        # Log callback for UI integration
        self.log_callback = None
        # «Стоп» во время переноса файлов: перенос прерывается после текущего
        # файла, но запись в БД и чистка папок доводятся до конца (см. synchronize).
        self._stop_requested = False
        # Если задан (fb2parser_core.pending_compile.PendingCompile), папка
        # автора записывается в него при переносе первой книги — чтобы
        # автокомпиляцию можно было доделать, даже если этот процесс до неё
        # не доживёт (баг №150).
        self.pending_compile = None
        # Индекс библиотеки (fb2parser_core.library_memory.LibraryMemory) для
        # проверки дублей по тексту (docs/text-duplicates-design.md). Задают
        # ручная синхронизация и автосинхронизация; не задан — проверки нет.
        self.memory = None
        # Входящие книги «полнее, чем в библиотеке» (тот же автор/серия/
        # название, текста больше) — им положено заменить книгу библиотеки,
        # проверка по тексту их не трогает.
        self._fuller_paths: set = set()
        # Решение человека «заменить книгу библиотеки пришедшей» («Входящие»,
        # сверка автора): входящий путь → путь книги в библиотеке. Такая
        # входящая не держится на сверке и не проверяется по тексту; после
        # переноса книга библиотеки удаляется, владельцы и отзывы переходят.
        self.replace_library: Dict[str, str] = {}
        
        # Statistics tracking
        # Смешанные значения (счётчики, списки заметок, множества путей).
        self.stats: Dict[str, Any] = {
            'files_moved': 0,
            'duplicates_found': 0,
            'duplicates_deleted': 0,
            'duplicates_other_authors': 0,
            # Удалены, потому что тот же текст уже есть в библиотеке (или
            # входит в книгу библиотеки) — docs/text-duplicates-design.md.
            'duplicates_by_text': 0,
            'compilation_deletions': 0,
            'folders_deleted': 0,
            'errors': 0,
            'total_files': 0,
            'start_time': None,
            'end_time': None,
            # Папки genre/author в БИБЛИОТЕКЕ, куда реально перемещён хотя бы
            # один файл за этот прогон — используется вызывающим кодом (см.
            # fb2parser_web.views._run_sync_thread), чтобы ограничить
            # последующий проход авто-компиляции только затронутыми авторами,
            # а не сканировать всю библиотеку целиком.
            'touched_author_dirs': set(),
            # Файлы, для которых найдено loose-совпадение с уже существующей
            # записью библиотеки под другим (но пересекающимся) автором —
            # баг №72 доп., docs/quality-roadmap.md. Не тронуты автоматически,
            # ждут ручной сверки.
            'reconciliation_notes': [],
            # Серии, у томов которых разные жанры: см. _unify_series_genres().
            'genre_unified_notes': [],
            'genre_conflict_notes': [],
            'moved_books': [],
            'text_duplicate_notes': [],
            # Книги библиотеки, вошедшие целиком в новую (сборник при томах,
            # полное издание) — удалены или оставлены, потому что их читают.
            'library_inside_notes': [],
            'library_inside_removed': 0,
            # Проверка по тексту пропущена: индекс библиотеки строится в фоне
            # ({done, total, since}); перенесённые книги проверятся после.
            'text_check_skipped': None,
        }
    
    def _log(self, msg: str):
        """Log message using callback or logger.
        
        Args:
            msg: Message to log
        """
        if self.log_callback:
            self.log_callback(msg)
        else:
            self.logger.log(msg)
        
    def sync_database_with_library(self, log_callback: Optional[Callable] = None, 
                                   progress_callback: Optional[Callable] = None) -> Dict:
        """Synchronize database with actual library structure.
        
        Removes entries for files that physically no longer exist in the library.
        Call this at application startup to clean up orphaned database records.
        
        Args:
            log_callback: Function(message_str) for logging messages to UI
            progress_callback: Function(current, total, status_str) for progress updates
            
        Returns:
            Dictionary with statistics {'deleted': count, 'checked': count}
        """
        self.log_callback = log_callback
        
        self._log("=" * 60)
        self._log("СИНХРОНИЗАЦИЯ БД С БИБЛИОТЕКОЙ (удаление orphaned записей)")
        self._log("=" * 60)
        
        stats = {'deleted': 0, 'checked': 0, 'errors': 0}
        
        try:
            if not self.db_path.exists():
                self._log(f"БД не найдена: {self.db_path} - синхронизация не требуется")
                return stats
            
            if not self.library_path.exists():
                self._log(f"Папка библиотеки не найдена: {self.library_path}")
                return stats
            
            conn = sqlite3.connect(str(self.db_path))
            cursor = conn.cursor()
            
            # Read all book entries
            cursor.execute("SELECT id, file_path, author, series, title FROM books")
            rows = cursor.fetchall()
            
            total_rows = len(rows)
            self._log(f"Проверка {total_rows} записей в БД...")
            
            if progress_callback:
                progress_callback(0, total_rows, "Проверка БД...")
            
            deleted_ids = []
            
            for i, row in enumerate(rows):
                record_id, file_path, author, series, title = row
                stats['checked'] += 1
                
                # Progress update
                if progress_callback and i % max(1, total_rows // 10) == 0:
                    progress_callback(i, total_rows, f"Проверка записей БД ({i}/{total_rows})")
                
                # Check if file physically exists
                full_path = self.library_path / file_path
                
                if not full_path.exists():
                    deleted_ids.append(record_id)
                    stats['deleted'] += 1
            
            # Delete orphaned records
            if deleted_ids:
                placeholders = ','.join(['?' for _ in deleted_ids])
                cursor.execute(f"DELETE FROM books WHERE id IN ({placeholders})", deleted_ids)
                
                if progress_callback:
                    progress_callback(len(deleted_ids), len(deleted_ids), 
                                    "Удаление orphaned записей...")
                
                self._log(f"Удалено orphaned записей: {len(deleted_ids)}")
                conn.commit()
            
            conn.close()
            
            self._log(f"Синхронизация БД завершена: "
                     f"проверено {stats['checked']}, удалено {stats['deleted']}")
            self._log("=" * 60)
            
            if progress_callback:
                progress_callback(100, 100, "БД синхронизирована")
            
        except Exception as e:
            self._log(f"ОШИБКА при синхронизации БД: {str(e)}")
            import traceback
            self._log(f"Stacktrace: {traceback.format_exc()}")
            stats['errors'] += 1
        
        return stats
    
    def synchronize(self, progress_callback: Optional[Callable] = None,
                    log_callback: Optional[Callable] = None,
                    allowed_folders: Optional[set] = None,
                    hold_files: Optional[set] = None) -> Dict:
        """Execute full synchronization process.
        
        Args:
            progress_callback: Function(current, total, status_str) for progress updates
            log_callback: Function(message_str) for logging messages to UI
            allowed_folders: папки внутри last_scan_path, которые синхронизировать
            hold_files: файлы (пути относительно last_scan_path, как
                record.file_path), которые остаются на месте нетронутыми —
                автосинхронизация так придерживает книги, жанр которых ещё
                не решён (docs/watch-folder-autosync-design.md)
            
        Returns:
            Dictionary with statistics
        """
        self.stats['start_time'] = datetime.now()
        self.log_callback = log_callback  # Store for use in other methods

        if not self.last_scan_path:
            self._log("⚠ Папка для сканирования не задана. Выберите папку на главном экране и повторите.")
            return self.stats

        self._log("=" * 60)
        self._log("НАЧАЛО СИНХРОНИЗАЦИИ")
        self._log("=" * 60)
        self._log(f"Library path: {self.library_path}")
        self._log(f"Last scan path: {self.last_scan_path}")
        self._log(f"DB path: {self.db_path}")
        
        try:
            # Step 0: Cleanup orphaned database entries
            if progress_callback:
                progress_callback(1, 100, "Очистка БД от orphaned записей")
            
            self._log("Шаг 0: Очистка БД от orphaned записей")
            
            def db_cleanup_progress(current, total, status):
                """Progress callback for DB cleanup."""
                if progress_callback:
                    progress_callback(1 + (current / max(total, 1) * 3), 100, status)
            
            db_cleanup = self.sync_database_with_library(
                log_callback=log_callback,
                progress_callback=db_cleanup_progress
            )
            self._log(f"  Удалено orphaned записей: {db_cleanup['deleted']}")
            
            # Step 1: Generate CSV
            if progress_callback:
                progress_callback(5, 100, "Генерация CSV из исходной папки")
            
            # Передаём allowed_folders прямо в пайплайн — Precache и Pass1
            # сканируют только выбранные папки, а не всю work_dir.
            _filter = {Path(p).resolve() for p in allowed_folders} if allowed_folders else None
            records = self._generate_csv_data(progress_callback, filter_paths=_filter)
            if _filter:
                self._log(f"Пайплайн ограничен {len(_filter)} папками с жанром")

            self.stats['total_files'] = len(records)

            if not records:
                if progress_callback:
                    progress_callback(10, 100, "Нет файлов для обработки")
                self._log("Синхронизация: нет файлов в разрешённых папках")
                return self.stats
            
            # Step 2: Deduplicate by compilation (compilations win over single volumes)
            if progress_callback:
                progress_callback(13, 100, "Дедупликация: компиляции vs одиночные тома")

            records, compilation_deletions = self._deduplicate_by_compilation(
                records, progress_callback
            )
            self.stats['compilation_deletions'] = len(compilation_deletions)
            if compilation_deletions:
                self._log(f"  Компиляционная дедупликация: удалено {len(compilation_deletions)} одиночных томов")
                self._delete_records_and_files(compilation_deletions, self.last_scan_path)

            # После дедупликации: если для (автор, серия) в итоге остался РОВНО
            # один compilation-файл с известным диапазоном, начинающимся с 1 —
            # это уже вся серия целиком, других томов/фрагментов не осталось.
            # find_groups()/auto_compile_library() такую "группу" из 1 файла
            # не видят вовсе (минимум 2 файла для группы) и никогда её не
            # переименуют — файл так и остался бы под СВОИМ исходным именем
            # без автора/суффикса серии (напр. "Времена. Книги 1-10.fb2"
            # вместо "Лисина Александра - Времена (Ноналогия).fb2", реальный
            # случай, найденный после того как дедупликация выше стала верно
            # убирать фрагменты/дубликаты). Строим финальное имя здесь же —
            # мы ТОЧНО знаем полный диапазон (это единственный источник).
            #
            # Баг №109 (продолжение): не требуем confident=True от
            # _classify_record здесь. Confident=False означает "диапазон
            # угадан по ключевому слову (Трилогия/Тетралогия/…), а не по
            # явному числу" — _classify_record's docstring поясняет, что
            # это ненадёжно ТОЛЬКО при СРАВНЕНИИ с другим файлом той же
            # серии (совпадающий угаданный диапазон не доказывает
            # одинаковый контент). Здесь файл ЕДИНСТВЕННЫЙ в своём (автор,
            # серия) — сравнивать не с чем, риск неприменим. Реальный
            # случай: уже готовые скачанные омнибусы "Страж. Тетралогия.fb2"
            # / "Ветер и искры. Тетралогия.fb2" — их собственный
            # <sequence> не содержит number=, только слово "Тетралогия" в
            # названии — без этого послабления они остаются без префикса
            # автора в имени файла навсегда (auto-compile их тоже никогда
            # не тронет — группы из одного файла не существует).
            self._sole_full_compilation_paths = set()
            _series_buckets: Dict[Tuple[str, str], List] = {}
            for rec in records:
                a = (rec.proposed_author or '').strip()
                s = (rec.proposed_series or '').strip()
                if a and s:
                    _series_buckets.setdefault((a.lower(), s.lower()), []).append(rec)
            for bucket_recs in _series_buckets.values():
                if len(bucket_recs) != 1:
                    continue
                _kind, _vols, _conf = self._classify_record(bucket_recs[0])
                if _kind == 'compilation' and _vols and min(_vols) <= 1:
                    self._sole_full_compilation_paths.add(bucket_recs[0].file_path)

            # Step 3: Build folder structure and detect duplicates
            if progress_callback:
                progress_callback(15, 100, "Анализ дубликатов")
            
            folder_structure, reconciliation_notes = self._build_folder_structure(records, progress_callback)
            self.stats['reconciliation_notes'] = reconciliation_notes
            if reconciliation_notes:
                self._log(
                    f"⚠ {len(reconciliation_notes)} файлов требуют ручной сверки автора "
                    f"(см. docs/quality-roadmap.md, баг №72 доп.) — оставлены нетронутыми "
                    f"в исходной папке, не перемещены и не удалены."
                )

            # Step 3b: та же книга под другим именем, автором, в другой
            # папке или внутри сборника — по тексту (docs/text-duplicates-design.md).
            text_notes = self._drop_text_duplicates(records, folder_structure, set(hold_files or ()),
                                                    progress_callback, reconciliation_notes)
            self.stats['text_duplicate_notes'] = text_notes

            genre_unified_notes, genre_conflict_notes = self._unify_series_genres(folder_structure)
            self.stats['genre_unified_notes'] = genre_unified_notes
            self.stats['genre_conflict_notes'] = genre_conflict_notes

            # Step 4: Move files and track successfully moved
            if progress_callback:
                progress_callback(50, 100, "Перемещение файлов в библиотеку")

            # Файлы, требующие ручной сверки или выбора жанра серии, не должны
            # попасть в _move_files — там любая запись без записи в
            # folder_structure трактуется как "дубликат, уже в БД" и физически
            # УДАЛЯЕТСЯ. Здесь это не так: мы намеренно не приняли решение,
            # файл должен остаться на месте.
            _needs_reconciliation = {n['incoming_file_path'] for n in reconciliation_notes}
            _needs_reconciliation |= {
                f['file_path'] for n in genre_conflict_notes for f in n['files']
            }
            unknown_genre_notes = self.stats.get('unknown_genre_notes') or []
            if unknown_genre_notes:
                self._log(
                    f"⚠ {len(unknown_genre_notes)} файлов: жанра нет в списке жанров — "
                    f"оставлены в исходной папке, назначьте им жанр."
                )
            _needs_reconciliation |= {n['file_path'] for n in unknown_genre_notes}
            _needs_reconciliation |= set(hold_files or ())
            # Дубли по тексту уже удалены (или не удалились — тогда остаются на месте).
            _needs_reconciliation |= {n['file_path'] for n in text_notes}
            _records_to_move = [r for r in records if r.file_path not in _needs_reconciliation]
            _source_of = {id(r): r.file_path for r in _records_to_move}

            self._stop_requested = False
            moved_records = self._move_files(_records_to_move, folder_structure, progress_callback)
            # Что куда переехало (источник → библиотека) — для журнала
            # автосинхронизации и сводки новинок.
            self.stats['moved_books'] = [
                {
                    'source': _source_of[id(r)],
                    'path': r.file_path,
                    'author': r.proposed_author,
                    'series': r.proposed_series,
                    'title': r.file_title,
                }
                for r in moved_records
            ]

            if getattr(self, '_text_check_skipped', False) and self.memory is not None:
                self.memory.add_unchecked(Path(m['path']).as_posix() for m in self.stats['moved_books'])

            self._log(f"Всего перемещено: {len(moved_records)} файлов")
            self._log(f"Готово к внесению в БД: {len(moved_records)} записей")

            # Перенос начат — запись в БД и чистка папок доводятся до конца даже
            # при «Стоп»: иначе в библиотеке остались бы книги, о которых база
            # не знает. Остановка срабатывает после них.
            def _finishing(current, total, status):
                if progress_callback:
                    try:
                        progress_callback(current, total, status)
                    except InterruptedError:
                        self._stop_requested = True

            # Step 5: Update database with moved files
            _finishing(80, 100, "Обновление базы данных")

            self._update_database(moved_records, _finishing)

            # Step 5a: замены книг библиотеки, решённые человеком.
            self.stats['replaced_library_notes'] = self._replace_library_books(
                [(_source_of[id(r)], r) for r in moved_records if id(r) in _source_of])

            # Step 5b: книги библиотеки, которые целиком вошли в новые
            # (docs/text-duplicates-design.md, решение пользователя 2026-12-02).
            self.stats['library_inside_notes'] = self._drop_library_books_inside_new(moved_records, _finishing)

            # Step 6: Cleanup empty folders
            _finishing(90, 100, "Очистка пустых папок")

            self._cleanup_empty_folders(filter_paths=_filter)

            if self._stop_requested:
                self.stats['end_time'] = datetime.now()
                self._log(f"⏹ Остановлено пользователем: перенесено {len(moved_records)} файлов, "
                          "остальные остались в исходной папке.")
                raise InterruptedError("Остановлено пользователем")

            if progress_callback:
                progress_callback(100, 100, "Синхронизация завершена")
            
            self.stats['end_time'] = datetime.now()
            
            # Log summary statistics
            self._log("")
            self._log("=" * 60)
            self._log("ИТОГОВАЯ СТАТИСТИКА:")
            self._log(f"  Файлов перемещено: {self.stats['files_moved']}")
            self._log(f"  Дубликатов (по БД) найдено и удалено: {self.stats['duplicates_found']}")
            self._log(f"  Одиночных томов удалено по компиляциям: {self.stats.get('compilation_deletions', 0)}")
            self._log(f"  Дублей по тексту удалено: {self.stats.get('duplicates_by_text', 0)}")
            self._log(f"  Книг библиотеки, вошедших в новые, удалено: {self.stats.get('library_inside_removed', 0)}")
            self._log(f"  Папок удалено: {self.stats['folders_deleted']}")
            self._log(f"  Ошибок: {self.stats['errors']}")
            self._log("=" * 60)
            
            return self.stats
            
        except InterruptedError:
            self.stats['end_time'] = datetime.now()
            self._log("⏹ Синхронизация остановлена пользователем")
            raise
        except Exception as e:
            self._log(f"ОШИБКА при синхронизации: {str(e)}")
            import traceback
            self._log(f"Stacktrace: {traceback.format_exc()}")
            self.stats['errors'] += 1
            self.stats['end_time'] = datetime.now()
            self._log("=" * 60)
            raise
    
    def _generate_csv_data(self, progress_callback: Optional[Callable] = None,
                           filter_paths=None) -> List:
        """Generate CSV data from last_scan_path without saving to file.

        Args:
            progress_callback: Function(current, total, status_str) for progress
            filter_paths: Optional set of absolute Path objects — only these folders
                          are scanned by Precache and Pass1. None = scan everything.

        Returns:
            List of BookRecord objects
        """
        self._log(f"Генерация CSV из: {self.last_scan_path}")
        self._log(f"Путь существует: {self.last_scan_path.exists()}")
        if filter_paths:
            self._log(f"Фильтр папок: {len(filter_paths)} папок")

        try:
            records = self.csv_service.generate_csv(
                str(self.last_scan_path),
                output_csv_path=None,
                progress_callback=progress_callback,
                filter_paths=filter_paths
            )
            
            self._log(f"CSV сгенерирован: {len(records)} записей")
            for i, record in enumerate(records[:5]):  # Log first 5 records
                self._log(f"  [{i+1}] {record.proposed_author} | {record.file_title}")
            if len(records) > 5:
                self._log(f"  ... и ещё {len(records) - 5} записей")
            
            return records
            
        except Exception as e:
            self._log(f"Ошибка при генерации CSV: {str(e)}")
            import traceback
            self._log(f"Stacktrace: {traceback.format_exc()}")
            raise
    
    @staticmethod
    def _author_tokens(name: str) -> set:
        """Токены имени автора для нестрогого (loose) сравнения — та же
        логика, что и в `pass4_consensus.py` (баг №72): слова длиной >2,
        в нижнем регистре, ё→е. Используется, чтобы отличить "тот же
        автор, но с уточнённым списком соавторов" от буквально другого
        человека, не сравнивая строки автора побуквенно.
        """
        return {
            t.lower().replace('ё', 'е')
            for t in re.split(r'[\s,;]+', name or '') if len(t) > 2
        }

    def _existing_author_variant(self, genre: str, author: str) -> str:
        """Имя существующей папки автора в жанре с теми же словами в другом
        порядке (баг №178), иначе `author`. Несколько таких папок — не решаем,
        кроме одного случая: у `author` знак на краю слова («Эльба .Ирина»), а
        папка без такого знака одна — она (решение пользователя 2026-10-28)."""
        library = getattr(self, 'library_path', None)
        if not library:
            return author
        cache = self.__dict__.setdefault('_author_variants_cache', {})
        if genre not in cache:
            by_key: Dict[str, list] = {}
            try:
                for d in (Path(library) / genre).iterdir():
                    if d.is_dir():
                        by_key.setdefault(self._word_set_key(d.name), []).append(d.name)
            except OSError:
                pass
            cache[genre] = by_key
        found = cache[genre].get(self._word_set_key(author), [])
        noisy = RegenCSVService._AUTHOR_EDGE_NOISE_RE

        def _has_noise(name: str) -> bool:
            return any(noisy.search(w) for w in name.split())

        clean = [f for f in found if not _has_noise(f)]
        if _has_noise(author) and len(clean) == 1:
            return clean[0]
        if author in found or len(found) != 1:
            return author
        return found[0]

    def _existing_coauthor_folder(self, genre: str, author: str, series: str) -> str:
        """Папка соавторов, где `author` — один из авторов и уже лежит серия
        `series`, если у самого `author` такой серии нет; иначе `author`.

        Соавторская книга приходила то под парой соавторов, то под одним из
        них (имя в исходной папке, метаданные) и ложилась второй раз — в
        папку одиночного автора (2026-11-06: 34 книги в Фантастике, почти все
        — синхронизация с ПК, у которого в своей БД нет книг, положенных
        сервером). Смотрим не в БД, а в саму библиотеку: книга идёт к паре
        соавторов, дальше — обычная проверка имени (_resolve_target_collision):
        копия — дубликат, полнее — заменяет. Несколько подходящих папок пар —
        не решаем."""
        library = getattr(self, 'library_path', None)
        if not library or not series or ',' in author:
            return author
        genre_dir = Path(library) / genre
        if (genre_dir / author / series).is_dir():
            return author
        cache = self.__dict__.setdefault('_coauthor_dirs_cache', {})
        if genre not in cache:
            dirs = []
            try:
                dirs = [d.name for d in genre_dir.iterdir() if d.is_dir() and ',' in d.name]
            except OSError:
                pass
            cache[genre] = dirs
        key = self._word_set_key(author)
        found = [d for d in cache[genre]
                 if any(self._word_set_key(n) == key for n in d.split(','))
                 and (genre_dir / d / series).is_dir()]
        return found[0] if len(found) == 1 else author

    def _existing_child_variant(self, parent: Path, name: str) -> str:
        """Имя уже существующей подпапки `parent`, совпадающей с `name` без
        учёта регистра и «ё», иначе `name`. Точное совпадение — сразу `name`;
        несколько вариантов — не решаем (`name`). Linux различает регистр, и
        «Тайный город» ложился рядом с «Тайный Город» отдельной серией."""
        try:
            if (parent / name).is_dir() or not parent.is_dir():
                return name
            key = self._norm_text(name)
            found = [d.name for d in parent.iterdir() if d.is_dir() and self._norm_text(d.name) == key]
        except OSError:
            return name
        return found[0] if len(found) == 1 else name

    @staticmethod
    def _word_set_key(name: str) -> str:
        return ' '.join(sorted(re.findall(r'\w+', (name or '').lower().replace('ё', 'е'))))

    @staticmethod
    def _norm_text(s: str) -> str:
        return (s or '').strip().lower().replace('ё', 'е')

    def _get_existing_entries_detailed(self) -> list:
        """Детальные записи БД (id, author, series, subseries, title,
        file_path) — для loose-сопоставления (баг №72 доп., docs/quality-
        roadmap.md): точный дубль по (author, series, title) уже
        обрабатывает `_get_existing_entries()`; этот метод даёт данные,
        нужные, чтобы ЗАМЕТИТЬ случай "та же серия/книга, но автор
        уточнён/расширен эвристикой после этого прогона" — и НЕ создать
        по нему молчаливый дубликат в библиотеке.
        """
        rows = []
        try:
            if not self.db_path.exists():
                return rows
            conn = sqlite3.connect(str(self.db_path))
            cursor = conn.cursor()
            cursor.execute("SELECT id, author, series, subseries, title, file_path FROM books")
            for row in cursor.fetchall():
                rows.append({
                    'id': row[0], 'author': row[1] or '', 'series': row[2] or '',
                    'subseries': row[3] or '', 'title': row[4] or '', 'file_path': row[5] or '',
                })
            conn.close()
        except Exception as e:
            self._log(f"Ошибка при чтении детальных записей БД: {str(e)}")
        return rows

    def _build_folder_structure(
        self,
        records: List,
        progress_callback: Optional[Callable] = None
    ) -> Tuple[Dict, List]:
        """Build folder structure and detect duplicates.

        Args:
            records: List of BookRecord objects
            progress_callback: Progress callback function

        Returns:
            Tuple (folder_structure, reconciliation_notes):
            - folder_structure: file_path -> (genre, author, display_root, series, subseries)
              для файлов, которые нужно переместить как обычно. display_root —
              организационная папка-обёртка (баг №109/п.1, record.series_display_root),
              обычно пустая.
            - reconciliation_notes: список записей (баг №72 доп.), для
              которых найдено совпадение по (серия, title) с УЖЕ лежащей
              в библиотеке книгой другого, но пересекающегося по токенам
              автора — например, "Барчук Павел" в БД против только что
              вычисленного "Барчук Павел, Ларин Павел". Автоматически
              НЕ перемещаем и НЕ удаляем такой файл (это создало бы либо
              дубликат в библиотеке, либо потерю данных, если совпадение
              окажется ошибочным) — оставляем как есть в исходной папке
              и сообщаем, что нужна ручная сверка/перенос старой записи.
        """
        self._log("Построение структуры папок")
        self._fuller_paths = set()

        folder_structure = {}
        duplicates = defaultdict(list)
        reconciliation_notes: List[Dict] = []
        # Книги, жанр которых не из списка жанров, — остаются в исходной
        # папке (см. _library_genre); synchronize() не даёт _move_files их удалить.
        unknown_genre_notes: List[Dict] = []
        self.stats['unknown_genre_notes'] = unknown_genre_notes
        _reconciliation_skip = _load_reconciliation_skip_set()
        _replace_library = getattr(self, 'replace_library', None) or {}

        # Check database for existing entries
        existing_entries = self._get_existing_entries()
        self._log(f"Существующих записей в БД: {len(existing_entries)}")

        # Индекс для loose-сопоставления: (series_norm, title_norm) -> [записи БД]
        _detailed_entries = self._get_existing_entries_detailed()
        _loose_index: Dict[Tuple[str, str], list] = defaultdict(list)
        for _entry in _detailed_entries:
            _key = (self._norm_text(_entry['series']), self._norm_text(_entry['title']))
            _loose_index[_key].append(_entry)
        
        # Debug: Log first few existing entries
        if existing_entries:
            entries_list = list(existing_entries)[:5]
            for entry in entries_list:
                self._log(f"  БД содержит: {entry[0]} | {entry[1]} | {entry[2]}")
            if len(existing_entries) > 5:
                self._log(f"  ... и ещё {len(existing_entries) - 5} записей")
        else:
            self._log("  (БД пуста или очищена)")
        
        new_files_count = 0
        duplicate_files_count = 0
        
        for i, record in enumerate(records):
            # Progress update
            if progress_callback and i % 10 == 0:
                progress_callback(15 + (i / len(records) * 35), 100, 
                                f"Анализ файла {i+1}/{len(records)}")
            
            # Extract metadata
            # Баг №109 (продолжение): author_folder_root — стабильное имя
            # авторской папки для всей folder_dataset-группы (см. PASS4
            # "Widened N folder_dataset authors..."), не зависящее от того,
            # у КАКОГО конкретно файла метаданные подтверждают соавторство
            # (у файла с неполными метаданными proposed_author уже мог
            # остаться узким — только имя файла/теги в FB2 это видят, папка
            # физического пути — нет, чтобы вся серия лежала в ОДНОЙ папке).
            author = (getattr(record, 'author_folder_root', '') or '').strip() \
                or record.proposed_author or "Неизвестный автор"
            series, subseries = self._split_series(record.proposed_series or "")
            title = record.file_title or Path(record.file_path).stem
            # Баг №109/п.1: display_root — организационная папка-обёртка
            # (напр. "Мир Вальдиры"), которую regen_csv намеренно не включил
            # в proposed_series (чтобы не смешать нумерацию независимых
            # серий внутри неё), но которую нужно сохранить на диске как
            # физическую группировку при переносе в библиотеку.
            display_root = (getattr(record, 'series_display_root', '') or '').strip()

            primary_genre = self._library_genre(record.metadata_genre or '')
            if not primary_genre:
                self._log(
                    f"  [{i+1}] ЖАНР НЕ ИЗ СПИСКА: {record.file_path} — "
                    f"«{record.metadata_genre or ''}». Не перемещаю — назначьте жанр."
                )
                unknown_genre_notes.append({
                    'file_path': record.file_path,
                    'genre': record.metadata_genre or '',
                    'author': author,
                    'title': title,
                })
                continue

            # Защита от недопустимых для Windows-путей символов в значениях
            # ИЗ САМИХ ФАЙЛОВ (испорченные метаданные) — см. _sanitize_path_component.
            primary_genre = _sanitize_path_component(primary_genre, "Без жанра")
            author = _sanitize_path_component(author, "Неизвестный автор")
            series = _sanitize_path_component(series, "") if series else ""
            subseries = _sanitize_path_component(subseries, "") if subseries else ""
            display_root = _sanitize_path_component(display_root, "") if display_root else ""

            # Защита от превышения лимита ФС на один компонент пути (см.
            # _shorten_path_component) — актуально для автора, где список
            # соавторов антологии конкатенируется в одно длинное имя папки.
            primary_genre = _shorten_path_component(primary_genre)
            author = _shorten_path_component(author)
            series = _shorten_path_component(series) if series else ""
            subseries = _shorten_path_component(subseries) if subseries else ""
            display_root = _shorten_path_component(display_root) if display_root else ""

            # Баг №178: в библиотеке уже есть папка этого автора с теми же
            # словами в другом порядке («Flow Ascold» — латинские имена до
            # №176 переставлялись, а «Ascold Flow» — уже нет) — книга идёт
            # туда, а не в новую соседнюю папку (решение пользователя, вариант А).
            _variant = self._existing_author_variant(primary_genre, author)
            if _variant != author:
                self._log(f"  [{i+1}] Автор «{author}» → существующая папка «{_variant}»")
                if (record.proposed_author or '').strip() == author:
                    record.proposed_author = _variant
                author = _variant
            # Серия этого автора уже лежит у пары соавторов — туда же (2026-11-06).
            _pair = self._existing_coauthor_folder(primary_genre, author, series)
            if _pair != author:
                self._log(f"  [{i+1}] Серия «{series}» уже у соавторов «{_pair}» — книга туда же")
                if (record.proposed_author or '').strip() == author:
                    record.proposed_author = _pair
                author = _pair

            # Detect duplicates
            #
            # Баг №74: для многотомных изданий, где КАЖДЫЙ физический файл
            # несёт одно и то же общее заглавие всей работы в <book-title>
            # (например, все 12 файлов "Тысяча и одна ночь. В 12 томах"
            # называются в title идентично, различаясь только series_number
            # — самим номером тома), (author, series, title) без номера тома
            # у ВСЕХ 12 файлов совпадал с уже лежащим в библиотеке первым
            # томом — 11 остальных, различных по содержанию томов, считались
            # "уже есть в БД" и физически удалялись из staging как дубликаты,
            # даже не долетев до автокомпиляции, которая как раз должна была
            # объединить все 12 томов в один файл. См. docs/quality-roadmap.md.
            dup_key = (author, series, title, record.series_number or '')
            in_db = dup_key in existing_entries
            if in_db and self._fuller_than_library(record, dup_key):
                # Та же книга, но полнее лежащей в библиотеке — не дубликат:
                # дальше обычным путём, при совпадении имени заменит лежащую
                # (_resolve_target_collision). Раньше удалялась как «уже в БД»:
                # пока записи БД указывали на несжатые пути, после «Сжать» они
                # вычищались и проверка почти не срабатывала; с синхронизацией,
                # которая сразу сжимает, записи живые (2026-11-05).
                self._log(f"  [{i+1}] ПОЛНЕЕ, ЧЕМ В БИБЛИОТЕКЕ: {record.file_path} — не дубликат")
                self._fuller_paths.add(record.file_path)
                in_db = False

            if in_db:
                self._log(f"  [{i+1}] ДУБЛИКАТ: {author} | {series} | {title}")
                self._log(f"       Файл: {record.file_path}")
                duplicates[dup_key].append(record.file_path)
                self.stats['duplicates_found'] += 1
                duplicate_files_count += 1
                
                # Удаляем дубликат из файловой системы
                try:
                    file_to_delete = self.last_scan_path / record.file_path
                    if long_path(file_to_delete).exists():
                        os.unlink(long_path(str(file_to_delete)))
                        self._log("       ✓ Удален")
                        self.stats['duplicates_deleted'] = self.stats.get('duplicates_deleted', 0) + 1
                    else:
                        self._log("       ⚠️  Файл не найден для удаления")
                except Exception as e:
                    self._log(f"       ✗ Ошибка при удалении: {str(e)}")
                    self.stats['errors'] += 1
                continue

            # Loose-совпадение (баг №72 доп.): та же (серия, title) уже
            # лежит в библиотеке под ДРУГИМ, но пересекающимся по токенам
            # автором — например, автор был исправлен/расширен эвристикой
            # уже ПОСЛЕ того, как эта книга была синхронизирована ранее.
            # Точный dup_key не совпал (иначе мы бы не дошли досюда), но
            # создавать по этой книге ВТОРУЮ копию под новым именем автора
            # тоже неверно — библиотека задвоится. Не решаем автоматически
            # (см. docs/quality-roadmap.md) — оставляем файл нетронутым в
            # исходной папке и сообщаем, что нужна ручная сверка.
            if record.file_path in _reconciliation_skip or record.file_path in _replace_library:
                # Пользователь уже разобрал этот конкретный конфликт раньше
                # (см. sync_reconciliation_resolve, действие "Пропустить") —
                # не поднимаем его снова, файл идёт обычным новым путём
                # (как если бы loose-кандидатов не нашлось вовсе).
                self._log(
                    f"  [{i+1}] Пропущено из списка ранее разобранных сверок: {record.file_path}"
                )
                _loose_candidates = []
            else:
                _loose_key = (self._norm_text(series), self._norm_text(title))
                _loose_candidates = _loose_index.get(_loose_key, [])
            if _loose_candidates:
                _new_tokens = self._author_tokens(author)
                _matches = []
                for _cand in _loose_candidates:
                    _cand_tokens = self._author_tokens(_cand['author'])
                    if not _new_tokens or not _cand_tokens:
                        continue
                    if _new_tokens == _cand_tokens:
                        continue  # тот же автор — это уже точный dup_key выше, сюда не попал бы
                    # Асимметричное включение (как в баге №72): один набор
                    # токенов — строгое подмножество другого. Просто
                    # "есть общий токен" слишком слабо — у разных людей
                    # нередко совпадает, например, имя.
                    if _new_tokens < _cand_tokens or _cand_tokens < _new_tokens:
                        _matches.append(_cand)
                if len(_matches) == 1 and self._same_text_as_library(record, _matches[0]['file_path']):
                    # Текст книги совпадает с лежащей в библиотеке — это та же
                    # книга, отличается только описание (авторы): дубль, а не
                    # сверка (2026-11-26, решение пользователя: «Заступник»
                    # Аржанова и Вольта при библиотечном «только Аржанов»).
                    _old = _matches[0]
                    self._log(
                        f"  [{i+1}] ДУБЛИКАТ С ДРУГИМИ АВТОРАМИ: {record.file_path} — текст совпадает "
                        f"с {_old['file_path']} (\"{_old['author']}\"), здесь \"{author}\""
                    )
                    self.stats['duplicates_found'] += 1
                    duplicate_files_count += 1
                    if self._delete_incoming(record):
                        self.stats['duplicates_other_authors'] = self.stats.get('duplicates_other_authors', 0) + 1
                    continue
                if len(_matches) == 1 and self._library_inside_incoming(record, _matches[0]['file_path']):
                    # Библиотечная книга целиком внутри пришедшей (пришёл
                    # сборник «Титан Империи 1-8», в библиотеке — т. 1 с
                    # неполным составом авторов): не сверка, а пополнение —
                    # пришедшая идёт обычным путём, вошедшую уберёт
                    # _drop_library_books_inside_new, владельцы перейдут
                    # (2026-12-04, решение пользователя: «сама не может понять?»).
                    _old = _matches[0]
                    self._log(
                        f"  [{i+1}] ПОЛНЕЕ БИБЛИОТЕЧНОЙ С ДРУГИМИ АВТОРАМИ: {record.file_path} — "
                        f"{_old['file_path']} (\"{_old['author']}\") целиком внутри, сверка не нужна"
                    )
                elif len(_matches) == 1:
                    _old = _matches[0]
                    self._log(
                        f"  [{i+1}] ТРЕБУЕТ СВЕРКИ: {record.file_path} — "
                        f"в библиотеке уже есть \"{_old['author']}\" / {_old['series']} / "
                        f"{_old['title']} ({_old['file_path']}), а сейчас вычислен "
                        f"другой автор \"{author}\". Не перемещаю и не удаляю — "
                        f"нужна ручная сверка."
                    )
                    reconciliation_notes.append({
                        'incoming_file_path': record.file_path,
                        'incoming_author': author,
                        'existing_author': _old['author'],
                        'existing_file_path': _old['file_path'],
                        'series': series,
                        'title': title,
                        # Дополнительные поля — не для отображения, а чтобы
                        # действие "Перенести как новую запись" (см.
                        # fb2parser_web.views.sync_reconciliation_resolve)
                        # могло собрать целевой путь в библиотеке без
                        # повторного прогона всего пайплайна анализа.
                        'genre': primary_genre,
                        'subseries': subseries,
                    })
                    continue
                elif len(_matches) > 1:
                    # Несколько кандидатов — неоднозначно, не рискуем
                    # автоматически выбирать; ведём себя как обычный новый
                    # файл (текущее поведение до этого фикса), только
                    # логируем предупреждение.
                    self._log(
                        f"  [{i+1}] ⚠ Несколько loose-кандидатов для "
                        f"{record.file_path} ({series} / {title}) — пропускаю "
                        f"эвристику сверки, обрабатываю как новый файл."
                    )

            # New file - add to structure
            new_files_count += 1

            # Build folder path
            folder_structure[record.file_path] = (
                primary_genre,
                author,
                display_root,
                series,
                subseries
            )

            # Record as existing for duplicate detection in this batch
            existing_entries.add(dup_key)

        self._log("")
        self._log("РЕЗУЛЬТАТЫ АНАЛИЗА:")
        self._log(f"  Новые файлы: {new_files_count}")
        self._log(f"  Дубликаты: {duplicate_files_count}")
        self._log(f"  Требуют ручной сверки: {len(reconciliation_notes)}")
        self._log(f"  Жанр не из списка: {len(unknown_genre_notes)}")
        self._log(f"  Итого файлов в структуре: {len(folder_structure)}")

        return folder_structure, reconciliation_notes

    def _drop_text_duplicates(self, records: List, folder_structure: Dict, hold: set,
                              progress_callback: Optional[Callable] = None,
                              reconciliation_notes: Optional[List[Dict]] = None) -> List[Dict]:
        """Удалить входящие книги, текст которых уже есть в библиотеке
        (docs/text-duplicates-design.md, решение пользователя 2026-12-02):

          тот же текст — книга библиотеки и входящая почти целиком друг в
                         друге: [litres]-издание, переиздание под новым
                         названием, другое написание автора, другая папка
                         или жанр;
          входит в     — входящая почти целиком внутри книги библиотеки:
                         том рядом с компиляцией серии, роман рядом с
                         собранием сочинений.

        Входящая, внутри которой книга библиотеки (сборник при отдельных
        томах, более полное издание), — не дубль, переносится как обычно.
        Внутри порции так же: книги проверяются от большей к меньшей, из двух
        с одинаковым текстом остаётся первая. Не трогаются: придержанные
        автосинхронизацией (hold) и «полнее, чем в библиотеке» по ключу
        (их заменит _resolve_target_collision).

        Удалённые (и не удалившиеся) убираются из folder_structure.

        Книги «на сверке автора» (reconciliation_notes: та же серия и
        название в библиотеке, но другой состав авторов) проверяются так же,
        только с библиотекой: та же книга или входит в книгу библиотеки —
        дубль, удаляется и уходит из сверки (2026-12-04: «Книжная полка
        Дозора» — «Майор Громов» Барчука при «Барчук, Ларин», «Бард 1-10» при
        «Бард (в 11 книгах)» стояли на сверке, хотя текст уже в библиотеке).
        Входящая полнее библиотечной — остаётся на сверке.

        Возвращает заметки для отчёта: file_path, kind (same / inside),
        match (путь в библиотеке или во входящих), in_library, share (% текста
        входящей в найденной), deleted.
        """
        self._incoming_prints = {}          # id(запись) → отпечаток; только этого запуска
        self._text_check_skipped = False
        memory = getattr(self, 'memory', None)
        if memory is None:
            return []
        fuller = getattr(self, '_fuller_paths', set())
        if progress_callback:
            progress_callback(48, 100, "Дубли по тексту: индекс библиотеки")
        self._log("Проверка дублей по тексту: обновление индекса библиотеки")

        def _index_progress(done, total):
            if progress_callback and total:
                progress_callback(48, 100, f"Дубли по тексту: {index_progress_text(done, total)}")

        try:
            idx, building = memory.refresh_for_sync(self.library_path, progress=_index_progress)
        except Exception as e:  # индекс не главное: без него синхронизация идёт как раньше
            self._log(f"⚠ Проверка дублей по тексту пропущена: индекс библиотеки не обновился ({e})")
            return []
        if building is not None:
            # Первое построение (или новая версия отпечатка) — часы: идёт в
            # фоне, синхронизацию не задерживаем. Перенесённые книги
            # запоминаются и проверяются, когда индекс достроится.
            self._text_check_skipped = True
            self.stats['text_check_skipped'] = building
            self._log(f"⚠ Проверка дублей по тексту пропущена: индекс библиотеки строится в фоне "
                      f"({index_progress_text(building['done'], building['total'])}); "
                      f"перенесённые книги проверятся после построения")
            return []
        self._log(f"  Индекс: {idx['total']} книг, перечитано {idx['updated']}")

        # Отпечатки входящих — сразу всех, по процессу на ядро (read_many);
        # они же нужны после переноса (_drop_library_books_inside_new) —
        # там файл второй раз не читается.
        reconcile = {n['incoming_file_path']: n for n in (reconciliation_notes or ())}
        todo = [rec for rec in records
                if (rec.file_path in folder_structure or rec.file_path in reconcile)
                and rec.file_path not in hold and rec.file_path not in fuller
                and rec.file_path not in (getattr(self, 'replace_library', None) or {})]
        candidates = []
        for rec, (_ev, tp) in zip(todo, read_many(self.last_scan_path, [rec.file_path for rec in todo])):
            if tp is None:
                continue
            self._incoming_prints[id(rec)] = tp
            if tp.comparable:
                candidates.append((rec, tp))
        candidates.sort(key=lambda c: -c[1].paras)

        accepted: List[Tuple[str, Any]] = []              # входящие, которые идут в библиотеку
        batch_index: Dict[int, List[int]] = defaultdict(list)
        notes: List[Dict] = []
        for n, (rec, tp) in enumerate(candidates, 1):
            if progress_callback and n % 20 == 0:
                progress_callback(49, 100, f"Дубли по тексту: {n}/{len(candidates)}")
            best = None                                   # (доля входящей, вид, где, в библиотеке)
            for m in memory.text_matches(tp.sample):
                found = text_fingerprint.classify(m.shared, len(tp.sample), m.sampled)
                if found and found[1] >= text_fingerprint.INSIDE and (best is None or found[1] > best[0]):
                    best = (found[1], found[0], m.path, True)
            if rec.file_path not in folder_structure:     # на сверке автора — только с библиотекой
                if best is not None:
                    reconciliation_notes.remove(reconcile[rec.file_path])
                    self._note_text_duplicate(rec, best, notes, folder_structure)
                continue
            shared: Counter = Counter()
            for h in tp.sample:
                books = batch_index.get(h, ())
                if len(books) < text_fingerprint.MAX_SHARED:
                    shared.update(books)
            for j, cnt in shared.items():
                found = text_fingerprint.classify(cnt, len(tp.sample), len(accepted[j][1].sample))
                if found and found[1] >= text_fingerprint.INSIDE and (best is None or found[1] > best[0]):
                    best = (found[1], found[0], accepted[j][0], False)
            if best is None:
                for h in tp.sample:
                    batch_index[h].append(len(accepted))
                accepted.append((rec.file_path, tp))
                continue

            self._note_text_duplicate(rec, best, notes, folder_structure)
        self._log(f"  Дублей по тексту: {len(notes)} из {len(candidates)} проверенных")
        return notes

    def _note_text_duplicate(self, rec, best: Tuple, notes: List[Dict], folder_structure: Dict) -> None:
        """Удалить входящую-дубль по тексту и записать заметку для отчёта."""
        share, kind, match, in_library = best
        what = "ТОТ ЖЕ ТЕКСТ" if kind == text_fingerprint.KIND_SAME else "ВХОДИТ В"
        where = "библиотеке" if in_library else "этой порции"
        self._log(f"  ДУБЛЬ ПО ТЕКСТУ ({what}, {share:.0%}): {rec.file_path} — уже в {where}: {match}")
        self.stats['duplicates_found'] += 1
        deleted = self._delete_incoming(rec)
        if deleted:
            self.stats['duplicates_by_text'] = self.stats.get('duplicates_by_text', 0) + 1
        folder_structure.pop(rec.file_path, None)
        notes.append({
            'file_path': rec.file_path,
            'kind': kind,
            'match': match,
            'in_library': in_library,
            'share': round(share * 100),
            'deleted': deleted,
        })

    def _replace_library_books(self, moved: List[Tuple[str, Any]]) -> List[Dict]:
        """Удалить книги библиотеки, которые человек решил заменить
        пришедшими (replace_library): владельцы и отзывы — новой книге,
        запись БД и опустевшие папки — убрать. Заметки: path, into, removed,
        reason ('' / 'missing' / 'error')."""
        replace = getattr(self, 'replace_library', None) or {}
        notes: List[Dict] = []
        conn = None
        for source, rec in moved:
            old_rel = replace.get(source)
            if not old_rel:
                continue
            old_rel = Path(old_rel.replace('\\', '/')).as_posix()
            new_rel = Path(rec.file_path).as_posix()
            note = {'path': old_rel, 'into': new_rel, 'removed': False, 'reason': ''}
            notes.append(note)
            old_file = self.library_path / old_rel
            if old_rel == new_rel:
                continue                      # новая легла на место старой (замена при совпадении имени)
            if not long_path(old_file).exists():
                note['reason'] = 'missing'
                continue
            try:
                os.unlink(long_path(str(old_file)))
            except OSError as e:
                note['reason'] = 'error'
                self.stats['errors'] += 1
                self._log(f"  ✗ Не удалось удалить заменяемую {old_rel}: {e}")
                continue
            ownership_hooks.merge([old_file], self.library_path / new_rel)
            if conn is None and self.db_path.exists():
                conn = sqlite3.connect(str(self.db_path))
            if conn is not None:
                conn.execute("DELETE FROM books WHERE file_path IN (?, ?, ?, ?)",
                             (old_rel, old_rel.replace('/', os.sep),
                              old_rel.removesuffix('.zip'), old_rel.removesuffix('.zip').replace('/', os.sep)))
            note['removed'] = True
            self._log(f"  ⇄ ЗАМЕНЕНА ПО РЕШЕНИЮ ЧЕЛОВЕКА: {old_rel} → {new_rel}")
            folder = old_file.parent
            while folder != self.library_path and folder.parent != self.library_path:
                try:
                    folder.rmdir()
                except OSError:
                    break
                folder = folder.parent
        if conn is not None:
            conn.commit()
            conn.close()
        return notes

    def _drop_library_books_inside_new(self, moved_records: List,
                                       progress_callback: Optional[Callable] = None) -> List[Dict]:
        """Удалить книги библиотеки, текст которых почти целиком (от 90 %)
        внутри только что перенесённой книги: пришёл сборник серии, а тома
        уже лежали; пришло полное издание при неполном. Обратный случай —
        входящая внутри библиотечной — удаляется ещё до переноса
        (_drop_text_duplicates).

        Книгу, которую кто-то читает (запись на полке, место чтения —
        ownership_hooks.in_use), не удаляем: она в отчёте на решение
        человека. Владельцы и отзывы удалённой переходят к новой книге.
        Индекс — тот, что обновлён перед проверкой входящих: новых книг в нём
        ещё нет, книги этой же порции между собой проверены до переноса.

        Возвращает заметки: path (удалённая/оставленная, в библиотеке), into
        (новая книга), share (% её текста в новой), removed, reason ('' /
        'in_use' / 'error').
        """
        memory = getattr(self, 'memory', None)
        if memory is None or not moved_records or getattr(self, '_text_check_skipped', False):
            return []           # индекс строится — перенесённые проверятся после (check_unchecked)
        if progress_callback:
            progress_callback(85, 100, "Дубли по тексту: книги библиотеки внутри новых")
        new_paths = {Path(r.file_path).as_posix() for r in moved_records}
        notes: List[Dict] = []
        handled: set = set()
        known_prints = getattr(self, '_incoming_prints', None) or {}
        conn = None
        try:
            for rec in moved_records:
                new_rel = Path(rec.file_path).as_posix()
                new_file = self.library_path / new_rel
                # Отпечаток, посчитанный до переноса: перенос, теги и сжатие
                # абзацы текста не меняют.
                tp = known_prints.get(id(rec))
                if tp is None:
                    try:
                        tp = text_fingerprint.text_print(read_fb2_bytes(new_file))
                    except (OSError, ValueError):
                        continue
                if not tp.comparable:
                    continue
                for m in memory.text_matches(tp.sample):
                    if m.path in new_paths or m.path in handled:
                        continue          # сама новая книга (заменила лежавшую) или уже разобрана
                    found = text_fingerprint.classify(m.shared, len(tp.sample), m.sampled)
                    if not found or found[2] < text_fingerprint.INSIDE or found[1] >= text_fingerprint.INSIDE:
                        continue          # не внутри новой; «тот же текст» входящая не дошла бы до переноса
                    old_file = self.library_path / m.path
                    if not long_path(old_file).exists():
                        continue
                    handled.add(m.path)
                    note = {'path': m.path, 'into': new_rel, 'share': round(found[2] * 100),
                            'removed': False, 'reason': ''}
                    notes.append(note)
                    if ownership_hooks.in_use(old_file):
                        note['reason'] = 'in_use'
                        self._log(f"  ⚠ ВНУТРИ НОВОЙ, НО ЕЁ ЧИТАЮТ — оставлена: {m.path} (в {new_rel})")
                        continue
                    try:
                        os.unlink(long_path(str(old_file)))
                    except OSError as e:
                        note['reason'] = 'error'
                        self.stats['errors'] += 1
                        self._log(f"  ✗ Не удалось удалить {m.path}: {e}")
                        continue
                    ownership_hooks.merge([old_file], new_file)
                    if conn is None and self.db_path.exists():
                        conn = sqlite3.connect(str(self.db_path))
                    if conn is not None:
                        conn.execute("DELETE FROM books WHERE file_path IN (?, ?)",
                                     (m.path, m.path.replace('/', os.sep)))
                    note['removed'] = True
                    self.stats['library_inside_removed'] = self.stats.get('library_inside_removed', 0) + 1
                    self._log(f"  🗑️  ВОШЛА В НОВУЮ ({note['share']}%): {m.path} → {new_rel}")
                    folder = old_file.parent
                    while folder != self.library_path and folder.parent != self.library_path:
                        try:
                            folder.rmdir()
                        except OSError:
                            break
                        folder = folder.parent
            if conn is not None:
                conn.commit()
        finally:
            if conn is not None:
                conn.close()
        if notes:
            self._log(f"  Книг библиотеки внутри новых: {len(notes)}, удалено: "
                      f"{sum(n['removed'] for n in notes)}")
        return notes

    def _genres_manager(self):
        """Список жанров пользователя (genres.xml) — один на запуск."""
        gm = self.__dict__.get('genres_manager')
        if gm is None:
            from .genres_manager import GenresManager
            getter = getattr(self.__dict__.get('settings'), 'get_genres_file_path', None)
            path = (getter() if getter else '') or ''
            if not path or not Path(path).exists():
                path = str(Path(__file__).resolve().parent.parent / 'fb2_data' / 'genres.xml')
            gm = self.genres_manager = GenresManager(path)
        return gm

    def _library_genre(self, metadata_genre: str) -> str:
        """Жанр библиотеки (папка верхнего уровня) по тегам <genre> книги.

        Имя из списка жанров — как есть; иначе коды FB2 — через надёжную
        привязку кода к жанру (точная или по справочнику, не «по семейству
        кода»). '' — жанр не определён, книга остаётся в исходной папке.
        Раньше папкой становилось первое значение тега как есть — так в
        библиотеке появлялись «poetry», «prose_military» и «Без жанра»
        (пустой или испорченный тег, «??????????»).
        """
        values = [g.strip() for g in metadata_genre.split(',') if g.strip()]
        if not values:
            return ''
        gm = self._genres_manager()
        names = {n.lower(): n for n in gm.all_genre_names()}
        for value in values:
            if value.lower() in names:
                return names[value.lower()]
        genre, reliable = gm.resolve_combo(','.join(values))
        return genre if genre and reliable else ''

    def _series_in_library(self, author: str, display_root: str, series: str) -> Dict[str, Tuple[str, int]]:
        """Жанры, где папка серии уже есть в библиотеке и в ней есть книги:
        {жанр: (папка автора в этом жанре, число книг)}. Папка автора — как
        её найдёт `_existing_author_variant` (другой порядок слов и т. п.)."""
        library = getattr(self, 'library_path', None)
        if not library:
            return {}
        genres = self.__dict__.get('_library_genres')
        if genres is None:
            try:
                genres = sorted(d.name for d in Path(library).iterdir() if d.is_dir())
            except OSError:
                genres = []
            self._library_genres = genres
        found: Dict[str, Tuple[str, int]] = {}
        for genre in genres:
            author_dir = self._existing_author_variant(genre, author)
            folder = Path(library) / genre / author_dir
            if display_root:
                folder = folder / self._existing_child_variant(folder, display_root)
            folder = folder / self._existing_child_variant(folder, series)
            if not folder.is_dir():
                continue
            books = sum(1 for p in folder.rglob('*') if is_book_file(p.name) and p.is_file())
            if books:
                found[genre] = (author_dir, books)
        return found

    def _unify_series_genres(self, folder_structure: Dict) -> Tuple[List, List]:
        """Не дать томам одной серии разъехаться по разным жанровым папкам.

        Жанр берётся из `metadata_genre` каждого файла отдельно, и один том
        с ошибочным кодом жанра уводил серию в две папки библиотеки.
        Жанр — свойство серии, поэтому для группы (автор, папка-обёртка,
        серия) с разными жанрами:
        - есть единственный самый частый жанр — все тома получают его
          (изменяет folder_structure на месте);
        - самых частых жанров несколько (например, 1 том против 1) — по
          данным не понять, какой том ошибочный: вся серия убирается из
          folder_structure, не перемещается и ждёт ручного выбора.
          `default_genre` — выше по списку приоритета жанров, только как
          предвыбор в UI.

        Серия уже лежит в библиотеке (решение пользователя 2026-10-27,
        docs/series-duplicates.md) — её книги голосуют вместе с порцией, но
        только за жанры, где серия уже есть: лежащие книги на лету не
        двигаются, новые тома кладутся к ним. Раньше голосовала одна порция,
        и тома, пришедшие разными порциями с разными кодами жанра,
        разъезжались по папкам (Дрюон «Проклятые короли», Шишков «Емельян
        Пугачев»). Поровну — выбор вручную, в подсказке — где серия лежит.

        Returns:
            (unified_notes, conflict_notes)
        """
        groups: Dict[Tuple[str, str, str], List[str]] = {}
        for file_path, (genre, author, display_root, series, _sub) in folder_structure.items():
            if series:
                key = (author.lower(), display_root.lower(), series.lower())
                groups.setdefault(key, []).append(file_path)

        priority = self.settings.get_genre_priority_order() or []

        def _priority_key(g: str):
            return (priority.index(g) if g in priority else len(priority), g)

        unified_notes: List = []
        conflict_notes: List = []
        for paths in groups.values():
            genres = [folder_structure[p][0] for p in paths]
            counts = Counter(genres)
            _genre, author, display_root, series, _sub = folder_structure[paths[0]]
            in_library = self._series_in_library(author, display_root, series)
            if in_library:
                votes = {g: n + counts.get(g, 0) for g, (_a, n) in in_library.items()}
                top = max(votes.values())
                leaders = [g for g, c in votes.items() if c == top]
                library_books = {g: n for g, (_a, n) in in_library.items()}
                if len(leaders) > 1:
                    options = sorted(leaders, key=_priority_key)
                    files = [{'file_path': p, 'genre': folder_structure[p][0]} for p in paths]
                    for p in paths:
                        del folder_structure[p]
                    self._log(
                        f"  ⚠ Жанр серии {author} / {series} не определён: в библиотеке она лежит в "
                        f"{', '.join(f'{g} ({library_books[g]})' for g in options)} поровну с новыми томами "
                        f"— серия не перемещена, нужен выбор жанра."
                    )
                    conflict_notes.append({
                        'author': author, 'series': series,
                        'genres': options, 'default_genre': options[0],
                        'files': files, 'library_books': library_books,
                    })
                    continue
                winner = leaders[0]
                winner_author = in_library[winner][0]
                overridden = []
                for p in paths:
                    g, a, d, s, sub = folder_structure[p]
                    if (g, a) != (winner, winner_author):
                        folder_structure[p] = (winner, winner_author, d, s, sub)
                        if g != winner:
                            overridden.append({'file_path': p, 'genre': g})
                if overridden:
                    self._log(
                        f"  Жанр серии {author} / {series}: {winner} — там она уже лежит в библиотеке "
                        f"(исправлено файлов: {len(overridden)})"
                    )
                    unified_notes.append({
                        'author': author, 'series': series,
                        'genre': winner, 'overridden': overridden, 'in_library': True,
                    })
                continue
            if len(counts) < 2:
                continue
            top = max(counts.values())
            leaders = [g for g, c in counts.items() if c == top]
            if len(leaders) == 1:
                winner = leaders[0]
                overridden = []
                for p in paths:
                    g, a, d, s, sub = folder_structure[p]
                    if g != winner:
                        folder_structure[p] = (winner, a, d, s, sub)
                        overridden.append({'file_path': p, 'genre': g})
                self._log(
                    f"  Жанр серии {author} / {series}: {winner} "
                    f"(по большинству томов; исправлено файлов: {len(overridden)})"
                )
                unified_notes.append({
                    'author': author, 'series': series,
                    'genre': winner, 'overridden': overridden,
                })
            else:
                options = sorted(counts, key=_priority_key)
                files = [{'file_path': p, 'genre': folder_structure[p][0]} for p in paths]
                for p in paths:
                    del folder_structure[p]
                self._log(
                    f"  ⚠ Жанр серии {author} / {series} не определён: "
                    f"{', '.join(options)} поровну — серия не перемещена, нужен выбор жанра."
                )
                conflict_notes.append({
                    'author': author, 'series': series,
                    'genres': options, 'default_genre': options[0],
                    'files': files,
                })
        return unified_notes, conflict_notes

    @staticmethod
    def _split_series(series_raw: str) -> Tuple[str, str]:
        """Разбить иерархическое имя серии "Зонтик\\Подсерия" на (серия, подсерия).

        "\\" — разделитель зонтичной серии/подсерии, используемый по всему
        пайплайну normalize/regen_csv (см. "Экспансия\\История Галактики" и
        подобные). На Linux "\\" — обычный символ имени файла, а не разделитель
        пути, поэтому если не разбить его тут явно, target_dir получит ОДНУ
        папку с буквальным "\\" в названии вместо двух вложенных папок
        (например "Бремя империи\\0. Врата скорби" вместо
        "Бремя империи/0. Врата скорби").
        """
        if '\\' in series_raw:
            series, subseries = series_raw.split('\\', 1)
            return series.strip(), subseries.strip()
        return series_raw, ""

    # ---------------------------------------------------------------------------
    # Compilation-based deduplication
    # ---------------------------------------------------------------------------

    # Ключевые слова, сигнализирующие что файл является компиляцией нескольких томов.
    # Значение — сколько томов охватывает (None = неизвестно).
    _COMPILATION_KEYWORDS: Dict[str, Optional[int]] = {
        'дилогия': 2, 'трилогия': 3, 'тетралогия': 4, 'пенталогия': 5,
        'гексалогия': 6, 'гепталогия': 7, 'окталогия': 8,
        'ноналогия': 9, 'декалогия': 10,
        'дилог': 2, 'трилог': 3, 'тетралог': 4, 'пенталог': 5,
        'гексалог': 6, 'гепталог': 7,
        'omnibus': None, 'omnib': None, 'trilogy': 3, 'tetralogy': 4,
        'сборник': None,
    }

    def _classify_record(self, record) -> Tuple[str, set, bool]:
        """Классифицировать запись как компиляцию или одиночный том.

        Returns:
            ('compilation', covered_volumes, confident) | ('single', {volume_num}, True)
            | ('unknown', set(), False)
            covered_volumes — set номеров томов, которые охватывает компиляция.
            Пустой set означает «является компиляцией, но диапазон неизвестен».
            confident — True, если covered_volumes получен из ЯВНОГО числового
            источника (series_number-диапазон, "(N-M)" в имени/заголовке, "Том N").
            False — диапазон УГАДАН по ключевому слову ("трилогия"→{1,2,3}): у
            двух РАЗНЫХ файлов одной серии/автора, оба классифицированных только
            по слову, совпадающий guessed-диапазон НЕ доказывает, что это один и
            тот же контент (в отличие от явного числового диапазона) — такие
            records нельзя использовать как основание для удаления другого
            файла как "дубликата" в _deduplicate_by_compilation().
        """
        sn = (getattr(record, 'series_number', '') or '').strip()

        # series_number = "1-4" → это явный диапазон компиляции
        range_m = re.match(r'^(\d+)\s*[-–]\s*(\d+)$', sn)
        if range_m:
            lo, hi = int(range_m.group(1)), int(range_m.group(2))
            return 'compilation', set(range(lo, hi + 1)), True

        stem = Path(record.file_path).stem.lower()
        title_lower = (record.file_title or '').lower()
        combined = stem + ' ' + title_lower

        # Паттерн "(N-M)" в имени файла или заголовке
        paren_range = re.search(r'\(\s*(\d+)\s*[-–]\s*(\d+)\s*\)', combined)
        if paren_range:
            lo, hi = int(paren_range.group(1)), int(paren_range.group(2))
            return 'compilation', set(range(lo, hi + 1)), True

        # Одиночный том — series_number — целое число (проверяем до эвристик по заголовку,
        # чтобы "Серия. Том N. Название" не ложно классифицировалось как компиляция)
        if sn and re.match(r'^\d+$', sn):
            return 'single', {int(sn)}, True

        # "Том N" / "том N" в заголовке или имени файла — явный признак одиночного тома
        tom_m = re.search(r'\bтом\s+(\d{1,3})\b', combined, re.IGNORECASE)
        if tom_m:
            return 'single', {int(tom_m.group(1))}, True

        # Ключевые слова компиляции — диапазон УГАДАН по слову, не подтверждён числами.
        for kw, count in self._COMPILATION_KEYWORDS.items():
            if kw in combined:
                return 'compilation', set(range(1, count + 1)) if count else set(), False

        # Несколько заголовков перечислены через ". " или ":" в file_title → компиляция
        title = record.file_title or ''
        if len(re.findall(r'\.\s+[А-ЯЁA-Z]', title)) >= 2:
            return 'compilation', set(), False

        # Пробуем извлечь номер из паттерна "... N. Title" или "... - N. Title"
        num_m = re.search(r'(?:[-–\s])(\d{1,3})\.\s+[А-ЯЁA-Z]', Path(record.file_path).stem)
        if num_m:
            return 'single', {int(num_m.group(1))}, True

        return 'unknown', set(), False

    def _deduplicate_by_compilation(
        self,
        records: List,
        progress_callback: Optional[Callable] = None
    ) -> Tuple[List, List]:
        """Дедуплицировать записи: компиляции имеют приоритет над одиночными томами.

        Правило:
        - Компиляция всегда остаётся.
        - Одиночный том удаляется, если его номер охвачен хотя бы одной компиляцией
          той же серии того же автора.
        - Одиночные тома с номерами вне диапазона компиляций — остаются.
        - Файлы без серии и файлы с неизвестным типом — остаются (не трогаем).

        Returns:
            (records_to_keep, records_to_delete)
        """
        self._log("Шаг 1.5: Дедупликация по компиляциям")

        # Группируем только файлы с author + series
        groups: Dict[Tuple[str, str], List] = defaultdict(list)
        no_series: List = []

        for rec in records:
            author = (rec.proposed_author or '').strip()
            series = (rec.proposed_series or '').strip()
            if author and series:
                groups[(author.lower(), series.lower())].append(rec)
            else:
                no_series.append(rec)

        to_keep: List = list(no_series)
        to_delete: List = []
        total_deleted = 0

        for (author, series), group in groups.items():
            classified = [(rec, self._classify_record(rec)) for rec in group]

            compilations = [(rec, vols, conf) for rec, (kind, vols, conf) in classified if kind == 'compilation']
            singles      = [(rec, vols)       for rec, (kind, vols, _)    in classified if kind == 'single']
            unknowns     = [rec               for rec, (kind, _, _)      in classified if kind == 'unknown']

            if not compilations:
                # Нет компиляций — нечего дедублировать
                to_keep.extend(rec for rec, _ in classified)
                continue

            # Строим покрытие — объединение диапазонов компиляций с ДОСТОВЕРНО
            # известным диапазоном. Компиляции с неизвестным диапазоном в этом
            # покрытии не участвуют — см. пояснение у to_keep/to_delete ниже.
            covered: set = set()
            for _, vols, _conf in compilations:
                if vols:
                    covered |= vols

            self._log(f"  {author} / {series}: "
                      f"{len(compilations)} компил., {len(singles)} одиночных, "
                      f"покрытие={sorted(covered) if covered else '?'}")

            # Компиляция-компиляцию тоже дедуплицируем: несколько диапазонных
            # файлов одной серии (напр. "1-2", "3-4" рядом с уже готовым
            # "1-4") иначе physически дублируют контент — оба файла
            # переезжают в библиотеку как отдельные книги, хотя один
            # полностью покрывает другой. Жадно: от большего диапазона к
            # меньшему, оставляем компиляцию только если она добавляет
            # НЕПОКРЫТЫЕ ранее позиции; компиляции с неизвестным диапазоном
            # (vols пуст) всегда оставляем — не с чем сравнивать.
            #
            # ВАЖНО: участвуют в этом (и как "покрывающая", и как "покрытая"
            # редуднантная") ТОЛЬКО confident-компиляции (диапазон из явного
            # числа — series_number/"(N-M)"/"Том N"), НЕ угаданные по слову
            # ("трилогия"→{1,2,3}). Найдено на реальном случае: три РАЗНЫХ
            # файла серии "Волжане" (Архипов) — "Поветлужье (трилогия)",
            # "Волжане (Волжане. Трилогия)" (sn="1-3", confident), "Цикл
            # «Волжане»" — все дают guessed/явный диапазон {1,2,3}, но
            # совпадение guessed-диапазона по слову НЕ доказывает, что это
            # тот же контент (в отличие от явного числового диапазона, как у
            # Рэйша: "01-02"+"03-04" content-идентичны файлу "1-4"). Жадное
            # удаление по одному лишь совпадению guessed-диапазона рисковало
            # необратимо удалить неточно опознанные, но самостоятельные файлы.
            _confident = [(rec, vols) for rec, vols, conf in compilations if conf]
            _unconfident_recs = [rec for rec, vols, conf in compilations if not conf]
            _by_size = sorted(_confident, key=lambda p: -len(p[1]))
            _covered_so_far: set = set()
            for rec, vols in _by_size:
                if vols and vols.issubset(_covered_so_far):
                    self._log(f"    ✗ УДАЛИТЬ (компиляция): {Path(rec.file_path).name} "
                              f"(тома {sorted(vols)} ⊆ {sorted(_covered_so_far)})")
                    to_delete.append(rec)
                    total_deleted += 1
                else:
                    _covered_so_far |= vols
                    to_keep.append(rec)
            to_keep.extend(_unconfident_recs)
            to_keep.extend(unknowns)

            for rec, vols in singles:
                if covered and vols and vols.issubset(covered):
                    # Том полностью покрыт компиляцией с ДОСТОВЕРНО известным
                    # диапазоном → удаляем.
                    self._log(f"    ✗ УДАЛИТЬ: {Path(rec.file_path).name} (тома {sorted(vols)} ⊆ {sorted(covered)})")
                    to_delete.append(rec)
                    total_deleted += 1
                else:
                    # Том вне покрытия, ИЛИ компиляции в этой связке вообще
                    # имеют только неизвестный диапазон (covered пуст) —
                    # НЕ удаляем. Раньше при неизвестном диапазоне действовало
                    # правило "безопаснее удалить одиночку", исходя из
                    # предположения, что компиляция покрывает всё — но это
                    # предположение оказалось буквально катастрофическим:
                    # тематическая антология с тем же автором+серией в
                    # метаданных, но НЕ являющаяся сборником пронумерованных
                    # томов (например «+ Правила крови (сборник разных
                    # авторов).fb2» рядом с «Тайный город» Панова), удаляла
                    # реальные уникальные тома без возможности восстановления.
                    # Удаление — необратимая операция; при неопределённости
                    # безопасный выбор — ничего не делать, а не гадать.
                    self._log(f"    ✓ ОСТАВИТЬ: {Path(rec.file_path).name} (том {sorted(vols)} вне диапазона)")
                    to_keep.append(rec)

        self._log(f"  Итого: оставить {len(to_keep)}, удалить {total_deleted}")
        return to_keep, to_delete

    def _delete_records_and_files(
        self,
        records_to_delete: List,
        scan_path: Path,
    ) -> None:
        """Физически удалить файлы и их записи из БД.

        Args:
            records_to_delete: Записи, файлы которых нужно удалить.
            scan_path: Корневой путь откуда берутся исходные файлы.
        """
        if not records_to_delete:
            return

        deleted_paths = []

        for rec in records_to_delete:
            src = scan_path / rec.file_path
            if long_path(src).exists():
                try:
                    long_path(src).unlink()
                    self._log(f"  ✓ Удалён файл: {rec.file_path}")
                    deleted_paths.append(rec.file_path)
                    self.stats['duplicates_deleted'] = self.stats.get('duplicates_deleted', 0) + 1
                except Exception as e:
                    self._log(f"  ✗ Не удалось удалить {rec.file_path}: {e}")
                    self.stats['errors'] += 1
            else:
                self._log(f"  ⚠ Файл не найден (уже удалён?): {rec.file_path}")

        # Удаляем соответствующие записи из БД (если там уже есть)
        if deleted_paths and self.db_path.exists():
            try:
                conn = sqlite3.connect(str(self.db_path))
                cursor = conn.cursor()
                # В БД file_path относительный к library_path, но при первой синхронизации
                # файл ещё не в библиотеке — ищем по title+author+series тоже.
                for rec in records_to_delete:
                    cursor.execute(
                        "DELETE FROM books WHERE file_path = ? OR "
                        "(author = ? AND series = ? AND title = ?)",
                        (
                            rec.file_path,
                            rec.proposed_author or '',
                            rec.proposed_series or '',
                            rec.file_title or '',
                        )
                    )
                conn.commit()
                self._log(f"  БД: удалено записей ~ {len(records_to_delete)}")
                conn.close()
            except Exception as e:
                self._log(f"  Ошибка при удалении из БД: {e}")
    
    def _resolve_target_collision(self, source_file: Path, target_file: Path) -> bool:
        """Источник, чьё вычисленное итоговое имя совпало с уже существующим
        файлом в библиотеке, почти наверняка более новая/другая копия того же
        самого — но точного совпадения имени недостаточно, чтобы вслепую
        доверять источнику: могло быть другое издание с тем же числом томов.
        Сравниваем размеры:
          - источник НЕ БОЛЬШЕ существующего → считаем его избыточным дублем,
            удаляем источник, существующий файл в библиотеке не трогаем.
          - источник БОЛЬШЕ (потенциально более полная версия) → удаляем
            старый файл в библиотеке, возвращаем True — вызывающий код
            проваливается в обычную логику перемещения и кладёт источник на
            освободившееся место (с обычным патчем тегов).
        Тот же принцип осторожности (полнота важнее слепого доверия одной
        стороне), что при выборе "лучшей" предкомпиляции в fb2_compiler.py,
        баг №8.

        ВАЖНО: `target_file` может оказаться уже СЖАТЫМ библиотечным файлом
        (`.fb2.zip` — см. функцию "Сжать" в Library). Источник (`source_file`)
        всегда приходит из папки синхронизации НЕсжатым. Сравнивать
        `.stat().st_size` НАПРЯМУЮ в этом случае некорректно: сжатый .zip на
        диске почти всегда МЕНЬШЕ несжатого .fb2 с тем же (или даже большим)
        реальным содержимым — источник ошибочно считался бы "полнее" и
        заменял бы корректный сжатый файл избыточным дублем. Сравниваем длину
        РАСПАКОВАННОГО XML-содержимого (`read_fb2_bytes` прозрачно читает оба
        формата), а не байты на диске.

        Returns:
            True если старый файл в библиотеке удалён и источник нужно
            переместить на его место; False если ничего перемещать не нужно
            (источник удалён как дубль, либо удаление не удалось).
        """
        try:
            source_size = len(read_fb2_bytes(source_file)) if long_path(source_file).exists() else -1
            target_size = len(read_fb2_bytes(target_file))
        except OSError:
            source_size = target_size = -1
        if 0 <= source_size <= target_size:
            try:
                long_path(source_file).unlink()
                self._log(f"  🗑️  Дубликат уже существующей компиляции удалён из источника: "
                          f"{source_file.name} ({source_size} Б содержимого ⊆ {target_file.name}, {target_size} Б)")
                self.stats['duplicates_deleted'] = self.stats.get('duplicates_deleted', 0) + 1
            except OSError as e:
                self._log(f"  ✗ Не удалось удалить дубликат {source_file.name}: {e}")
                self.stats['errors'] += 1
            return False

        try:
            long_path(target_file).unlink()
            self._log(f"  ♻️  Источник БОЛЬШЕ уже существующего файла в библиотеке "
                      f"({source_size} Б содержимого > {target_size} Б) — заменяю: {target_file.name}")
            self.stats['replaced'] = self.stats.get('replaced', 0) + 1
            return True
        except OSError as e:
            self._log(f"  ✗ Не удалось удалить старую версию для замены {target_file.name}: {e}")
            self.stats['errors'] = self.stats.get('errors', 0) + 1
            return False

    # Символы, недопустимые в именах файлов Windows
    _UNSAFE_CHARS_RE = re.compile(r'[\\/:*?"<>|]')

    @classmethod
    def _safe(cls, s: str) -> str:
        """Заменить недопустимые символы в имени файла на '_', управляющие
        (перевод строки из названия книги — баг №162) — на пробел."""
        return cls._UNSAFE_CHARS_RE.sub('_', replace_control_chars(s)).strip()

    # Windows MAX_PATH без включённой поддержки длинных путей — реальный случай:
    # "Микишин Федор - Хан Батый и десантники. Книга 1. Выживание.
    # Альтернативная история с попаданцами. Посвящается курсантам военных
    # училищ СССР т. 1.fb2" (длинное название с подзаголовком-посвящением)
    # давало путь ровно в 260 символов — os.rename/CopyFile2 падали с
    # "[WinError 3] Системе не удается найти указанный путь", хотя и
    # исходная, и целевая папки существовали.
    _MAX_PATH = 259

    # NAME_MAX на стороне файловой системы Samba-шары (ext4 и большинство
    # других POSIX-ФС) — лимит на ОДИН компонент пути в БАЙТАХ UTF-8, а не в
    # символах Windows MAX_PATH выше (это разные, независимые ограничения).
    # Реальный случай: "Демченко Антон - Хольмградские истории. Человек для
    # особых поручений. Самозванец по особому поручению. Беглец от особых
    # поручений (сборник).fb2" — всего 145 символов (комфортно меньше
    # MAX_PATH), но кириллица кодируется по 2 байта на символ в UTF-8 →
    # 261 байт имени файла — shutil.move падал с "[WinError 123]
    # Синтаксическая ошибка в имени файла..." при итоговой длине пути всего
    # 222 символа, т.е. проверка выше (по символам полного пути) в принципе
    # не могла это поймать.
    _MAX_NAME_BYTES = 255
    # Баг №137: к имени файла в библиотеке потом дописываются хвосты —
    # проверка уже сжатой копии (`имя.zip`, _move_files), «Сжать»
    # (`имя.zip.tmp`, fb2_utils.compress_fb2), смена жанра (`имя.tmp`).
    # Имя, обрезанное ровно до 255 байт, с таким хвостом снова превышало
    # лимит: на Linux (ext4 — 255 БАЙТ, кириллица по 2 байта)
    # синхронизация падала с "[Errno 36] File name too long" ещё на
    # проверке `имя.zip`. Оставляем запас под самый длинный хвост.
    _NAME_SUFFIX_RESERVE = len('.zip.tmp')

    def _shorten_filename_for_path_limit(self, target_dir: Path, filename: str) -> str:
        """Укоротить `filename`, если итоговый путь в `target_dir` превышает
        MAX_PATH ИЛИ само имя файла превышает лимит байт файловой системы —
        обрезаем "хвост" имени файла (не каталог: он определяется
        жанром/автором/серией и трогать его нельзя), сохраняя расширение.
        Оба лимита — с запасом _NAME_SUFFIX_RESERVE под `.zip`/`.zip.tmp`.
        """
        def _over_limit(name: str) -> bool:
            full_len = len(str(target_dir / name)) + self._NAME_SUFFIX_RESERVE
            name_bytes = len(name.encode('utf-8')) + self._NAME_SUFFIX_RESERVE
            return full_len > self._MAX_PATH or name_bytes > self._MAX_NAME_BYTES

        if not _over_limit(filename):
            return filename
        if '.' in filename:
            stem, ext = filename.rsplit('.', 1)
            ext = '.' + ext
        else:
            stem, ext = filename, ''

        # Символьный лимит (MAX_PATH) даёт хорошую первую оценку "keep" —
        # экономит итерации, но для байтового лимита (кириллица) точную
        # длину заранее не посчитать без учёта конкретных символов, поэтому
        # дожимаем посимвольно в цикле ниже до выполнения ОБОИХ условий.
        full_len = len(str(target_dir / filename))
        overflow = full_len - self._MAX_PATH
        keep = len(stem) - max(overflow, 0) - 1  # -1 за добавляемый "…"
        keep = max(1, min(keep, len(stem)))

        while keep > 1 and _over_limit(stem[:keep].rstrip(' .') + '…' + ext):
            keep -= 1

        return stem[:keep].rstrip(' .') + '…' + ext

    def _build_target_filename(self, record, kind: str, covered_volumes: set) -> str:
        """Build proper target filename based on record metadata.

        Compilations:  "Автор - Серия (Суффикс).fb2"
        Single/unknown with series:
            "Автор - Серия. Название. т. N.fb2"   ← если есть series_number
            "Автор - Серия. Название.fb2"          ← без series_number
        No series:
            "Автор - Название.fb2"
        """
        _safe = self._safe
        author = _safe((record.proposed_author or '').strip())
        raw_title = (record.file_title or Path(record.file_path).stem).strip()

        # ── Компиляции с известным диапазоном томов ───────────────────
        # kind == 'compilation' с ПУСТЫМ covered_volumes (см. _classify_record —
        # там пустой set означает «похоже на компиляцию, но диапазон томов
        # неизвестен» — например ЛЮБАЯ книга, где в названии/имени файла просто
        # встретилось слово «сборник», даже отдельная книга-антология вообще без
        # серии) сюда не попадает намеренно: без диапазона нельзя построить
        # "(в N книгах)"/"(т. N-M)" — раньше здесь вызывался _series_suffix(0, …),
        # что давало вырожденное "Автор - Серия (в 0 книгах).fb2" — одинаковое
        # для ЛЮБОЙ такой компиляции автора (а без серии — вообще для любой его
        # книги с этим словом в названии), из-за чего вторая и все следующие
        # считались дубликатом первой и оставались несинхронизированными.
        # Обрабатываем такой случай веткой ниже (одиночные/неопределённые) —
        # там имя строится из серии+названия или просто названия книги, а не
        # из диапазона томов, поэтому коллизий не даёт.
        # ВАЖНО: суффикс НЕ строится здесь из "своего" covered_volumes этой
        # записи — на момент этого шага соседние compilation-записи той же
        # серии (другие диапазоны) ещё не слиты в один физический файл (это
        # делает отдельный, более поздний шаг — auto_compile_library() через
        # find_groups()/compile_group(), у которого есть ПОЛНАЯ картина всех
        # томов серии). Если считать суффикс здесь по локальному диапазону
        # ОДНОЙ записи (напр. "01-02" → "Дилогия"), для 9-томной серии,
        # разбитой на несколько диапазонных файлов (1-2, 3-4, 5-6, 7-8),
        # получается набор внутренне противоречивых имён ("Дилогия", "т.
        # 3-4", "т. 5-6", "т. 7-8") вместо одной книги — и хуже: диапазон
        # томов, до этого читавшийся из series_number, при таком
        # переименовании необратимо теряется из имени файла (в "Дилогия"
        # числа уже нет), из-за чего последующий auto-compile не может
        # восстановить эти позиции и считает диапазон серии неверно
        # (реальный случай: Лисина Александра / Артур Рэйш — превью показывало
        # "Ноналогия", но после sync-переименования auto-compile выдавал
        # "Октология"). Поэтому здесь просто сохраняем оригинальное имя файла
        # — оно уже содержит корректный числовой диапазон/позицию, финальное
        # имя со сборным суффиксом ("Ноналогия" и т.п.) строит именно
        # auto-compile, когда реально объединяет все части в одну книгу.
        #
        # ИСКЛЮЧЕНИЕ: если это ЕДИНСТВЕННЫЙ выживший файл своей (автор,
        # серия) связки (см. `_sole_full_compilation_paths`, заполняется в
        # synchronize() сразу после дедупликации) — откладывать переименование
        # на auto-compile нельзя: find_groups() требует ≥2 файлов, чтобы
        # вообще считать это группой, и такой одиночный файл НИКОГДА не
        # будет переименован позже. Раз он один и покрывает диапазон с 1 —
        # это вся серия целиком, полная картина уже известна, строим
        # финальное имя сразу.
        # Баг №109 (продолжение): организационный корень ("Мир Вальдиры"),
        # который regen_csv.py намеренно не включил в proposed_series (чтобы
        # не путать нумерацию независимых серий внутри него — см.
        # BookRecord.series_display_root), нужно вернуть в текст ДЛЯ ИМЕНИ
        # ФАЙЛА — иначе одиночные тома одной и той же серии называются
        # по-разному в зависимости от того, скомпилированы они уже в группу
        # (см. FB2CompilerService._group_series_for_naming) или синхронизируются
        # как отдельные, ещё не объединённые файлы (эта функция).
        _display_root = (getattr(record, 'series_display_root', '') or '').strip()

        def _named_series(raw_series: str) -> str:
            raw_series = (raw_series or '').strip()
            if not _display_root or not raw_series:
                return raw_series
            from .fb2_compiler import FB2CompilerService
            return FB2CompilerService._series_to_display(f"{_display_root}\\{raw_series}")

        if kind == 'compilation' and covered_volumes:
            if record.file_path in getattr(self, '_sole_full_compilation_paths', ()):
                lo, hi = min(covered_volumes), max(covered_volumes)
                try:
                    from .fb2_compiler import FB2CompilerService
                    clean_series = FB2CompilerService._clean_series_name(
                        _named_series(record.proposed_series)
                    )
                    suffix = FB2CompilerService._series_suffix(len(covered_volumes), lo, hi)
                except Exception:
                    clean_series = _named_series(record.proposed_series)
                    suffix = f'т. {lo}-{hi}' if lo != hi else f'т. {lo}'
                return f"{author} - {_safe(clean_series)} ({suffix}).fb2"
            return f"{_safe(Path(record.file_path).name)}"

        # ── Одиночные тома и неопределённые (в т.ч. "компиляция" с ────
        # неизвестным диапазоном томов — см. комментарий выше) ─────────
        series = _named_series(record.proposed_series)

        # series_number: используем только если это число или простой диапазон
        sn = (getattr(record, 'series_number', '') or '').strip()
        has_tome_in_title = bool(re.search(r'[тТ]\.\s*\d', raw_title))
        if sn and re.match(r'^\d+(?:\s*[-–]\s*\d+)?$', sn) and not has_tome_in_title:
            tome = f' т. {sn}'
        else:
            tome = ''

        # Баг №109 (продолжение, по просьбе пользователя): если исходное
        # имя файла несёт пометку "(рассказ-приквел)"/"(приквел)" и т.п. —
        # сохраняем её в итоговом имени. Такие файлы обычно не имеют своей
        # позиции в серии (см. ту же запись — их больше не сливают с
        # основной серией), и без этой пометки после переименования
        # читатель не отличит приквел от обычного, пропущенного по
        # номеру тома.
        _orig_stem = Path(record.file_path).stem
        _prequel_m = re.search(r'\(([^)]*приквел[^)]*)\)', _orig_stem, re.IGNORECASE)
        _prequel_marker = f' ({_safe(_prequel_m.group(1))})' if _prequel_m else ''

        if series:
            def _norm_cmp(s):
                return s.lower().replace('ё', 'е').strip()

            series_nc = _norm_cmp(series)
            title_nc = _norm_cmp(raw_title)

            if title_nc == series_nc:
                # title полностью совпадает с серией — включать его нет смысла
                return f"{author} - {_safe(series)}{tome}{_prequel_marker}.fb2"

            if title_nc.startswith(series_nc):
                # title начинается с серии — убираем префикс
                raw_title = raw_title[len(series):].lstrip('. \t')

            title = _safe(raw_title)
            if title:
                return f"{author} - {_safe(series)}. {title}{tome}{_prequel_marker}.fb2"
            else:
                return f"{author} - {_safe(series)}{tome}{_prequel_marker}.fb2"
        else:
            title = _safe(raw_title)
            return f"{author} - {title}{tome}{_prequel_marker}.fb2"

    def _move_files(
        self,
        records: List,
        folder_structure: Dict,
        progress_callback: Optional[Callable] = None
    ) -> List:
        """Move files to library structure.
        
        Args:
            records: List of BookRecord objects
            folder_structure: Dictionary with folder mapping
            progress_callback: Progress callback function
            
        Returns:
            List of successfully moved records with updated file_path
        """
        self._log("Начало перемещения файлов")
        self._log(f"Всего записей: {len(records)}, в структуре: {len(folder_structure)}")
        
        # Log first few items in folder_structure
        if folder_structure:
            for file_path in list(folder_structure.keys())[:3]:
                self._log(f"  В структуре: {file_path}")
        
        deleted_duplicates = len(records) - len(folder_structure)
        if deleted_duplicates > 0:
            self._log(f"🗑️  {deleted_duplicates} дубликатов удалены")
        
        moved_records = []
        
        for i, record in enumerate(records):
            # «Стоп»: прерываем перенос перед следующим файлом — уже
            # перенесённые вернутся вызывающему коду и попадут в БД.
            if progress_callback:
                try:
                    progress_callback(50 + int(i / max(len(records), 1) * 30), 100,
                                      f"Перемещение в библиотеку: {i + 1}/{len(records)}")
                except InterruptedError:
                    self._stop_requested = True
                    self._log("⏹ Остановка: перенос прерван, уже перенесённые файлы вносятся в БД")
                    break
            # Delete if no structure (duplicate)
            if record.file_path not in folder_structure:
                self._log(f"[{i+1}/{len(records)}] 🗑️  УДАЛЕН: {record.file_path} (дубликат - уже в БД)")
                try:
                    file_to_delete = self.last_scan_path / record.file_path
                    if long_path(file_to_delete).exists():
                        os.unlink(long_path(str(file_to_delete)))
                        self._log("       ✓ Успешно удален")
                        self.stats['duplicates_deleted'] = self.stats.get('duplicates_deleted', 0) + 1
                    else:
                        self._log("       ⚠️  Файл не найден")
                except Exception as e:
                    self._log(f"       ✗ Ошибка при удалении: {str(e)}")
                    self.stats['errors'] += 1
                continue
            
            self._log(f"[{i+1}/{len(records)}] ◆ Обработка: {record.file_path}")
            
            try:
                genre, author, display_root, series, subseries = folder_structure[record.file_path]

                # Build target path. Папка обёртки/серии/подсерии, которая уже
                # есть с другим регистром или «ё» («Тайный Город» при входящем
                # «Тайный город», 2026-11-26), — она же, а не соседняя новая.
                target_dir = self.library_path / genre / author
                for _part in (display_root, series, subseries):
                    if _part:
                        target_dir = target_dir / self._existing_child_variant(target_dir, _part)

                # Path traversal guard: ensure target stays inside library_path
                if not is_within(target_dir, self.library_path):
                    self._log(f"✖️ Попытка выхода за пределы библиотеки: {target_dir}")
                    self.stats['errors'] += 1
                    continue

                # Create directories
                target_dir.mkdir(parents=True, exist_ok=True)

                # Build source and target file paths
                source_file = self.last_scan_path / record.file_path
                kind, covered, _confident = self._classify_record(record)
                target_name = self._build_target_filename(record, kind, covered)
                target_name = self._shorten_filename_for_path_limit(target_dir, target_name)
                target_file = target_dir / target_name
                
                # Check if file already exists at target.
                #
                # Итоговое имя (с суффиксом вида "(Гепталогия)") строится
                # ДЕТЕРМИНИРОВАННО из автора+серии+числа охваченных томов
                # (см. _build_target_filename — ветка _sole_full_compilation_paths).
                # Совпадение с уже существующим файлом означает: библиотека
                # уже содержит компиляцию ЭТОЙ ЖЕ серии этого же автора с ЭТИМ
                # ЖЕ числом томов — источник практически наверняка избыточная
                # копия (нашлась заново после того, как оригинал уже был
                # синхронизирован в более раннем прогоне). Реальный случай:
                # Васильев Андрей / Ученики Ворона — "1-7.fb2" оставался в
                # исходной папке НАВСЕГДА, т.к. проверка только пропускала
                # перемещение, не решая судьбу теперь избыточного источника.
                #
                # Если источник БОЛЬШЕ уже лежащего файла (потенциально более
                # полная версия) — заменяем старый файл источником: удаляем
                # старый и проваливаемся в обычную логику перемещения ниже
                # (она сама переместит источник на освободившееся место и
                # пропатчит теги, как для любого нового файла).
                #
                # Уже лежащий в библиотеке файл может быть СЖАТ (см. функцию
                # "Сжать" в Library) — тогда на диске он называется не
                # "<target_name>", а "<target_name>.zip". Проверяем оба
                # варианта, иначе коллизия с уже сжатым файлом остаётся
                # незамеченной, и источник молча ложится рядом как дубликат.
                target_file_zip = target_dir / (target_name + '.zip')
                existing_target = (
                    target_file if target_file.exists()
                    else (target_file_zip if target_file_zip.exists() else None)
                )
                replaced = False
                if existing_target is not None:
                    replaced = self._resolve_target_collision(source_file, existing_target)
                    self.stats['duplicates_found'] += 1
                    if not replaced:
                        continue

                # Move file
                if long_path(source_file).exists():
                    self._log(f"  → Перемещение: {source_file.name}")
                    shutil.move(long_path(str(source_file)), long_path(str(target_file)))
                    self._log("  ✓ Успешно перемещён")
                    # Владельцы: заменённая полнее версия той же книги остаётся
                    # у прежних владельцев (сжатый старый файл — переезд на
                    # несжатое имя), плюс владелец пришедшего файла.
                    if replaced and existing_target != target_file:
                        ownership_hooks.transfer(existing_target, target_file)
                    ownership_hooks.assign(target_file)
                    self.stats['files_moved'] += 1
                    author_dir = str(self.library_path / genre / author)
                    if author_dir not in self.stats['touched_author_dirs']:
                        self.stats['touched_author_dirs'].add(author_dir)
                        if self.pending_compile is not None:
                            self.pending_compile.add({author_dir})

                    # Patch FB2 metadata: author, series, book-title.
                    # Автор: перезаписываем только если:
                    #   а) исходных авторов < 3 (коллективные сборники не трогаем)
                    #   б) proposed_author — не коллективный маркер (Соавторство / Сборник / …)
                    # Если proposed_author — коллективный маркер, файл всё равно перемещается
                    # в папку с этим именем, но авторы внутри FB2 остаются оригинальными.
                    # Заголовок: если file_title ошибочен (содержит имя автора) или
                    # отличается от реального — записываем правильный из имени файла.
                    _COLLECTIVE_AUTHORS = {
                        'соавторство', 'сборник', 'антология', 'коллектив авторов',
                        'разные авторы', 'various authors', 'anthology',
                    }
                    _prop_auth_lower = (record.proposed_author or '').strip().lower()
                    _is_collective = _prop_auth_lower in _COLLECTIVE_AUTHORS
                    orig_auth_count = len([
                        a for a in re.split(r'[;,]+', record.metadata_authors or '')
                        if a.strip()
                    ])
                    patch_author = (
                        None if _is_collective or orig_auth_count >= 3
                        else record.proposed_author
                    )
                    patch_title = None
                    derived = self._derive_title_from_filename(record)
                    if derived:
                        if self._is_title_erroneous(record.file_title, record.proposed_author):
                            patch_title = derived
                        elif self._title_with_series_prefix(record.file_title, derived):
                            # Баг №148: «Серия N. Название» из имени файла — это
                            # настоящее название с приставкой серии, не замена ему.
                            patch_title = None
                        elif (record.file_title or '').strip().lower() != derived.lower():
                            patch_title = derived
                    self._patch_fb2_tags(
                        target_file,
                        patch_author,
                        record.proposed_series or "",
                        patch_title,
                        series_number=record.series_number or None,
                        root_sequence=self._umbrella_root_sequence(record, source_file),
                    )
                    target_file = self._compress_in_library(target_file)

                    # Update record with new path (relative to library_path)
                    record.file_path = str(target_file.relative_to(self.library_path))
                    moved_records.append(record)
                    self._log(f"    Новый путь: {record.file_path}")
                else:
                    self._log(f"  ✗ Ошибка: файл не найден: {source_file}")
                    self.stats['errors'] += 1
                    
            except Exception as e:
                self._log(f"ОШИБКА при перемещении {record.file_path}: {str(e)}")
                import traceback
                self._log(f"Stacktrace: {traceback.format_exc()}")
                self.stats['errors'] += 1
        
        self._log(f"Перемещение завершено: {len(moved_records)} файлов переместили")
        return moved_records
    
    def _same_text_as_library(self, record, library_rel: str) -> bool:
        """Текст поступающей книги совпадает с текстом книги в библиотеке
        (fb2_body_text: без описания, тегов и картинок). Не прочиталось — False:
        тогда решает ручная сверка."""
        existing_path = self.library_path / Path(library_rel.replace('\\', '/'))
        if not long_path(existing_path).exists() and existing_path.suffix.lower() == '.fb2':
            existing_path = existing_path.with_name(existing_path.name + '.zip')  # запись БД — до сжатия
        try:
            incoming = fb2_body_text(read_fb2_bytes(self.last_scan_path / record.file_path))
            existing = fb2_body_text(read_fb2_bytes(existing_path))
        except (OSError, zipfile.BadZipFile):
            return False
        return bool(incoming) and incoming == existing

    def _library_inside_incoming(self, record, library_rel: str) -> bool:
        """Книга библиотеки почти целиком (от 90 %) внутри поступающей, а
        поступающая — заметно больше её. Только когда есть индекс текстов
        (он и уберёт вошедшую после переноса) и вошедшую никто не читает —
        иначе решает человек на сверке."""
        if getattr(self, 'memory', None) is None:
            return False
        existing_path = self.library_path / Path(library_rel.replace('\\', '/'))
        if not long_path(existing_path).exists() and existing_path.suffix.lower() == '.fb2':
            existing_path = existing_path.with_name(existing_path.name + '.zip')  # запись БД — до сжатия
        try:
            incoming = text_fingerprint.text_print(read_fb2_bytes(self.last_scan_path / record.file_path))
            existing = text_fingerprint.text_print(read_fb2_bytes(existing_path))
        except (OSError, ValueError, zipfile.BadZipFile):
            return False
        if not incoming.comparable or not existing.comparable:
            return False
        found = text_fingerprint.classify(len(incoming.sample & existing.sample),
                                          len(incoming.sample), len(existing.sample))
        if not found or found[2] < text_fingerprint.INSIDE or found[1] >= text_fingerprint.INSIDE:
            return False        # не внутри; «тот же текст» — дубль, его решает проверка выше
        return not ownership_hooks.in_use(existing_path)

    def _delete_incoming(self, record) -> bool:
        """Удалить поступающий файл-дубль из исходной папки."""
        try:
            path = self.last_scan_path / record.file_path
            if long_path(path).exists():
                os.unlink(long_path(str(path)))
                self._log("       ✓ Удален")
                self.stats['duplicates_deleted'] = self.stats.get('duplicates_deleted', 0) + 1
                return True
            self._log("       ⚠️  Файл не найден для удаления")
        except Exception as e:
            self._log(f"       ✗ Ошибка при удалении: {str(e)}")
            self.stats['errors'] += 1
        return False

    def _fuller_than_library(self, record, dup_key) -> bool:
        """Поступающая книга больше по содержимому (без сжатия) каждой своей
        копии в библиотеке по записям БД с тем же ключом. Нет копий на диске —
        False (решает обычная проверка дубликатов)."""
        try:
            incoming = len(read_fb2_bytes(self.last_scan_path / record.file_path))
        except OSError:
            return False
        sizes = []
        for rel in getattr(self, '_existing_paths', {}).get(dup_key, ()):
            path = self.library_path / Path(rel.replace('\\', '/'))
            try:
                if path.exists():
                    sizes.append(len(read_fb2_bytes(path)))
            except OSError:
                continue
        return bool(sizes) and incoming > max(sizes)

    def _compress_in_library(self, path: Path) -> Path:
        """Книга ложится в библиотеку сразу сжатой (.fb2.zip) — как после
        «Сжать». Раньше синхронизация клала .fb2, и до ручного сжатия книга
        занимала вдвое больше места, а ночное зеркало увозило её на сервер-2
        несжатой (2026-11-05: 2 390 книг). Не сжалась (уже есть .fb2.zip с тем
        же именем, ошибка записи) — остаётся .fb2, синхронизация идёт дальше."""
        from .fb2_utils import compress_fb2_file

        if path.name.lower().endswith('.zip'):
            return path
        try:
            compress_fb2_file(path)
        except Exception as e:
            self._log(f"    ⚠ Не сжат ({e}) — остаётся {path.name}")
            return path
        zipped = path.with_name(path.name + '.zip')
        ownership_hooks.transfer(path, zipped)
        self._log(f"    Сжат: {zipped.name}")
        return zipped

    def _update_database(
        self,
        records: List,
        progress_callback: Optional[Callable] = None
    ) -> None:
        """Insert records into database.
        
        Args:
            records: List of BookRecord objects (successfully moved files)
            progress_callback: Progress callback function
        """
        self._log(f"Обновление базы данных: {self.db_path}")
        self._log(f"Количество записей для внесения: {len(records)}")
        
        if not records:
            self._log("ВНИМАНИЕ: Нет файлов для внесения в БД")
            self._log("Проверьте, были ли файлы успешно перемещены")
            return
        
        try:
            conn = sqlite3.connect(str(self.db_path))
            cursor = conn.cursor()

            _ensure_books_table(cursor)

            now = datetime.now().isoformat()
            rows_to_insert = []

            for i, record in enumerate(records):
                # Progress update
                if progress_callback and i % 10 == 0:
                    progress_callback(80 + (i / len(records) * 10), 100,
                                    f"Запись в БД: {i+1}/{len(records)}")
                
                try:
                    file_hash = self._calculate_file_hash(
                        self.library_path / record.file_path
                    )
                    rows_to_insert.append((
                        record.proposed_author,
                        record.author_source,
                        record.proposed_series,
                        record.series_source,
                        getattr(record, 'series_number', ''),
                        getattr(record, 'subseries', ''),
                        record.file_title,
                        record.file_path,
                        file_hash,
                        record.metadata_genre,
                        now, now, now,
                    ))
                except Exception as e:
                    self._log(f"ОШИБКА при подготовке записи {record.file_path}: {str(e)}")
                    self.stats['errors'] += 1

            if rows_to_insert:
                # Баг №143: файл, заменивший в библиотеке уже лежащий там
                # (_resolve_target_collision), получает тот же file_path, что
                # и старая запись. Простой INSERT падал на UNIQUE, исключение
                # обрывало executemany целиком, и в БД не попадала НИ ОДНА
                # запись прогона (сервер 2026-10-13: 1 710 файлов перенесено,
                # 0 записано; в библиотеке ~8 900 файлов без записи от прошлых
                # прогонов). Запись с тем же путём — это обновление.
                cursor.executemany(_UPSERT_BOOK_SQL, rows_to_insert)

            inserted_count = len(rows_to_insert) - self.stats.get('errors', 0)
            self._log(f"Коммит базы данных... ({inserted_count} записей)")
            conn.commit()
            self._log("Коммит завершён успешно")
            self._log(f"Записано в БД: {inserted_count} записей")
            
        except Exception as e:
            self._log(f"ОШИБКА при обновлении БД: {str(e)}")
            import traceback
            self._log(f"Stacktrace: {traceback.format_exc()}")
            self.stats['errors'] += 1
        finally:
            try:
                conn.close()
            except Exception:
                pass
    
    _TITLE_INFO_RE = re.compile(r'<(?:\w+:)?title-info\b.*?</(?:\w+:)?title-info\s*>', re.S)
    _FIRST_SEQUENCE_RE = re.compile(r'<(?:\w+:)?sequence\b([^>]*)>')
    _VOLUME_SUFFIX_RE = re.compile(r'\bт\.\s*(\d+(?:[.\-]\d+)?)\s*$')

    def rename_library_author(self, old: str, new: str, apply: bool = False,
                              log: Optional[Callable] = None) -> Dict[str, int]:
        """Переименовать автора, уже лежащего в библиотеке (баг №158).

        Когда меняется то, как пайплайн пишет имя автора («Призывающий Оро» →
        «Оро Призывающий»), следующая синхронизация положила бы его новые книги
        в другую папку — автор раздвоился бы. Для каждой папки жанра:
        <жанр>/<old> → <жанр>/<new> (в уже существующую — слиянием), файлы
        «old - …» → «new - …», тег <author> — как пишет синхронизация
        (_patch_fb2_tags), записи БД библиотеки — новый путь и автор. Файл,
        чьё новое имя уже занято, не трогается (в отчёте). apply=False —
        только отчёт, ничего не меняется. Каталог OPDS подхватит новые пути
        при плановом сканировании.
        """
        log = log or (lambda m: None)
        stats = {'files': 0, 'moved': 0, 'conflicts': 0, 'errors': 0, 'db_rows': 0}
        conn = None
        if apply and self.db_path.exists():
            conn = sqlite3.connect(str(self.db_path))
        try:
            for genre_dir in sorted(p for p in self.library_path.iterdir() if p.is_dir()):
                src_dir = genre_dir / old
                if not src_dir.is_dir():
                    continue
                dst_dir = genre_dir / new
                log(f"{src_dir.relative_to(self.library_path)} → {dst_dir.relative_to(self.library_path)}"
                    + (" (слияние с существующей папкой)" if dst_dir.exists() else ""))
                for src in sorted(p for p in src_dir.rglob('*') if p.is_file()):
                    stats['files'] += 1
                    rel_inside = src.relative_to(src_dir)
                    name = src.name
                    if name.startswith(f"{old} - "):
                        name = f"{new} - " + name[len(old) + 3:]
                    dst = dst_dir / rel_inside.parent / name
                    if dst.exists():
                        stats['conflicts'] += 1
                        log(f"  ⚠ занято, не трогаю: {dst.relative_to(self.library_path)}")
                        continue
                    stats['moved'] += 1
                    if not apply:
                        continue
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src), str(dst))
                        ownership_hooks.transfer(src, dst)
                        if name.lower().endswith(('.fb2', '.fb2.zip')):
                            self._patch_fb2_tags(dst, new, "", None)
                        if conn is not None:
                            old_rel = src.relative_to(self.library_path)
                            cur = conn.execute(
                                "UPDATE books SET file_path = ?, author = ? WHERE file_path IN (?, ?)",
                                (str(dst.relative_to(self.library_path)), new,
                                 str(old_rel), old_rel.as_posix()))
                            stats['db_rows'] += cur.rowcount
                    except Exception as exc:  # noqa: BLE001 — один файл не должен остановить остальные
                        stats['errors'] += 1
                        log(f"  ✗ {src.name}: {exc}")
                if apply:
                    for d in sorted((p for p in src_dir.rglob('*') if p.is_dir()), reverse=True) + [src_dir]:
                        try:
                            d.rmdir()
                        except OSError:
                            pass
            if conn is not None:
                conn.commit()
        finally:
            if conn is not None:
                conn.close()
        return stats

    def index_missing_library_files(self, log: Optional[Callable] = None) -> Dict[str, int]:
        """Добавить в БД библиотеки записи для файлов, у которых их нет.

        Баг №143: из-за UNIQUE-конфликта при записи прогоны синхронизации
        не вносили в БД ни одной записи (на сервере — ~8 900 файлов
        библиотеки без записи). БД нужна, чтобы при следующих синхронизациях
        распознавать дубли уже лежащих книг. Запись восстанавливается так,
        как её внесла бы синхронизация: жанр и автор — из папок
        «Жанр/Автор/…», серия — из папок между автором и файлом (в
        написании первого <sequence>, если он им соответствует: без серии
        синхронизация оставляет в файле исходный <sequence> издательства),
        номер — из «т. N» в имени файла, иначе из <sequence number>,
        название — из <book-title>.
        """
        from .fb2_utils import read_fb2_head

        log = log or self._log
        stats = {"library_files": 0, "already_indexed": 0, "added": 0, "errors": 0}
        conn = sqlite3.connect(str(self.db_path))
        try:
            cursor = conn.cursor()
            _ensure_books_table(cursor)
            known = {row[0] for row in cursor.execute("SELECT file_path FROM books")}
            now = datetime.now().isoformat()
            rows = []
            for root, _dirs, files in os.walk(self.library_path):
                for name in files:
                    low = name.lower()
                    if not (low.endswith('.fb2') or low.endswith('.fb2.zip')):
                        continue
                    stats["library_files"] += 1
                    full = Path(root) / name
                    rel = full.relative_to(self.library_path).as_posix()
                    # сжатый файл («Сжать») мог остаться в БД под путём без .zip
                    if rel in known or (low.endswith('.zip') and rel[:-4] in known):
                        stats["already_indexed"] += 1
                        continue
                    try:
                        rows.append(self._library_row_from_file(full, rel, now, read_fb2_head))
                    except Exception as e:  # noqa: BLE001 — один файл не должен срывать индексацию
                        stats["errors"] += 1
                        log(f"ОШИБКА индексации {rel}: {e}")
            cursor.executemany(_UPSERT_BOOK_SQL, rows)
            conn.commit()
            stats["added"] = len(rows)
        finally:
            conn.close()
        log(f"Индексация библиотеки: файлов {stats['library_files']}, уже в БД "
            f"{stats['already_indexed']}, добавлено {stats['added']}, ошибок {stats['errors']}")
        return stats

    def _library_row_from_file(self, full: Path, rel: str, now: str, read_head) -> tuple:
        parts = rel.split('/')
        genre = parts[0] if len(parts) > 2 else ''
        author = parts[1] if len(parts) > 2 else ''
        folders = parts[2:-1]
        stem = re.sub(r'\.fb2(?:\.zip)?$', '', parts[-1], flags=re.I)

        raw = read_head(full)
        m = re.search(rb'encoding\s*=\s*["\']([^"\']+)', raw[:200])
        try:
            text = raw.decode(m.group(1).decode('ascii') if m else 'utf-8', errors='replace')
        except LookupError:
            text = raw.decode('utf-8', errors='replace')
        ti_m = self._TITLE_INFO_RE.search(text)
        ti = ti_m.group(0) if ti_m else ''
        bt_m = re.search(r'<(?:\w+:)?book-title[^>]*>(.*?)</', ti, re.S)
        title = _html_mod.unescape(bt_m.group(1)).strip() if bt_m else stem

        seq_name, seq_num = '', ''
        sq_m = self._FIRST_SEQUENCE_RE.search(ti)
        if sq_m:
            nm = re.search(r'name\s*=\s*["\']([^"\']*)', sq_m.group(1))
            nu = re.search(r'number\s*=\s*["\']([^"\']*)', sq_m.group(1))
            seq_name = _html_mod.unescape(nm.group(1)).strip() if nm else ''
            seq_num = nu.group(1).strip() if nu else ''

        series = ''
        if folders:
            def _n(s):
                return re.sub(r'\W+', ' ', s.lower().replace('ё', 'е')).strip()
            folder_variants = {_n('\\'.join(folders)), _n(folders[-1]), _n('\\'.join(folders[-2:]))}
            series = seq_name if seq_name and _n(seq_name) in folder_variants else '\\'.join(folders)

        vol_m = self._VOLUME_SUFFIX_RE.search(stem)
        number = vol_m.group(1) if vol_m else (seq_num if series else '')
        return (
            author, 'library_reindex', series, 'library_reindex' if series else '',
            number, '', title, rel, self._calculate_file_hash(full), genre,
            now, now, now,
        )

    def _cleanup_empty_folders(self, filter_paths=None) -> None:
        """Remove folders from source directory after FB2 files have been moved.

        Deletes every subdirectory of last_scan_path that contains no FB2 files
        (recursively), regardless of other file types remaining in it.
        The root working directory (last_scan_path) is never deleted.

        Args:
            filter_paths: Optional set of absolute Path objects (see
                allowed_folders/_filter in synchronize()). When given, only
                these folders and their subtrees are considered — a
                checkbox-restricted sync run must not sweep away unrelated
                empty folders elsewhere under last_scan_path.
        """
        self._log(f"Очистка папок в: {self.last_scan_path}")

        try:
            if filter_paths:
                for path in sorted(filter_paths):
                    self._remove_dir_if_no_fb2(path)
            else:
                for item in sorted(self.last_scan_path.iterdir()):
                    if item.is_dir():
                        self._remove_dir_if_no_fb2(item)
            self._log(f"Удалено папок: {self.stats['folders_deleted']}")
        except Exception as e:
            self._log(f"Ошибка при очистке папок: {str(e)}")

    def _has_fb2_files(self, path: Path) -> bool:
        """Return True if path contains any .fb2 or .fb2.zip files recursively."""
        return _has_fb2_util(path)

    def _remove_dir_if_no_fb2(self, path: Path) -> None:
        """Remove directory tree if it contains no FB2 files.

        Args:
            path: Directory to evaluate and possibly remove
        """
        if not path.is_dir():
            return

        if self._has_fb2_files(path):
            # Still has FB2 files — recurse into subdirectories only
            for item in path.iterdir():
                if item.is_dir():
                    self._remove_dir_if_no_fb2(item)
        else:
            # No FB2 files left — remove the whole subtree
            try:
                shutil.rmtree(path)
                self.stats['folders_deleted'] += 1
                self._log(f"Удалена папка: {path}")
            except Exception as e:
                self._log(f"Не удалось удалить папку {path}: {e}")
    
    def _get_existing_entries(self) -> set:
        """Get existing entries from database.

        Returns:
            Set of (author, series, title, series_number) tuples
        """
        existing = set()

        try:
            if not self.db_path.exists():
                self._log(f"БД не найдена: {self.db_path}")
                return existing

            conn = sqlite3.connect(str(self.db_path))
            cursor = conn.cursor()

            cursor.execute("""
                SELECT author, series, title, series_number, file_path FROM books
            """)

            rows = cursor.fetchall()
            self._log(f"Прочитано из БД: {len(rows)} существующих записей")

            self._existing_paths = defaultdict(list)
            for row in rows:
                key = (row[0], row[1], row[2], row[3] or '')
                existing.add(key)
                if row[4]:
                    self._existing_paths[key].append(row[4])

            conn.close()
        except Exception as e:
            self._log(f"Ошибка при чтении БД: {str(e)}")
            import traceback
            self._log(f"Stacktrace: {traceback.format_exc()}")
        
        return existing
    
    def _calculate_file_hash(self, file_path: Path, chunk_size: int = 8192) -> str:
        """Calculate SHA256 hash of file.
        
        Args:
            file_path: Path to file
            chunk_size: Size of chunks to read
            
        Returns:
            Hexadecimal hash string
        """
        try:
            hash_obj = hashlib.sha256()
            
            with open(long_path(file_path), 'rb') as f:
                while True:
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    hash_obj.update(chunk)
            
            return hash_obj.hexdigest()
        except Exception as e:
            self.logger.log(f"Ошибка при расчёте хеша {file_path}: {str(e)}")
            return ""
    
    # ------------------------------------------------------------------
    # FB2 tag patching
    # ------------------------------------------------------------------

    @staticmethod
    def _derive_title_from_filename(record) -> Optional[str]:
        """Извлечь чистое название книги из имени файла.

        Паттерны:
        - "Автор - Название.fb2" → "Название"
        - "01_Название.fb2" → "Название"
        - "Название.fb2" → "Название"
        """
        import os
        stem = os.path.splitext(os.path.basename(record.file_path))[0]

        # Убираем ведущий числовой префикс: "01_", "1. ", "01 - "
        stem = re.sub(r'^\d{1,4}[\s._\-]+', '', stem).strip()

        # Если есть паттерн "Автор - Название", берём часть после " - "
        if ' - ' in stem:
            parts = stem.split(' - ', 1)
            candidate = parts[1].strip()
            if candidate:
                return SynchronizationService._strip_series_prefix(candidate, record.proposed_series)

        return stem.strip() if stem.strip() else None

    @staticmethod
    def _strip_series_prefix(title: str, series: Optional[str]) -> str:
        """«Серия N. Название» → «Название» по известной серии записи (и её
        подсерии: «Сумеречные охотники 1. Адские механизмы 2. Механический
        ангел» → «Механический ангел»). Баг №148: приставка уходила в <book-title>."""
        parts = [p.strip() for p in (series or '').split('\\') if p.strip()]
        result = title
        changed = True
        while changed and parts:
            changed = False
            for part in parts:
                m = re.match(re.escape(part.replace('ё', 'е')) + r'\s+\d{1,4}(?:\s*[-–—]\s*\d{1,4})?\s*[.:]\s+',
                             result.replace('ё', 'е'), re.IGNORECASE)
                if m and m.end() < len(result):
                    result = result[m.end():].strip()
                    changed = True
        return result or title

    class _Span:
        def __init__(self, start: int, end: int, tag: str):
            self._s, self._e, self._tag = start, end, tag

        def start(self) -> int:
            return self._s

        def end(self) -> int:
            return self._e

        def group(self, _n: int = 0) -> str:
            return self._tag

    @classmethod
    def _sequence_element(cls, text: str, name_re: Optional[str] = None):
        """Первый элемент <sequence> ЦЕЛИКОМ — с вложенными <sequence> и
        закрывающим тегом (баг №148: заменялся только открывающий тег
        «<sequence name="А"><sequence name="Б"/></sequence>», и в файле
        оставался лишний </sequence> — FB2 становился некорректным XML).
        name_re — только элемент с таким именем (regex, уже экранированный).
        Возвращает объект со start()/end()/group(0) (открывающий тег) или None."""
        name_part = (r'[^>]*name\s*=\s*["\']' + name_re + r'["\']') if name_re else ''
        m = re.search(r'<sequence\b' + name_part + r'[^>]*?(/?)\s*>', text, re.IGNORECASE)
        if not m:
            return None
        if m.group(1) == '/':
            return cls._Span(m.start(), m.end(), m.group(0))
        depth, pos = 1, m.end()
        for t in re.finditer(r'<(/?)sequence\b[^>]*?(/?)\s*>', text[pos:], re.IGNORECASE):
            if t.group(1) == '/':
                depth -= 1
            elif t.group(2) != '/':
                depth += 1
            if depth == 0:
                return cls._Span(m.start(), pos + t.end(), m.group(0))
        return cls._Span(m.start(), m.end(), m.group(0))  # без закрывающего — только тег

    @staticmethod
    def _title_with_series_prefix(file_title: str, derived: str) -> bool:
        """Название из имени файла = настоящее название с приставкой серии:
        «Власть пса 1. Власть пса», «Сумеречные охотники 1. Адские механизмы 1.
        Механический ангел» при <book-title> «Механический ангел» (баг №148).
        Раньше такая строка записывалась в <book-title> вместо названия."""
        title = (file_title or '').strip().lower().replace('ё', 'е')
        cand = (derived or '').strip().lower().replace('ё', 'е')
        if not title or len(cand) <= len(title) or not cand.endswith(title):
            return False
        prefix = cand[:-len(title)]
        return bool(re.search(r'\d+\s*[.\-–—:]?\s*$', prefix))

    @staticmethod
    def _umbrella_root_sequence(record, source_file: Path) -> Optional[Tuple[str, int]]:
        """(корень, номер подцикла) для тома подцикла «зонтика» — номер из
        исходного имени файла «Корень N. Подцикл M. …» (баг №148); иначе None."""
        from .evidence import UMBRELLA_ARC_SN_SOURCE
        series = record.proposed_series or ''
        if record.series_number_source != UMBRELLA_ARC_SN_SOURCE or '\\' not in series:
            return None
        root = series.split('\\', 1)[0].strip()
        m = re.search(re.escape(root.replace('ё', 'е')) + r'\s+(\d{1,3})\.',
                      source_file.stem.replace('ё', 'е'), re.IGNORECASE)
        return (root, int(m.group(1))) if m else None

    @staticmethod
    def _is_title_erroneous(file_title: str, proposed_author: str) -> bool:
        """Определить, является ли <book-title> ошибочным (содержит имя автора).

        Сравниваем нормализованные слова: если слова из proposed_author
        покрывают большинство слов title — это не настоящий заголовок.
        """
        if not file_title or not proposed_author:
            return False

        def _norm(s: str) -> set:
            return {w.lower().replace('ё', 'е') for w in re.split(r'\W+', s) if len(w) >= 3}

        title_words = _norm(file_title)
        author_words = _norm(proposed_author)
        if not title_words:
            return False
        overlap = title_words & author_words
        # Если ≥70% слов заголовка совпадают со словами автора — заголовок ошибочный
        return len(overlap) / len(title_words) >= 0.7

    @staticmethod
    def _pretty_print_description(content: str) -> str:
        """Переформатировать секцию <description> с красивыми отступами.

        Безопасно: парсим только <description>…</description>, секции <body>
        не трогаем (там инлайн-разметка, где пробелы важны).
        При любой ошибке парсинга возвращаем исходный content без изменений.
        """
        import xml.dom.minidom as _minidom

        desc_m = re.search(
            r'(<(?:fb:)?description>)(.*?)(</(?:fb:)?description>)',
            content, re.DOTALL | re.IGNORECASE,
        )
        if not desc_m:
            return content

        raw_desc = desc_m.group(0)
        try:
            # Оборачиваем в корневой элемент для парсинга
            dom = _minidom.parseString(f'<?xml version="1.0"?>{raw_desc}'.encode('utf-8'))
            pretty = dom.toprettyxml(indent='  ', encoding=None)
            # Убираем добавленную XML-декларацию и пустые строки
            lines = [
                ln for ln in pretty.splitlines()
                if ln.strip() and not ln.strip().startswith('<?xml')
            ]
            formatted = '\n'.join(lines)
        except Exception:
            return content  # парсинг не удался — оставляем как есть

        return content[:desc_m.start()] + formatted + content[desc_m.end():]

    def _patch_fb2_tags(
        self,
        fb2_path: Path,
        proposed_author: Optional[str],
        proposed_series: str,
        proposed_title: Optional[str] = None,
        series_number: Optional[str] = None,
        root_sequence: Optional[Tuple[str, int]] = None,
        drop_series: bool = False,
    ) -> bool:
        """Overwrite <author>, <sequence> and <book-title> tags in a FB2 file.

        series_number — номер тома в серии (тот же, что «т. N» в новом имени
        файла); без него сохраняется номер первой исходной <sequence>.
        root_sequence — (корень, номер подцикла) для подцикла «зонтика»
        («Сумеречные охотники», 1): пишется отдельной <sequence>, чтобы номер
        подцикла пережил переименование файла (баг №148).

        The file is read and written back with its **original** encoding
        (detected from the XML declaration or trial-decoded).

        Args:
            fb2_path:        Absolute path to the already-moved FB2 file.
            proposed_author: Author string in "Фамилия Имя[, …]" format.
                             ``None`` — leave existing <author> tags untouched.
            proposed_series: Series name to write into <sequence name="…"/>.
                             Empty string — leave existing <sequence> untouched.
            proposed_title:  Book title to write into <book-title>.
                             ``None`` — leave existing <book-title> untouched.
            drop_series:     убрать все <sequence> (ложная серия — имя автора
                             вместо серии); с proposed_series — вместо них одна.

        Returns:
            False — теги не записаны (ошибка в журнале), иначе True.
        """
        if proposed_author is None and not proposed_series and proposed_title is None and not drop_series:
            return True

        try:
            raw_bytes = read_fb2_bytes(fb2_path)  # прозрачно распаковывает fb2.zip

            # ---- detect encoding ----
            declared_enc = None
            decl_m = re.search(
                rb'<\?xml[^>]*encoding\s*=\s*["\']([^"\']+)["\']',
                raw_bytes, re.IGNORECASE,
            )
            if decl_m:
                try:
                    declared_enc = decl_m.group(1).decode('ascii', errors='ignore')
                except Exception:
                    pass

            enc_candidates = []
            # UTF-16 с BOM: декларация в байтах не находится (байты через ноль) —
            # «Ивакин Алексей, Ким Сергей - Флешка» (сервер 2026-11-02).
            if raw_bytes[:2] in (b'\xff\xfe', b'\xfe\xff'):
                enc_candidates.append('utf-16')
            if declared_enc:
                enc_candidates.append(declared_enc)
            enc_candidates.extend(['utf-8-sig', 'utf-8', 'cp1251', 'latin-1'])

            seen_enc: set = set()
            content: Optional[str] = decode_mislabeled_utf8(raw_bytes, declared_enc)
            content_encoding = 'utf-8'

            for enc in enc_candidates if content is None else ():
                norm = enc.lower().replace('-', '').replace('_', '')
                if norm in seen_enc:
                    continue
                seen_enc.add(norm)
                try:
                    candidate = raw_bytes.decode(enc, errors='strict')
                except (LookupError, UnicodeDecodeError):
                    continue
                if candidate.lstrip('\ufeff').lstrip().startswith(('<', '<?')):
                    content = candidate
                    content_encoding = enc
                    break

            if content is None:
                self._log(f"  ⚠️  Не удалось определить кодировку: {fb2_path.name}")
                return False

            # ---- strip / remember BOM ----
            has_bom = content.startswith('\ufeff')
            if has_bom:
                content = content[1:]

            # ---- locate <title-info> section ----
            ti_m = re.search(
                r'(<(?:fb:)?title-info>)(.*?)(</(?:fb:)?title-info>)',
                content, re.DOTALL,
            )
            if not ti_m:
                self._log(f"  ⚠️  <title-info> не найден в {fb2_path.name}")
                return False

            ti_open  = ti_m.group(1)
            ti_body  = ti_m.group(2)
            ti_close = ti_m.group(3)

            # namespace prefix used in this file
            ns = 'fb:' if ti_open.startswith('<fb:') else ''

            # ---- 1. patch author tags ----
            if proposed_author:
                authors = [a.strip() for a in re.split(r'[,;]+', proposed_author) if a.strip()]
                author_xmls = []
                for auth in authors:
                    parts = auth.split()
                    # Экранируем перед вставкой в XML — proposed_author приходит
                    # из эвристического пайплайна (сырые метаданные/имена папок),
                    # а не из уже провалидированных для путей переменных, и может
                    # содержать &, < или " (баг №85).
                    safe_parts = [_html_mod.escape(p) for p in parts]
                    if len(parts) == 1:
                        xml = (
                            f'<{ns}author>'
                            f'<{ns}last-name>{safe_parts[0]}</{ns}last-name>'
                            f'</{ns}author>'
                        )
                    else:
                        # Формат всегда "Фамилия Имя" — отчество не пишем в FB2
                        xml = (
                            f'<{ns}author>'
                            f'<{ns}last-name>{safe_parts[0]}</{ns}last-name>'
                            f'<{ns}first-name>{safe_parts[1]}</{ns}first-name>'
                            f'</{ns}author>'
                        )
                    author_xmls.append(xml)

                new_authors_block = '\n    '.join(author_xmls)

                # remove all existing <author> blocks (including whitespace around them)
                ti_body = re.sub(
                    r'\s*<(?:fb:)?author>.*?</(?:fb:)?author>',
                    '', ti_body, flags=re.DOTALL,
                )

                # insert before <book-title> (or prepend if absent)
                bt_m = re.search(r'<(?:fb:)?book-title', ti_body)
                if bt_m:
                    pos = bt_m.start()
                    ti_body = (
                        ti_body[:pos]
                        + '\n    ' + new_authors_block + '\n    '
                        + ti_body[pos:]
                    )
                else:
                    ti_body = '\n    ' + new_authors_block + ti_body

            # ---- 2. patch series tag ----
            if drop_series:
                ti_body = re.sub(r'\s*<(?:fb:)?sequence\b[^>]*?(?:/>|>.*?</(?:fb:)?sequence>)', '',
                                 ti_body, flags=re.DOTALL)
            if proposed_series:
                seq_m = self._sequence_element(ti_body)

                # Номер — тот, под которым том лежит в библиотеке («т. N» в имени
                # файла). Раньше всегда сохранялся номер ПЕРВОЙ исходной
                # <sequence>, а она часто про другую (под)серию: «… Хроники
                # Академии. Книга I (сборник)» — том 8 «Орудий Смерти», но
                # number="1"; в библиотеке метаданные спорили с именем файла
                # (баг №148). Без номера — сохраняем исходный, как раньше.
                number_attr = ''
                if series_number:
                    number_attr = f' number="{_html_mod.escape(series_number)}"'
                elif seq_m:
                    num_m = re.search(
                        r'number\s*=\s*["\']([^"\']*)["\']',
                        seq_m.group(0), re.IGNORECASE,
                    )
                    if num_m:
                        number_attr = f' number="{num_m.group(1)}"'

                # Экранируем — proposed_series может содержать &, < или " (баг №85).
                safe_series = _html_mod.escape(proposed_series)
                new_seq = f'<sequence name="{safe_series}"{number_attr}/>'
                if seq_m:
                    ti_body = ti_body[:seq_m.start()] + new_seq + ti_body[seq_m.end():]
                    insert_after = seq_m.start() + len(new_seq)
                else:
                    ti_body = ti_body.rstrip() + '\n    ' + new_seq + '\n  '
                    insert_after = ti_body.rfind(new_seq) + len(new_seq)
                if root_sequence:
                    # Остальные <sequence> с именем корня (обычно без номера)
                    # убираем целиком — иначе в файле два противоречащих корня.
                    root_name, root_n = root_sequence
                    root_esc = re.escape(_html_mod.escape(root_name))
                    head, tail = ti_body[:insert_after], ti_body[insert_after:]
                    while True:
                        m = self._sequence_element(tail, name_re=root_esc)
                        if not m:
                            break
                        tail = tail[:m.start()] + tail[m.end():]
                    ti_body = (head + f'\n    <sequence name="{_html_mod.escape(root_name)}" number="{root_n}"/>'
                               + tail)

            # ---- 3. patch book-title tag ----
            if proposed_title:
                safe_title = _html_mod.escape(proposed_title)
                bt_m = re.search(
                    r'<(?:fb:)?book-title>.*?</(?:fb:)?book-title>',
                    ti_body, re.DOTALL,
                )
                new_bt = f'<{ns}book-title>{safe_title}</{ns}book-title>'
                if bt_m:
                    ti_body = ti_body[:bt_m.start()] + new_bt + ti_body[bt_m.end():]
                else:
                    # Вставляем после блока авторов
                    ti_body = ti_body.rstrip() + '\n    ' + new_bt + '\n  '

            # ---- reconstruct content ----
            new_ti = ti_open + ti_body + ti_close
            result = content[:ti_m.start()] + new_ti + content[ti_m.end():]

            # ---- pretty-print <description> block ----
            # Переформатируем только секцию <description>…</description>,
            # не трогая <body> (там инлайн-теги, пробелы значимы).
            result = self._pretty_print_description(result)

            # Файл прочитан не в объявленной кодировке (encoding="latin-1" при
            # тексте в UTF-8) — декларация должна совпасть с записанным.
            if declared_enc and norm_encoding(declared_enc) != norm_encoding(content_encoding):
                result = set_xml_encoding(result, content_encoding)

            if has_bom:
                result = '\ufeff' + result

            # ---- write back with ORIGINAL encoding ----
            # Строго: с errors='replace' автор и название, которых нет в
            # кодировке файла, молча становились «????» (как жанр в №139).
            try:
                out_bytes = result.encode(content_encoding)
            except (UnicodeEncodeError, LookupError):
                self._log(f"  ✗ Теги не записаны: их нельзя записать в кодировке файла "
                          f"({content_encoding}), файл, вероятно, повреждён — {fb2_path.name}")
                return False

            write_fb2_bytes(fb2_path, out_bytes)  # сохраняет zip-формат если нужно
            self._log(f"  ✓ Теги обновлены ({content_encoding}): {fb2_path.name}")
            return True

        except Exception as e:
            import traceback
            self._log(f"  ✗ Ошибка обновления тегов {fb2_path.name}: {e}")
            self._log(traceback.format_exc())
            return False
