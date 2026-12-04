import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .fb2_utils import long_path

_log = logging.getLogger(__name__)

DEFAULT_CACHE_PATH = Path(__file__).parent / "metadata_cache.db"
_CONTENT_HASH_BYTES = 256 * 1024  # 256 KB — совпадает с gui_duplicate_finder._file_hash


# Файлы парсера, от которых зависит качество извлечения метаданных.
# При изменении любого из них весь кэш автоматически сбрасывается.
_PARSER_SOURCE_FILES = [
    'fb2_sax_extractor.py',
    'fb2_author_extractor.py',
    'passes/pass1_read_files.py',
]


def _compute_parser_version() -> str:
    """Вычислить хэш исходников парсера.

    Если код парсера изменился — хэш изменится → кэш будет сброшен
    при следующем запуске пайплайна.
    """
    h = hashlib.md5()
    base = Path(__file__).parent
    for rel in _PARSER_SOURCE_FILES:
        p = base / rel
        try:
            h.update(p.read_bytes())
        except OSError:
            h.update(rel.encode())
    return h.hexdigest()


class MetadataCache:
    """SQLite-based cache for FB2 file metadata to avoid re-parsing unchanged files.

    Автоматически сбрасывается при изменении исходников парсера —
    таким образом фиксы в логике всегда отражаются в результатах
    следующего запуска пайплайна без ручного вмешательства.
    """

    def __init__(self, cache_path: Optional[Path] = None):
        # По умолчанию — рядом с пакетом, как .library_cache.db: раньше путь был
        # относительным, и файл появлялся там, откуда запущен процесс (корень
        # проекта, src/, папка службы) — у каждого запуска свой кэш.
        self.cache_path = cache_path if cache_path is not None else DEFAULT_CACHE_PATH
        self._parser_version = _compute_parser_version()
        self._disabled = False
        try:
            self._init_db()
            self._check_parser_version()
        except sqlite3.Error as e:
            # Повреждённый файл кэша (например, после SIGKILL посреди записи —
            # это чистая опция производительности, кэш создаётся заново на каждый
            # файл в отдельном воркере, поэтому раньше необработанное исключение
            # здесь роняло КАЖДЫЙ файл в пуле, а не только эту одну попытку).
            # Пробуем пересоздать файл с нуля один раз; если и это не помогло
            # (гонка с другим воркером, делающим то же самое одновременно) —
            # просто отключаем кэш для этого экземпляра, пайплайн продолжает
            # работать без него (все методы ниже проверяют self._disabled).
            _log.info(f"[CACHE] Повреждена БД кэша метаданных ({e}) — пересоздаю")
            try:
                self._recreate_cache_file()
                self._init_db()
                self._check_parser_version()
            except sqlite3.Error as e2:
                _log.info(f"[CACHE] Не удалось восстановить кэш ({e2}) — кэш отключён для этого воркера")
                self._disabled = True

    def _recreate_cache_file(self) -> None:
        """Удалить файл кэша (и WAL/SHM/journal-спутники), чтобы начать с чистого листа."""
        for suffix in ('', '-wal', '-shm', '-journal'):
            p = Path(str(self.cache_path) + suffix)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _connect(self) -> sqlite3.Connection:
        """Открыть соединение с БД с таймаутом и WAL-режимом.

        WAL (Write-Ahead Logging) позволяет одновременные READ + один WRITE
        без блокировок. Timeout=30 — ждать освобождения блокировки вместо
        немедленной ошибки при конкуренции процессов ProcessPoolExecutor.
        """
        conn = sqlite3.connect(self.cache_path, timeout=30)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        return conn

    def _init_db(self):
        """Initialize the cache database."""
        with self._connect() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS file_metadata (
                    file_path TEXT PRIMARY KEY,
                    file_hash TEXT,
                    content_hash TEXT,
                    mtime REAL,
                    metadata TEXT,
                    cached_at REAL
                )
            ''')
            # Миграция: добавить content_hash и size, если их нет (старая БД)
            for column in ("content_hash TEXT", "size INTEGER"):
                try:
                    conn.execute(f"ALTER TABLE file_metadata ADD COLUMN {column}")
                    conn.commit()
                except sqlite3.OperationalError:
                    pass  # Колонка уже существует
            conn.execute('''
                CREATE TABLE IF NOT EXISTS cache_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            ''')
            conn.commit()

    def _check_parser_version(self):
        """Сбросить кэш если исходники парсера изменились."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM cache_meta WHERE key = 'parser_version'"
            ).fetchone()
            stored_version = row[0] if row else None

            if stored_version != self._parser_version:
                conn.execute("DELETE FROM file_metadata")
                conn.execute(
                    "INSERT OR REPLACE INTO cache_meta (key, value) VALUES ('parser_version', ?)",
                    (self._parser_version,)
                )
                conn.commit()
                if stored_version is not None:
                    # Не первый запуск — сообщаем о сбросе
                    _log.info("[CACHE] Парсер обновлён — кэш метаданных сброшен")

    def get_cached_metadata(self, file_path: Path) -> Tuple[Optional[Dict[str, Any]], str]:
        """Get cached metadata if file hasn't changed.

        Returns (metadata_dict, content_hash) or (None, '') on miss/error.
        content_hash — SHA-256 первых 256 КБ содержимого (для поиска дубликатов).

        Файл не изменился — тот же путь, время изменения и размер. Раньше
        сверялся ещё MD5 всего файла: попадание в кэш читало файл целиком
        (полный разбор Test2 — 42 ГБ чтения ради проверки кэша). Время
        изменения после записи в fb2parser нигде не восстанавливается.
        """
        if self._disabled:
            return None, ''
        try:
            stat = long_path(file_path).stat()

            with self._connect() as conn:
                row = conn.execute(
                    "SELECT metadata, content_hash FROM file_metadata "
                    "WHERE file_path = ? AND mtime = ? AND size = ?",
                    (str(file_path), stat.st_mtime, stat.st_size)
                ).fetchone()

                if row:
                    metadata_json, content_hash = row
                    return json.loads(metadata_json), (content_hash or '')
        except (OSError, json.JSONDecodeError, sqlite3.Error):
            pass
        return None, ''

    def _write(self, rows) -> None:
        with self._connect() as conn:
            conn.executemany(
                """INSERT OR REPLACE INTO file_metadata
                   (file_path, file_hash, content_hash, mtime, size, metadata, cached_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""", rows)
            conn.commit()

    @contextmanager
    def batch(self):
        """Записи cache_metadata внутри блока — одной транзакцией в конце:
        воркеры Pass 1 писали по транзакции на файл и ждали друг друга на
        блокировке записи SQLite (холодный разбор Test2 — десятки секунд)."""
        self._pending = []
        try:
            yield self
        finally:
            rows, self._pending = self._pending, None
            if rows and not self._disabled:
                try:
                    self._write(rows)
                except sqlite3.Error:
                    pass   # некритично: файлы перечитаются при следующем запуске

    def cache_metadata(self, file_path: Path, metadata: Dict[str, Any]) -> str:
        """Store metadata in cache.

        Returns content_hash (SHA-256 первых 256 КБ XML) для записи в BookRecord.
        Читается только начало файла; архив (PK) — распаковывается, как в
        read_fb2_bytes. MD5 всего файла больше не считается: попадание в кэш
        проверяется по времени изменения и размеру (get_cached_metadata).
        """
        content_hash = ''
        try:
            from .fb2_utils import read_fb2_bytes
            stat = long_path(file_path).stat()
            with open(long_path(file_path), 'rb') as f:
                head = f.read(_CONTENT_HASH_BYTES)
            if head[:2] == b'PK':
                head = read_fb2_bytes(file_path)[:_CONTENT_HASH_BYTES]
            file_hash = ''
            content_hash = hashlib.sha256(head).hexdigest()

            if not self._disabled:
                row = (str(file_path), file_hash, content_hash, stat.st_mtime, stat.st_size,
                       json.dumps(metadata), datetime.now().timestamp())
                pending = getattr(self, '_pending', None)
                if pending is not None:
                    pending.append(row)
                else:
                    self._write([row])
        except (OSError, sqlite3.Error):
            # Блокировка/повреждение БД при параллельной записи — некритично,
            # файл будет перечитан при следующем запуске. content_hash уже
            # посчитан к этому моменту (не зависит от кэша), так что вызывающий
            # код всё равно получает его для поиска дубликатов.
            pass
        return content_hash
