"""Память автосинхронизации: что библиотека уже знает о жанрах.

См. docs/watch-folder-autosync-design.md, раздел «Память».

Две таблицы SQLite:

- ``books`` — индекс библиотеки. Жанр/автор/серия берутся из пути
  ``Жанр/Автор/[…/]Серия/файл`` (так раскладывает синхронизация), плюс
  отпечаток текста и издательские серии из заголовка файла. Обновляется
  инкрементально по (размер, mtime).
- ``orig_codes`` — ИСХОДНЫЕ коды ``<genre>`` книги по отпечатку текста.
  Пишутся до того, как тег будет переписан именем жанра (ручное назначение
  жанра, автосинхронизация, разовая загрузка из исходников) — иначе после
  синхронизации в файле остаётся только имя жанра, и выучить «код → жанр»
  уже не из чего.

Отпечаток — SHA1 нормализованного фрагмента текста ``<body>``: синхронизация
переписывает только ``<description>`` и перемещает файл, тело книги не
меняется, поэтому исходник и книга в библиотеке получают один отпечаток.

Ещё две таблицы — отпечаток всего текста для поиска дублей по тексту
(``text_fingerprint``, docs/text-duplicates-design.md): ``prints`` (книга:
абзацев, размер выборки) и ``print_samples`` (хэш абзаца выборки → книга).
Синхронизация по ним находит, что входящая книга уже есть в библиотеке
под другим именем, автором, в другой папке или внутри сборника.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from . import text_fingerprint
from .fb2_utils import (
    MAX_FB2_UNCOMPRESSED_SIZE,
    TITLE_INFO_SCAN_LIMIT,
    read_fb2_bytes,
    read_fb2_head,
)

_log = logging.getLogger(__name__)

# Сколько байт заголовка файла читать: хватает на <description> и начало <body>.
HEAD_BYTES = 400_000
# Фрагмент текста <body> для отпечатка: пропускаем начало (там заголовок
# книги, который могли переписать) и берём следующие символы.
_FP_SKIP, _FP_LEN, _FP_MIN = 300, 4000, 500

# Папка жанра, в которую синхронизация кладёт книги без жанра — это не
# решение пользователя, в память не идёт.
NO_GENRE_FOLDER = "Без жанра"

_ENC_RE = re.compile(rb'encoding\s*=\s*["\']([A-Za-z0-9_\-]+)["\']')
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TITLE_INFO_RE = re.compile(r"<(?:[\w.-]+:)?title-info\b.*?</(?:[\w.-]+:)?title-info\s*>", re.S)
_PUBLISH_INFO_RE = re.compile(r"<(?:[\w.-]+:)?publish-info\b.*?</(?:[\w.-]+:)?publish-info\s*>", re.S)
_GENRE_RE = re.compile(r"<(?:[\w.-]+:)?genre\b[^>]*>(.*?)</(?:[\w.-]+:)?genre\s*>", re.S)
_SEQ_NAME_RE = re.compile(r'<(?:[\w.-]+:)?sequence\b[^>]*\bname\s*=\s*"([^"]+)"')
_BODY_RE = re.compile(r"<(?:[\w.-]+:)?body\b")


def norm_key(s: str) -> str:
    """Ключ сравнения имён: регистр, ё/е, порядок слов и пунктуация не важны."""
    s = (s or "").lower().replace("ё", "е")
    return " ".join(sorted(re.findall(r"\w+", s)))


def author_keys(author: str) -> List[str]:
    """Ключ всего авторского коллектива и (если соавторов несколько) каждого
    соавтора отдельно: серия «Винокуров Юрий, Сапфир Олег / Кодекс Охотника»
    из порции должна найтись в библиотеке под «Сапфир Олег»."""
    full = norm_key(author)
    if not full:
        return []
    parts = [norm_key(p) for p in re.split(r"\s*[,;]\s*", author)]
    return [full] + [p for p in dict.fromkeys(parts) if p and p != full]


@dataclass
class Evidence:
    """Что извлечено из текста одной книги."""
    fingerprint: Optional[str]
    codes: List[str] = field(default_factory=list)
    pubseq: List[str] = field(default_factory=list)


def extract_evidence(text: str) -> Evidence:
    """Отпечаток, коды жанров (из <title-info>) и издательские серии."""
    m = _BODY_RE.search(text)
    fp = None
    head = text[:m.start()] if m else text
    if m:
        body = _WS_RE.sub(" ", _TAG_RE.sub(" ", text[m.start():m.start() + 200_000])).strip()
        frag = body[_FP_SKIP:_FP_SKIP + _FP_LEN]
        if len(frag) >= _FP_MIN:
            fp = hashlib.sha1(frag.lower().encode("utf-8")).hexdigest()
    codes: List[str] = []
    ti = _TITLE_INFO_RE.search(head)
    if ti:
        for g in _GENRE_RE.findall(ti.group(0)):
            g = g.strip()
            if g and g not in codes:
                codes.append(g)
    pubseq: List[str] = []
    pi = _PUBLISH_INFO_RE.search(head)
    if pi:
        for name in _SEQ_NAME_RE.findall(pi.group(0)):
            name = name.strip()
            if name and name not in pubseq:
                pubseq.append(name)
    return Evidence(fp, codes, pubseq)


def _decode(data: bytes) -> str:
    m = _ENC_RE.search(data[:200])
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try:
        return data.decode(enc, "ignore")
    except LookupError:
        return data.decode("utf-8", "ignore")


def read_head_text(path: Path) -> Optional[str]:
    """Начало FB2 (или FB2 внутри zip) как текст; None — не читается."""
    try:
        if path.name.lower().endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                names = [n for n in z.namelist() if n.lower().endswith(".fb2")]
                if not names or z.getinfo(names[0]).file_size > MAX_FB2_UNCOMPRESSED_SIZE:
                    return None
                with z.open(names[0]) as f:
                    data = f.read(HEAD_BYTES)
        else:
            # не меньше, чем до конца <title-info> (баг №136)
            data = read_fb2_head(path, HEAD_BYTES)
    except (OSError, zipfile.BadZipFile, KeyError) as e:
        _log.warning("library_memory: не прочитан %s: %s", path, e)
        return None
    return _decode(data)


def read_evidence(path: Path) -> Evidence:
    text = read_head_text(path)
    return extract_evidence(text) if text is not None else Evidence(None)


_TITLE_INFO_END_RE = re.compile(rb"</(?:[\w.-]+:)?title-info\s*>")


def read_evidence_and_print(path: Path) -> Tuple[Evidence, Optional[text_fingerprint.TextPrint]]:
    """Отпечаток фрагмента, коды, издательские серии и отпечаток всего текста
    за одно чтение файла. Не читается — (Evidence(None), None)."""
    try:
        raw = read_fb2_bytes(path)
    except (OSError, ValueError) as e:
        _log.warning("library_memory: не прочитан %s: %s", path, e)
        return Evidence(None), None
    head = raw[:HEAD_BYTES]
    if not _TITLE_INFO_END_RE.search(head):            # как read_fb2_head (баг №136)
        head = raw[:TITLE_INFO_SCAN_LIMIT]
    return extract_evidence(_decode(head)), text_fingerprint.text_print(raw)


# Индекс пишется порциями: не больше стольких книг или секунд между записями.
# Прерванное построение (перезапуск служб, обновление, сбой) теряет только
# последнюю порцию и продолжается с того же места — todo считается по
# размеру, mtime и версии отпечатка (на основном сервере первое построение —
# часы: docs/text-duplicates-design.md).
INDEX_CHUNK_BOOKS = 500
INDEX_CHUNK_SECONDS = 60
# Прогресс refresh() — каждые столько книг или секунд.
PROGRESS_BOOKS = 200
PROGRESS_SECONDS = 5
# Столько книг перечитывать — это первое построение (или новая версия
# отпечатка): в прогрессе — предупреждение, что это надолго.
LONG_INDEX_BOOKS = 2000


INDEX_PROGRESS_PREFIX = "Индекс библиотеки"


def index_progress_text(done: int, total: int) -> str:
    """Строка прогресса индекса для статуса задачи и журнала."""
    text = f"{INDEX_PROGRESS_PREFIX}: {done:,} из {total:,}".replace(",", " ")
    if total >= LONG_INDEX_BOOKS and done < total:
        text += " — читается вся библиотека, первое построение может занять часы"
    return text


# Синхронизация дочитывает индекс сама, только если перечитать не больше
# стольких байт (обычно — книги, перенесённые с прошлого раза: минуты).
# Больше — первое построение или новая версия отпечатка: это часы, индекс
# строится в фоне (LibraryMemory.build_index, команда library_text_index), а
# синхронизация идёт без проверки по тексту (docs/text-duplicates-design.md).
SYNC_INDEX_LIMIT_BYTES = 512 * 2**20


# Меньше стольких файлов — читаем в своём процессе: запуск процессов дороже.
PARALLEL_MIN_FILES = 40


def _read_one(path: str) -> Tuple[Evidence, Optional[text_fingerprint.TextPrint]]:
    return read_evidence_and_print(Path(path))


def read_many(root: Path, rels: List[str]) -> Iterator[Tuple[Evidence, Optional[text_fingerprint.TextPrint]]]:
    """read_evidence_and_print для каждого файла, в порядке rels. Отпечаток —
    работа процессора (~0,1 с на книгу, чтение с диска — доли этого), поэтому
    при многих файлах — по процессу на ядро: первое построение индекса
    библиотеки (23 тыс. книг) так идёт в несколько раз быстрее.
    Процессы не запускаются — читаем по одному, как раньше."""
    workers = min(os.cpu_count() or 1, 8)
    pool = None
    if len(rels) >= PARALLEL_MIN_FILES and workers >= 2:
        try:
            from concurrent.futures import ProcessPoolExecutor
            pool = ProcessPoolExecutor(max_workers=workers)
        except (OSError, RuntimeError, ImportError, NotImplementedError) as e:
            _log.warning("library_memory: параллельное чтение недоступно (%s), читаю по одному", e)
    if pool is None:
        for rel in rels:
            yield read_evidence_and_print(root / rel)
        return
    with pool:
        yield from pool.map(_read_one, [str(root / rel) for rel in rels], chunksize=8)


@dataclass(frozen=True)
class TextMatch:
    """Книга библиотеки с общими абзацами выборки (LibraryMemory.text_matches)."""
    path: str          # относительно библиотеки, через «/»
    shared: int        # общих абзацев выборки
    sampled: int       # размер выборки книги библиотеки
    paras: int


def is_book_file(name: str) -> bool:
    n = name.lower()
    return n.endswith(".fb2") or n.endswith(".fb2.zip")


def parse_library_path(rel: str) -> Tuple[str, str, List[str]]:
    """``Жанр/Автор/[…/]Серия/файл`` → (жанр, автор, [компоненты серии])."""
    parts = Path(rel).parts
    genre = parts[0] if len(parts) > 1 else ""
    author = parts[1] if len(parts) > 2 else ""
    series = list(parts[2:-1]) if len(parts) > 3 else []
    return genre, author, series


@dataclass
class GenreMemory:
    """Словари голосования, собранные из библиотеки (см. genre_voting)."""
    # (автор, компонент серии) -> жанр -> книг
    series: Dict[Tuple[str, str], Counter] = field(default_factory=lambda: defaultdict(Counter))
    # автор -> жанр -> книг
    author: Dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    # издательская серия -> жанр -> книг
    pub: Dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    # исходный код -> жанр -> книг
    code: Dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    # исходный код -> жанр -> число разных порций, где код встретился в этом жанре
    code_batches: Dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))

    def add_book(self, genre: str, author: str, series: Iterable[str], pubseq: Iterable[str],
                 codes: Iterable[str] = ()) -> None:
        for a in author_keys(author):
            self.author[a][genre] += 1
            for part in series:
                if norm_key(part):
                    self.series[(a, norm_key(part))][genre] += 1
        for p in {norm_key(p) for p in pubseq} - {""}:
            self.pub[p][genre] += 1
        for c in {c.lower() for c in codes}:
            self.code[c][genre] += 1


_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    path TEXT PRIMARY KEY,
    size INTEGER, mtime REAL,
    fingerprint TEXT,
    genre TEXT, author TEXT, series TEXT,
    pubseq TEXT
);
CREATE INDEX IF NOT EXISTS books_fp ON books(fingerprint);
CREATE TABLE IF NOT EXISTS prints (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    size INTEGER, mtime REAL, ver INTEGER,
    paras INTEGER, sampled INTEGER
);
CREATE TABLE IF NOT EXISTS print_samples (hash INTEGER NOT NULL, book INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS print_samples_hash ON print_samples(hash);
CREATE INDEX IF NOT EXISTS print_samples_book ON print_samples(book);
CREATE TABLE IF NOT EXISTS orig_codes (
    fingerprint TEXT PRIMARY KEY,
    codes TEXT,
    batch TEXT,
    decided_by TEXT,
    recorded_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Книги, перенесённые в библиотеку без проверки по тексту (индекс строился):
-- проверяются, когда построение закончится (LibraryMemory.build_index).
CREATE TABLE IF NOT EXISTS unchecked (path TEXT PRIMARY KEY, added REAL);
"""

_SEP = "\x1f"  # разделитель списков в TEXT-колонках


class LibraryMemory:
    """Хранилище памяти (SQLite) — потокобезопасная запись исходных кодов."""

    _write_lock = threading.Lock()

    def __init__(self, db_path, start_build: Optional[Callable[[], None]] = None):
        self.db_path = str(db_path)
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
        # Запуск фонового построения индекса (fb2parser_bridge: отдельный
        # процесс library_text_index); None — не запускать (тесты, команды).
        self.start_build = start_build
        self.build_lock_path = self.db_path + ".build.lock"
        self.build_status_path = self.db_path + ".build.json"

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=30)

    # ---------- исходные коды ----------
    def record_orig_codes(self, fingerprint: Optional[str], codes: Iterable[str], batch: str,
                          decided_by: str) -> bool:
        """Запомнить исходные коды книги. Уже записанные НЕ перезаписываются:
        повторная запись после переписывания тега принесла бы имя жанра
        вместо кодов. Возвращает True, если запись добавлена."""
        codes = [c for c in codes if c]
        if not fingerprint or not codes:
            return False
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO orig_codes(fingerprint, codes, batch, decided_by) VALUES (?, ?, ?, ?)",
                (fingerprint, _SEP.join(codes), batch, decided_by),
            )
            return cur.rowcount > 0

    def record_from_text(self, text: str, batch: str, decided_by: str) -> bool:
        ev = extract_evidence(text)
        return self.record_orig_codes(ev.fingerprint, ev.codes, batch, decided_by)

    # ---------- индекс библиотеки ----------
    def refresh(self, library_root, progress: Optional[Callable[[int, int], None]] = None,
                limit_bytes: Optional[int] = None) -> Dict[str, int]:
        """Синхронизировать таблицы books и prints с файлами библиотеки.

        Читаются только новые и изменившиеся (размер, mtime) файлы — и все,
        чей отпечаток текста посчитан старым способом (text_fingerprint.VERSION):
        первый запуск после появления отпечатков читает всю библиотеку.
        limit_bytes: прочитать нужно больше — ничего не читается, в ответе
        pending — сколько книг ждут чтения."""
        root = Path(library_root)
        files: Dict[str, Tuple[int, float]] = {}
        for dirpath, _dirs, names in os.walk(root):
            for name in names:
                if is_book_file(name):
                    full = os.path.join(dirpath, name)
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    files[os.path.relpath(full, root).replace(os.sep, "/")] = (st.st_size, st.st_mtime)
        with self._connect() as conn:
            known = {p: (s, m) for p, s, m in conn.execute("SELECT path, size, mtime FROM books")}
            printed = {p: (s, m, v) for p, s, m, v in conn.execute("SELECT path, size, mtime, ver FROM prints")}
        version = text_fingerprint.VERSION
        gone = [p for p in known if p not in files]
        gone_prints = [p for p in printed if p not in files]
        todo = [p for p, sm in files.items()
                if known.get(p) != sm or printed.get(p) != (*sm, version)]
        if gone or gone_prints:
            with self._write_lock, self._connect() as conn:
                conn.executemany("DELETE FROM books WHERE path = ?", [(p,) for p in gone])
                for rel in gone_prints:
                    self._drop_print(conn, rel)
        total = len(todo)
        if limit_bytes is not None and sum(files[p][0] for p in todo) > limit_bytes:
            return {"total": len(files), "updated": 0, "removed": len(set(gone) | set(gone_prints)),
                    "pending": total}
        if progress and total:
            progress(0, total)
        rows: list = []
        prints: list = []
        written = 0
        last_write = last_progress = time.monotonic()
        try:
            for done, (rel, (ev, tp)) in enumerate(zip(todo, read_many(root, todo)), 1):
                genre, author, series = parse_library_path(rel)
                size, mtime = files[rel]
                rows.append((rel, size, mtime, ev.fingerprint, genre, author, _SEP.join(series), _SEP.join(ev.pubseq)))
                prints.append((rel, size, mtime, tp))
                now = time.monotonic()
                if len(rows) >= INDEX_CHUNK_BOOKS or now - last_write >= INDEX_CHUNK_SECONDS:
                    self._write_index(rows, prints, version)
                    written += len(rows)
                    rows, prints, last_write = [], [], now
                if progress and done < total and (done % PROGRESS_BOOKS == 0 or now - last_progress >= PROGRESS_SECONDS):
                    progress(done, total)
                    last_progress = now
        finally:
            # Прочитанное до сбоя — тоже в индекс: следующий запуск его не перечитает.
            if rows:
                self._write_index(rows, prints, version)
                written += len(rows)
        if progress and total:
            progress(total, total)
        return {"total": len(files), "updated": written, "removed": len(set(gone) | set(gone_prints)),
                "pending": 0}

    # ---------- фоновое построение ----------
    def build_state(self) -> Optional[Dict[str, Any]]:
        """Индекс сейчас строится (library_text_index держит замок):
        {done, total, since} или None."""
        from .sync_lock import lock_holder
        holder = lock_holder(self.build_lock_path)
        if holder is None:
            return None
        status = self.build_status()
        return {"done": status.get("done", 0), "total": status.get("total", 0), "since": holder.get("since")}

    def build_status(self) -> Dict[str, Any]:
        """Файл состояния построения: ход (done, total) и итог последнего
        (finished, stats, found — дубли среди книг, перенесённых без проверки)."""
        try:
            with open(self.build_status_path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_build_status(self, data: Dict[str, Any]) -> None:
        tmp = f"{self.build_status_path}.{os.getpid()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.build_status_path)
        except OSError as e:
            _log.warning("library_memory: не записано состояние построения: %s", e)

    def refresh_for_sync(self, library_root, progress: Optional[Callable[[int, int], None]] = None
                         ) -> Tuple[Optional[Dict[str, int]], Optional[Dict[str, Any]]]:
        """Индекс для проверки по тексту при синхронизации.

        (статистика refresh, None) — индекс готов (дочитано немного, см.
        SYNC_INDEX_LIMIT_BYTES); (None, состояние) — индекс строится в фоне
        или читать слишком много (тогда построение запускается): проверку по
        тексту пропустить, синхронизацию не задерживать. Состояние — done,
        total, since."""
        state = self.build_state()
        if state is None:
            stats = self.refresh(library_root, progress, limit_bytes=SYNC_INDEX_LIMIT_BYTES)
            if not stats["pending"]:
                return stats, None
            state = {"done": 0, "total": stats["pending"], "since": None}
            if self.start_build is not None:
                try:
                    self.start_build()
                except Exception:          # не запустилось — построит следующий вызов или команда
                    _log.exception("library_memory: не запущено построение индекса")
        return None, state

    def build_index(self, library_root, progress: Optional[Callable[[int, int], None]] = None,
              owner: str = "library_text_index") -> Dict[str, Any]:
        """Построить (дочитать) индекс целиком — фоновая команда
        library_text_index. Под замком: второй построитель получает SyncBusy.
        Ход — в файл состояния (его показывают «Входящие» и настройки), в
        конце — проверка книг, перенесённых без проверки по тексту."""
        from .sync_lock import sync_lock
        with sync_lock(self.build_lock_path, owner):
            started = time.time()

            def _progress(done, total):
                self._write_build_status({"done": done, "total": total, "started": started})
                if progress:
                    progress(done, total)

            self._write_build_status({"done": 0, "total": 0, "started": started})
            stats = self.refresh(library_root, _progress)
            found = self.check_unchecked()
            self._write_build_status({"started": started, "finished": time.time(), "stats": stats,
                                      "found": found})
        stats["found"] = found
        return stats

    # ---------- книги, перенесённые без проверки по тексту ----------
    def add_unchecked(self, paths: Iterable[str]) -> None:
        rows = [(p, time.time()) for p in paths if p]
        if rows:
            with self._write_lock, self._connect() as conn:
                conn.executemany("INSERT OR IGNORE INTO unchecked(path, added) VALUES (?, ?)", rows)

    def unchecked_count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM unchecked").fetchone()[0]

    def check_unchecked(self) -> List[Dict[str, Any]]:
        """Книги, перенесённые без проверки по тексту, — против полного индекса:
        [{path, kind, other, share}] — path: книга, текст которой (share %)
        внутри other («тот же текст» / «входит в»). Ничего не удаляет: решение
        за человеком (library_text_duplicates). Список проверенных очищается."""
        with self._connect() as conn:
            rows = conn.execute("SELECT u.path, p.id FROM unchecked u LEFT JOIN prints p ON p.path = u.path"
                                ).fetchall()
            samples = {pid: [h for (h,) in conn.execute("SELECT hash FROM print_samples WHERE book = ?", (pid,))]
                       for _path, pid in rows if pid is not None}
        found: List[Dict[str, Any]] = []
        seen: set = set()
        for path, pid in rows:
            sample = samples.get(pid) or []
            if not sample:
                continue                      # книги уже нет или текст слишком короткий
            for m in self.text_matches(sample):
                if m.path == path:
                    continue
                kind = text_fingerprint.classify(m.shared, len(sample), m.sampled)
                if not kind:
                    continue
                if kind[1] >= text_fingerprint.INSIDE:        # перенесённая — внутри книги библиотеки
                    entry = (path, kind[0], m.path, kind[1])
                elif kind[2] >= text_fingerprint.INSIDE:      # книга библиотеки — внутри перенесённой
                    entry = (m.path, text_fingerprint.KIND_INSIDE, path, kind[2])
                else:
                    continue
                pair = frozenset((entry[0], entry[2]))
                if pair in seen:
                    continue
                seen.add(pair)
                found.append({"path": entry[0], "kind": entry[1], "other": entry[2],
                              "share": round(entry[3] * 100)})
        with self._write_lock, self._connect() as conn:
            conn.executemany("DELETE FROM unchecked WHERE path = ?", [(p,) for p, _pid in rows])
        return found

    def _write_index(self, rows: list, prints: list, version: int) -> None:
        """Порция индекса — одной транзакцией: строки books и отпечатки."""
        with self._write_lock, self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO books(path, size, mtime, fingerprint, genre, author, series, pubseq) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
            for rel, size, mtime, tp in prints:
                self._drop_print(conn, rel)
                cur = conn.execute(
                    "INSERT INTO prints(path, size, mtime, ver, paras, sampled) VALUES (?, ?, ?, ?, ?, ?)",
                    (rel, size, mtime, version, tp.paras if tp else 0, len(tp.sample) if tp else 0))
                if tp and tp.comparable:
                    conn.executemany("INSERT INTO print_samples(hash, book) VALUES (?, ?)",
                                     [(h, cur.lastrowid) for h in tp.sample])

    @staticmethod
    def _drop_print(conn: sqlite3.Connection, rel: str) -> None:
        row = conn.execute("SELECT id FROM prints WHERE path = ?", (rel,)).fetchone()
        if row:
            conn.execute("DELETE FROM print_samples WHERE book = ?", row)
            conn.execute("DELETE FROM prints WHERE id = ?", row)

    def text_pairs(self) -> List[Tuple[str, str, int, int, int, int, int]]:
        """Все пары книг библиотеки с общими абзацами выборки (как text_matches,
        но книга с книгой): (путь a, путь b, общих, выборка a, выборка b,
        абзацев a, абзацев b). Для чистки уже лежащих дублей."""
        with self._connect() as conn:
            rows = conn.execute(
                "WITH common AS (SELECT hash FROM print_samples GROUP BY hash HAVING COUNT(*) BETWEEN 2 AND ?) "
                "SELECT a.book, b.book, COUNT(*) FROM print_samples a "
                "JOIN print_samples b ON a.hash = b.hash AND a.book < b.book "
                "WHERE a.hash IN (SELECT hash FROM common) "
                "GROUP BY a.book, b.book HAVING COUNT(*) >= ?",
                (text_fingerprint.MAX_SHARED - 1, text_fingerprint.MIN_SHARED)).fetchall()
            books = {i: (p, s or 0, n or 0) for i, p, s, n in conn.execute("SELECT id, path, sampled, paras FROM prints")}
        return [(books[a][0], books[b][0], n, books[a][1], books[b][1], books[a][2], books[b][2])
                for a, b, n in rows if a in books and b in books]

    def author_book_counts(self) -> Counter:
        """Сколько книг в папке каждого автора (по всем жанрам)."""
        with self._connect() as conn:
            return Counter(a for (a,) in conn.execute("SELECT author FROM books") if a)

    def text_matches(self, sample: Iterable[int]) -> List[TextMatch]:
        """Книги библиотеки (по последнему refresh), у которых с выборкой
        `sample` не меньше MIN_SHARED общих абзацев. Абзацы, которые есть у
        MAX_SHARED книг и больше (реклама раздачи, типовые предисловия), не
        считаются."""
        hashes = list(sample)
        books_of: Dict[int, Set[int]] = defaultdict(set)
        with self._connect() as conn:
            for i in range(0, len(hashes), 500):
                chunk = hashes[i:i + 500]
                for h, book in conn.execute(
                        f"SELECT hash, book FROM print_samples WHERE hash IN ({','.join('?' * len(chunk))})", chunk):
                    books_of[h].add(book)
            counts: Counter = Counter()
            for books in books_of.values():
                if len(books) < text_fingerprint.MAX_SHARED:
                    counts.update(books)
            ids = [b for b, n in counts.items() if n >= text_fingerprint.MIN_SHARED]
            found = []
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                found += conn.execute(
                    f"SELECT id, path, sampled, paras FROM prints WHERE id IN ({','.join('?' * len(chunk))})",
                    chunk).fetchall()
        return [TextMatch(path, counts[book], sampled or 0, paras or 0) for book, path, sampled, paras in found]

    def known_series_and_authors(self) -> Tuple[Set[Tuple[str, str]], Set[str]]:
        """Что уже есть в библиотеке (по последнему refresh): пары (автор,
        серия — компоненты через _SEP) и авторы — для итогов автосинхронизации
        («дополнили серии» / «новые серии» / «новые авторы»)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT author, series FROM books").fetchall()
        return {(a or "", s or "") for a, s in rows if s}, {a for a, _s in rows if a}

    def library_fingerprints(self) -> Set[str]:
        with self._connect() as conn:
            return {fp for (fp,) in conn.execute("SELECT fingerprint FROM books WHERE fingerprint IS NOT NULL")}

    def build(self) -> GenreMemory:
        """Собрать словари голосования из индекса и исходных кодов."""
        mem = GenreMemory()
        code_batch_pairs: Dict[str, Set[Tuple[str, str]]] = defaultdict(set)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT b.genre, b.author, b.series, b.pubseq, o.codes, o.batch "
                "FROM books b LEFT JOIN orig_codes o ON o.fingerprint = b.fingerprint"
            ).fetchall()
        for genre, author, series, pubseq, codes, batch in rows:
            if not genre or genre == NO_GENRE_FOLDER:
                continue
            code_list = [c for c in (codes or "").split(_SEP) if c]
            mem.add_book(genre, author or "", [s for s in (series or "").split(_SEP) if s],
                         [p for p in (pubseq or "").split(_SEP) if p], code_list)
            for c in code_list:
                code_batch_pairs[c.lower()].add((genre, batch or ""))
        for c, pairs in code_batch_pairs.items():
            for genre, _batch in pairs:
                mem.code_batches[c][genre] += 1
        return mem
