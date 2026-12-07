"""Автосинхронизация папки наблюдения — см. docs/watch-folder-autosync-design.md.

- `preview` — отчёт «что бы я сделал», без побочных эффектов: найти порции,
  отложить ещё качающиеся, прогнать regen, проголосовать по жанру.
- `run` — то же по режиму из настроек: `dry_run` только пишет журнал,
  `auto` переписывает <genre> уверенных книг и синхронизирует их обычной
  синхронизацией (с автокомпиляцией); спорные книги остаются в папке
  наблюдения. Всё — под общей с ручной синхронизацией блокировкой.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .genre_voting import BookEvidence, GenreVoter, UnitDecision
from .library_memory import (
    _SEP,
    LibraryMemory,
    index_progress_text,
    is_book_file,
    parse_library_path,
    read_evidence,
)
from .pending_compile import PendingCompile
from .settings_manager import SettingsManager
from .sync_lock import SyncBusy, sync_lock

_log = logging.getLogger(__name__)

MODE_OFF, MODE_DRY_RUN, MODE_AUTO = "off", "dry_run", "auto"
MODE_MANUAL = "manual"  # решения человека во «Входящих» (в журнале)

# Итог запуска
RUN_OFF = "off"
RUN_BUSY = "busy"      # идёт ручная синхронизация — ждём следующего запуска
RUN_DONE = "done"
RUN_ERROR = "error"

# Судьба книги в журнале
OUTCOME_MOVED = "moved"            # уехала в библиотеку
OUTCOME_WOULD_MOVE = "would_move"  # пробный режим: уехала бы
OUTCOME_PENDING = "pending"        # жанр не решён — ждёт человека
OUTCOME_KEPT = "kept"              # жанр решён, но синхронизация оставила на месте (сверка автора, конфликт жанра серии, ошибка)
OUTCOME_REMOVED = "removed"        # синхронизация удалила как дубликат

KEEP_RUNS = 50

# Недокачанные файлы торрент-клиентов и браузеров.
PARTIAL_SUFFIXES = (".part", ".partial", ".!qb", ".!ut", ".crdownload", ".download", ".tmp")

STATUS_READY = "ready"
STATUS_DOWNLOADING = "downloading"
STATUS_EMPTY = "empty"
STATUS_LOOSE = "loose"  # файлы прямо в корне папки наблюдения
STATUS_NO_RECORDS = "no_records"  # regen не вернул по порции ни одной книги


@dataclass
class BatchReport:
    name: str
    path: str
    status: str
    books: int = 0
    decisions: List[UnitDecision] = field(default_factory=list)
    codes: Dict[str, List[str]] = field(default_factory=dict)   # файл → коды жанров из книги

    @property
    def auto_books(self) -> int:
        return sum(len(d.files) for d in self.decisions if d.auto)

    @property
    def pending_books(self) -> int:
        return sum(len(d.files) for d in self.decisions if not d.auto)


@dataclass
class RunResult:
    mode: str
    status: str
    run_id: Optional[int] = None
    reports: List[BatchReport] = field(default_factory=list)
    moved: List[Dict[str, Any]] = field(default_factory=list)
    pending: int = 0
    kept: int = 0
    removed: int = 0
    would_move: int = 0  # пробный режим: столько уехало бы
    error: str = ""
    # заметки синхронизации, требующие человека (сверка автора, конфликт жанра серии)
    notes: Dict[str, list] = field(default_factory=dict)
    # итоги для страницы «Входящие»: серии дополнены/новые, новые авторы,
    # замены, дубли, автокомпиляция (run_details)
    details: Dict[str, Any] = field(default_factory=dict)


_JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS autosync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started TEXT, finished TEXT, mode TEXT, status TEXT, summary TEXT
);
CREATE TABLE IF NOT EXISTS autosync_books (
    run_id INTEGER, batch TEXT, source TEXT, library_path TEXT,
    author TEXT, series TEXT, title TEXT, genre TEXT,
    outcome TEXT, blocker TEXT, share REAL, signals TEXT
);
CREATE INDEX IF NOT EXISTS autosync_books_run ON autosync_books(run_id);
CREATE TABLE IF NOT EXISTS autosync_state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS autosync_tg_actions (
    key TEXT PRIMARY KEY, batch TEXT, genre TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


class AutosyncJournal:
    """Журнал запусков (в файле памяти): что решено, что куда уехало, что ждёт."""

    def __init__(self, db_path):
        self.db_path = str(db_path)
        with self._connect() as conn:
            conn.executescript(_JOURNAL_SCHEMA)
            try:  # журналы этапа 2 — без отметки «объявлено в канале»
                conn.execute("ALTER TABLE autosync_runs ADD COLUMN announced INTEGER DEFAULT 0")
            except sqlite3.OperationalError:
                pass
            try:  # коды жанров книги — для «Входящих» без чтения файлов (2026-12-04)
                conn.execute("ALTER TABLE autosync_books ADD COLUMN codes TEXT")
            except sqlite3.OperationalError:
                pass

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=30)

    def start_run(self, mode: str) -> int:
        with self._connect() as conn:
            cur = conn.execute("INSERT INTO autosync_runs(started, mode, status) VALUES (?, ?, 'running')",
                               (datetime.now().isoformat(timespec="seconds"), mode))
            return int(cur.lastrowid or 0)

    def add_books(self, run_id: int, rows: List[Dict[str, Any]]) -> None:
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO autosync_books(run_id, batch, source, library_path, author, series, title, genre, "
                "outcome, blocker, share, signals, codes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(run_id, r.get("batch", ""), r.get("source", ""), r.get("library_path", ""), r.get("author", ""),
                  r.get("series", ""), r.get("title", ""), r.get("genre") or "", r["outcome"],
                  r.get("blocker", ""), r.get("share", 0.0), json.dumps(r.get("signals", {}), ensure_ascii=False),
                  json.dumps(r.get("codes") or [], ensure_ascii=False))
                 for r in rows])

    def finish_run(self, run_id: int, status: str, summary: Dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE autosync_runs SET finished = ?, status = ?, summary = ? WHERE id = ?",
                         (datetime.now().isoformat(timespec="seconds"), status,
                          json.dumps(summary, ensure_ascii=False, default=str), run_id))
            conn.execute("DELETE FROM autosync_books WHERE run_id NOT IN "
                         "(SELECT id FROM autosync_runs ORDER BY id DESC LIMIT ?)", (KEEP_RUNS,))
            conn.execute("DELETE FROM autosync_runs WHERE id NOT IN "
                         "(SELECT id FROM autosync_runs ORDER BY id DESC LIMIT ?)", (KEEP_RUNS,))

    def books(self, run_id: int, outcome: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM autosync_books WHERE run_id = ?" + (" AND outcome = ?" if outcome else "")
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, (run_id, outcome) if outcome else (run_id,))]

    def unannounced(self) -> tuple:
        """Перемещённые книги завершённых запусков, ещё не объявленные в
        канале, и id этих запусков (включая запуски без перемещений)."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            run_ids = [r["id"] for r in conn.execute(
                "SELECT id FROM autosync_runs WHERE finished IS NOT NULL AND COALESCE(announced, 0) = 0")]
            if not run_ids:
                return [], []
            marks = ", ".join("?" * len(run_ids))
            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM autosync_books WHERE outcome = ? AND run_id IN ({marks})",
                (OUTCOME_MOVED, *run_ids))]
        return rows, run_ids

    def mark_announced(self, run_ids: List[int]) -> None:
        with self._connect() as conn:
            conn.executemany("UPDATE autosync_runs SET announced = 1 WHERE id = ?", [(i,) for i in run_ids])

    def get_state(self, key: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM autosync_state WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO autosync_state(key, value) VALUES (?, ?)", (key, value))

    def add_action(self, batch: str, genre: str) -> str:
        """Действие кнопки Telegram (callback_data — до 64 байт, поэтому в
        кнопке только короткий ключ)."""
        key = hashlib.sha1(f"{batch}\x1f{genre}\x1f{time.time()}".encode("utf-8")).hexdigest()[:10]
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO autosync_tg_actions(key, batch, genre) VALUES (?, ?, ?)",
                         (key, batch, genre))
            conn.execute("DELETE FROM autosync_tg_actions WHERE created < datetime('now', '-60 days')")
        return key

    def get_action(self, key: str) -> Optional[Dict[str, str]]:
        with self._connect() as conn:
            row = conn.execute("SELECT batch, genre FROM autosync_tg_actions WHERE key = ?", (key,)).fetchone()
        return {"batch": row[0], "genre": row[1]} if row else None

    def recent_runs(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Последние запуски, которые что-то сделали (перенесли, удалили,
        оставили, сломались) или были решениями во «Входящих», — для итогов на
        странице «Входящие»; summary — разобранный JSON."""
        out: List[Dict[str, Any]] = []
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute("SELECT * FROM autosync_runs WHERE mode IN (?, ?) ORDER BY id DESC LIMIT 500",
                                    (MODE_AUTO, MODE_MANUAL)):
                run = dict(row)
                try:
                    run["summary"] = json.loads(run.get("summary") or "{}")
                except ValueError:
                    run["summary"] = {}
                s = run["summary"]
                if run["mode"] == MODE_MANUAL or s.get("moved") or s.get("removed") or s.get("kept")                         or run["status"] == RUN_ERROR:
                    out.append(run)
                    if len(out) >= limit:
                        break
        return out

    def reconciliation_notes(self) -> Dict[str, Dict[str, Any]]:
        """Заметки «сверка автора» (reconciliation_notes синхронизации) из
        хранимых запусков: путь входящей (через «/») → заметка, у одной книги —
        из самого свежего запуска."""
        out: Dict[str, Dict[str, Any]] = {}
        with self._connect() as conn:
            for (summary,) in conn.execute("SELECT summary FROM autosync_runs WHERE summary IS NOT NULL "
                                           "ORDER BY id DESC"):
                try:
                    notes = (json.loads(summary).get("notes") or {}).get("reconciliation_notes") or []
                except (ValueError, AttributeError):
                    continue
                for n in notes:
                    if n.get("incoming_file_path"):
                        out.setdefault(_slash(n["incoming_file_path"]), n)
        return out

    def decisions_after(self, run_id: int) -> Dict[str, Dict[str, Any]]:
        """Книги решений во «Входящих» (ручных запусков) после запуска run_id:
        путь в папке наблюдения → строка самого позднего решения."""
        out: Dict[str, Dict[str, Any]] = {}
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            for r in conn.execute("SELECT b.* FROM autosync_books b JOIN autosync_runs r ON r.id = b.run_id "
                                  "WHERE r.id > ? AND r.mode = ? ORDER BY r.id", (run_id, MODE_MANUAL)):
                out[r["source"]] = dict(r)
        return out

    def last_run(self, modes: Optional[tuple] = None) -> Optional[Dict[str, Any]]:
        sql, args = "SELECT * FROM autosync_runs", ()
        if modes:
            sql += f" WHERE mode IN ({', '.join('?' * len(modes))})"
            args = tuple(modes)
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
            return dict(row) if row else None


@dataclass
class InboxUnit:
    """Единица во «Входящих»: книги одной серии (или одна книга) порции."""
    batch: str
    author: str
    series: str
    genre: Optional[str]   # подсказка
    share: float
    blocker: str
    signals: Dict[str, float]
    files: List[str] = field(default_factory=list)
    # коды <genre> из файлов единицы (чаще встречающиеся — первыми): видно, что
    # сказала сама книга, прежде чем решала память библиотеки
    codes: List[str] = field(default_factory=list)
    # «сверка автора»: заметки синхронизации по файлам единицы (с какой книгой
    # библиотеки конфликт) — во «Входящих» по ним кнопки решения
    reconcile: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def uid(self) -> str:
        """Устойчивый id для формы: те же книги — тот же id между показом и отправкой."""
        key = "\x1f".join([self.batch, self.author, self.series, *sorted(self.files)])
        return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


@dataclass
class InboxBatch:
    name: str
    units: List[InboxUnit] = field(default_factory=list)

    @property
    def books(self) -> int:
        return sum(len(u.files) for u in self.units)


def _signals_json(d: UnitDecision) -> Dict[str, float]:
    return {f"{k}:{g}": round(w, 2) for (k, g), w in d.signals.items()}


def _index_progress(progress: Optional[Callable[[str], None]]):
    """Прогресс индекса библиотеки (refresh) — строкой в статус задачи:
    первое построение идёт часами, и порция не должна молча «синхронизироваться»."""
    if progress is None:
        return None
    return lambda done, total: progress(index_progress_text(done, total))


class AutosyncService:
    def __init__(self, config_path: str, memory: LibraryMemory, genres_manager,
                 now: Callable[[], float] = time.time,
                 lock_path: Optional[str] = None,
                 sync_factory: Optional[Callable[[], Any]] = None,
                 compile_fn: Optional[Callable[..., dict]] = None):
        self.config_path = config_path
        self.settings = SettingsManager(config_path)
        self.cfg = self.settings.get_autosync_settings()
        self.memory = memory
        self.gm = genres_manager
        self.now = now
        self.lock_path = lock_path or os.path.join(os.path.dirname(os.path.abspath(memory.db_path)), "sync.lock")
        self.journal = AutosyncJournal(memory.db_path)
        self._sync_factory = sync_factory
        self._compile_fn = compile_fn

    # ---------- порции ----------
    def _is_quiet(self, path: Path) -> bool:
        """Порция готова: нет недокачанных файлов и ничего не менялось
        последние quiet_minutes."""
        limit = self.now() - float(self.cfg["quiet_minutes"]) * 60
        for dirpath, _dirs, names in os.walk(path):
            for name in names:
                if name.lower().endswith(PARTIAL_SUFFIXES):
                    return False
                try:
                    if os.stat(os.path.join(dirpath, name)).st_mtime > limit:
                        return False
                except OSError as e:  # напр. путь длиннее MAX_PATH на Windows
                    _log.warning("autosync: нет доступа к %s: %s", name, e)
        return True

    @staticmethod
    def _count_books(path: Path) -> int:
        return sum(1 for _d, _s, names in os.walk(path) for n in names if is_book_file(n))

    def discover_batches(self, watch_folder: str) -> List[BatchReport]:
        root = Path(watch_folder)
        reports: List[BatchReport] = []
        loose = 0
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file():
                loose += is_book_file(entry.name)
                continue
            n = self._count_books(entry)
            if not n:
                status = STATUS_EMPTY
            elif not self._is_quiet(entry):
                status = STATUS_DOWNLOADING
            else:
                status = STATUS_READY
            reports.append(BatchReport(entry.name, str(entry), status, n))
        if loose:
            reports.append(BatchReport("", str(root), STATUS_LOOSE, loose))
        return reports

    # ---------- голосование ----------
    def build_voter(self, progress: Optional[Callable[[str], None]] = None) -> GenreVoter:
        library = self.settings.get_library_path()
        if library and os.path.isdir(library):
            # Индекс строится в фоне (первое построение — часы) — голосуем по
            # тому, что в памяти уже есть, не дожидаясь.
            stats, building = self.memory.refresh_for_sync(library, progress=_index_progress(progress))
            if progress and stats:
                progress(f"Память библиотеки: {stats['total']} книг, обновлено {stats['updated']}, "
                         f"удалено {stats['removed']}")
            elif progress:
                progress(f"{index_progress_text(building['done'], building['total'])} — строится в фоне")
        priority = self.settings.get_genre_priority_order()
        return GenreVoter(
            self.memory.build(),
            resolve_code=lambda c: self.gm.resolve_code(c, priority)[0],
            genre_names=self.gm.all_genre_names(),
            excluded_codes=self.gm.excluded_codes,
            confidence=float(self.cfg["confidence"]),
        )

    def preview(self, watch_folder: Optional[str] = None,
                progress: Optional[Callable[[str], None]] = None) -> List[BatchReport]:
        """Отчёт по порциям папки наблюдения; файлы не трогаются."""
        from .regen_csv import RegenCSVService

        folder = watch_folder or self.cfg["watch_folder"]
        if not folder or not os.path.isdir(folder):
            raise FileNotFoundError(f"Папка наблюдения не найдена: {folder!r}")
        # Полный путь: regen сравнивает файлы с filter_paths после resolve(),
        # а короткая форма Windows (DMITRI~1) с полной не совпадает.
        folder = str(Path(folder).resolve())
        reports = self.discover_batches(folder)
        ready = [r for r in reports if r.status == STATUS_READY]
        if not ready:
            return reports
        voter = self.build_voter(progress)
        if progress:
            progress(f"Разбор {len(ready)} порций (regen)…")
        records = RegenCSVService(self.config_path).generate_csv(
            folder, output_csv_path=None,
            filter_paths={Path(r.path).resolve() for r in ready},
        ) or []
        by_batch: Dict[str, List[BookEvidence]] = defaultdict(list)
        root = Path(folder)
        for rec in records:
            if getattr(rec, "delete_flag", False):
                continue
            parts = Path(rec.file_path).parts
            if len(parts) < 2:
                continue
            ev = read_evidence(root / rec.file_path)
            by_batch[parts[0]].append(BookEvidence(
                file_path=rec.file_path,
                author=rec.proposed_author or "",
                series=rec.proposed_series or "",
                codes=[c.strip() for c in (rec.metadata_genre or "").split(",") if c.strip()],
                pubseq=ev.pubseq,
            ))
        for r in ready:
            books = by_batch.get(r.name, [])
            if not books:
                r.status = STATUS_NO_RECORDS
                continue
            r.decisions = voter.decide_batch(books)
            r.codes = {b.file_path: b.codes for b in books}
        return reports

    # ---------- запуск ----------
    def run(self, progress: Optional[Callable[[str], None]] = None) -> RunResult:
        """Обработать папку наблюдения согласно режиму из настроек."""
        mode = self.cfg["mode"]
        if mode not in (MODE_DRY_RUN, MODE_AUTO):
            return RunResult(mode, RUN_OFF)
        try:
            with sync_lock(self.lock_path, "autosync", library=self.settings.get_library_path() or None):
                return self._run_locked(mode, progress)
        except SyncBusy as busy:
            return RunResult(mode, RUN_BUSY, error=f"синхронизацию сейчас выполняет: {busy.owner}")

    def _run_locked(self, mode: str, progress) -> RunResult:
        run_id = self.journal.start_run(mode)
        result = RunResult(mode, RUN_DONE, run_id=run_id)
        try:
            folder = str(Path(self.cfg["watch_folder"]).resolve()) if self.cfg["watch_folder"] else ""
            result.reports = self.preview(folder, progress)
            ready = [r for r in result.reports if r.decisions]
            if mode == MODE_AUTO and any(d.auto for r in ready for d in r.decisions):
                rows = self._apply(folder, ready, result, progress)
            else:
                rows = self._decision_rows(ready, MODE_DRY_RUN if mode == MODE_DRY_RUN else MODE_AUTO)
                result.pending = sum(1 for r in rows if r["outcome"] == OUTCOME_PENDING)
                result.would_move = sum(1 for r in rows if r["outcome"] == OUTCOME_WOULD_MOVE)
            self.journal.add_books(run_id, rows)
        except Exception as e:  # журнал фиксирует сбой; уведомление админу — по result.status
            _log.exception("autosync: сбой запуска")
            result.status, result.error = RUN_ERROR, str(e)
        self.journal.finish_run(run_id, result.status, {
            "moved": len(result.moved), "pending": result.pending, "kept": result.kept,
            "removed": result.removed, "would_move": result.would_move, "error": result.error,
            "batches": {r.name: r.status for r in result.reports},
            "notes": result.notes, **result.details,
        })
        return result

    @staticmethod
    def _decision_rows(ready: List[BatchReport], mode: str) -> List[Dict[str, Any]]:
        rows = []
        for r in ready:
            for d in r.decisions:
                outcome = OUTCOME_WOULD_MOVE if d.auto and mode == MODE_DRY_RUN else OUTCOME_PENDING
                for f in d.files:
                    rows.append({"batch": r.name, "source": f, "author": d.author, "series": d.series,
                                 "genre": d.genre, "outcome": outcome, "blocker": d.blocker,
                                 "share": d.share, "signals": _signals_json(d), "codes": r.codes.get(f, [])})
        return rows

    def _make_assigner(self, root: Path, decided_by: str):
        from .genre_assign import GenreAssignmentService

        def record(fb2_path, content, _batch):
            batch = Path(fb2_path).resolve().relative_to(root).parts[0]
            self.memory.record_from_text(content, batch, decided_by)

        return GenreAssignmentService(logger=_LogAdapter(), codes_recorder=record)

    def _apply(self, folder: str, ready: List[BatchReport], result: RunResult, progress) -> List[Dict[str, Any]]:
        """Переписать жанр уверенных книг и синхронизировать их; спорные — оставить."""
        root = Path(folder)
        items: List[Dict[str, Any]] = []
        by_genre: Dict[str, List[str]] = defaultdict(list)
        hold: set = set()
        batches_to_sync = set()
        for r in ready:
            for d in r.decisions:
                for f in d.files:
                    items.append({"batch": r.name, "source": f, "author": d.author, "series": d.series,
                                  "genre": d.genre, "blocker": d.blocker, "share": d.share,
                                  "signals": _signals_json(d), "codes": r.codes.get(f, []), "decided": d.auto})
                if d.auto and d.genre:
                    by_genre[d.genre].extend(d.files)
                    batches_to_sync.add(r.path)
                else:
                    hold.update(d.files)
        known = self.memory.known_series_and_authors()   # память обновлена в preview()
        stats, failed = self._assign_and_sync(root, by_genre, hold, batches_to_sync, "auto", progress)
        rows = self._outcome_rows(root, items, stats, failed, result)
        result.details = run_details(known, stats, rows)
        return rows

    def _assign_and_sync(self, root: Path, by_genre: Dict[str, List[str]], hold: set, batches: set,
                         decided_by: str, progress, replace: Optional[Dict[str, str]] = None) -> tuple:
        """Жанр в файлы → обычная синхронизация порций → автокомпиляция.

        Файлы — пути относительно root (как record.file_path у regen); hold —
        файлы порций, которые остаются на месте. Возвращает (статистика
        синхронизации, файлы, которым не удалось записать жанр).
        """
        # 1) Жанр в файлы. Исходные коды запоминаются перед переписыванием.
        assigner = self._make_assigner(root, decided_by)
        failed = set()
        for genre, files in by_genre.items():
            done = assigner.assign_genre_to_files([str(root / f) for f in files], genre)
            failed |= {f for f in files if not done.get(str(root / f))}

        # 2) Обычная синхронизация порций.
        if progress:
            progress(f"Синхронизация {len(batches)} порций…")
        if self._sync_factory:
            sync = self._sync_factory()
        else:
            from .synchronization import SynchronizationService
            sync = SynchronizationService(self.config_path)
        sync.last_scan_path = root
        sync.memory = self.memory           # дубли по тексту (docs/text-duplicates-design.md)
        sync.replace_library = dict(replace or {})   # «заменить книгу библиотеки» во «Входящих»
        # Папки авторов, ждущие автокомпиляции, — на диске: если процесс до
        # компиляции не доживёт, её доделает следующий прогон (баг №150).
        pending = PendingCompile.beside(self.lock_path)
        sync.pending_compile = pending
        stats = sync.synchronize(log_callback=_log.info, allowed_folders=batches, hold_files=hold | failed) or {}

        # 3) Автокомпиляция серий у затронутых авторов — как в ручной синхронизации.
        touched = set(stats.get("touched_author_dirs") or ()) | pending.load()
        if touched:
            if progress:
                progress(f"Автокомпиляция ({len(touched)} авторов)…")
            compile_fn = self._compile_fn
            if compile_fn is None:
                from .auto_compile_service import auto_compile_library as compile_fn
            try:
                stats["compile_result"] = compile_fn(str(sync.library_path), config_path=self.config_path,
                                                     filter_paths=touched)
            except Exception:
                _log.exception("autosync: сбой автокомпиляции")
                stats["compile_result"] = {"error": True}
            else:
                pending.discard(touched)
        # Сколько перенесённых книг осталось отдельными файлами: остальные вошли
        # в сборники (новые, обновлённые или уже лежавшие) или удалены как уже
        # входящие в них.
        lib = Path(sync.library_path)
        stats["moved_present"] = sum(1 for m in stats.get("moved_books") or []
                                     if m.get("path") and (lib / m["path"]).exists())
        return stats, failed

    @staticmethod
    def _outcome_rows(root: Path, items: List[Dict[str, Any]], stats: dict, failed: set,
                      result: RunResult) -> List[Dict[str, Any]]:
        """Строки журнала: судьба каждой книги после синхронизации."""
        result.notes = {k: stats.get(k) or [] for k in ("reconciliation_notes", "genre_conflict_notes",
                                                         "unknown_genre_notes", "text_duplicate_notes",
                                                         "library_inside_notes", "replaced_library_notes")}
        moved = {m["source"]: m for m in stats.get("moved_books") or []}
        rows = []
        for item in items:
            row = {k: v for k, v in item.items() if k != "decided"}
            f = item["source"]
            m = moved.get(f)
            if m:
                row.update(outcome=OUTCOME_MOVED, library_path=m["path"], title=m.get("title") or "",
                           author=m.get("author") or item["author"], series=m.get("series") or item["series"])
                result.moved.append(row)
            elif not item["decided"]:
                row["outcome"] = OUTCOME_PENDING
                result.pending += 1
            elif (root / f).exists():
                row.update(outcome=OUTCOME_KEPT, blocker="assign_failed" if f in failed else "sync_kept")
                result.kept += 1
            else:
                row["outcome"] = OUTCOME_REMOVED
                result.removed += 1
            rows.append(row)
        return rows

    # ---------- «Входящие» ----------
    def inbox(self) -> List[InboxBatch]:
        """Книги последнего запуска (авто или пробного), ждущие человека и
        всё ещё лежащие в папке наблюдения, — по порциям и единицам."""
        folder = self.cfg["watch_folder"]
        run = self.journal.last_run(modes=(MODE_DRY_RUN, MODE_AUTO))
        if not folder or not run:
            return []
        root = Path(folder).resolve()
        units: Dict[tuple, InboxUnit] = {}
        # Коды жанров — из журнала (записаны при разборе), а не из файлов:
        # чтение 1 500 файлов папки наблюдения занимало ~90 с на каждое
        # открытие «Входящих» и каждое решение по порции (2026-12-04).
        codes_seen: Dict[tuple, Counter] = defaultdict(Counter)
        # Решение человека после прогона, которое синхронизация не довела до
        # конца (оставила книгу), важнее причины из прогона: иначе строка
        # продолжала говорить «голоса разделились», а книга на самом деле
        # ждала сверки автора — без объяснения и кнопок (2026-12-04,
        # «Эксклюзивная классика»).
        later = self.journal.decisions_after(run["id"])
        for row in self.journal.books(run["id"]):
            if row["outcome"] not in (OUTCOME_PENDING, OUTCOME_KEPT):
                continue
            if not (root / row["source"]).exists():
                continue  # уже решено (перемещено) или убрано вручную
            decided = later.get(row["source"])
            if decided and decided["outcome"] == OUTCOME_KEPT:
                row = {**row, "outcome": OUTCOME_KEPT, "blocker": decided["blocker"],
                       "genre": decided["genre"] or row["genre"], "share": 1.0}
            key = (row["batch"], row["author"], row["series"], row["genre"], row["blocker"])
            unit = units.get(key)
            if unit is None:
                unit = units[key] = InboxUnit(batch=row["batch"], author=row["author"], series=row["series"],
                                              genre=row["genre"], share=row["share"] or 0.0,
                                              blocker=row["blocker"], signals=json.loads(row["signals"] or "{}"))
            unit.files.append(row["source"])
            codes_seen[key].update(dict.fromkeys(json.loads(row.get("codes") or "[]"), 1))
        batches: Dict[str, InboxBatch] = {}
        reconcile = self.journal.reconciliation_notes() if units else {}
        for key, unit in units.items():
            unit.files.sort()
            unit.codes = [c for c, _n in codes_seen[key].most_common()]
            # Сверка — при любой причине, пока книга библиотеки на месте: после
            # решения человека следующий автозапуск оценивает книгу заново
            # («не на что опереться») и до синхронизации её не доводит — без
            # этого сравнение и кнопки снова пропадали (2026-12-07,
            # «Одиночество в Сети»). Конфликт виден и до выбора жанра.
            unit.reconcile = [reconcile[_slash(f)] for f in unit.files
                              if _slash(f) in reconcile and self._library_book(reconcile[_slash(f)]).exists()]
            batches.setdefault(unit.batch, InboxBatch(unit.batch)).units.append(unit)
        for b in batches.values():
            b.units.sort(key=lambda u: (-len(u.files), u.author, u.series))
        return sorted(batches.values(), key=lambda b: b.name.lower())

    def dry_run_plan(self) -> List[Dict[str, Any]]:
        """Пробный запуск: что уехало бы в библиотеку. Книги последнего
        запуска, если он был пробным и всё ещё лежат в папке наблюдения, —
        по порциям: [{"batch", "books", "units": [{"genre", "author",
        "series", "books"}]}]. Спорные книги — во «Входящих» (inbox())."""
        folder = self.cfg["watch_folder"]
        run = self.journal.last_run(modes=(MODE_DRY_RUN, MODE_AUTO))
        if not folder or not run or run["mode"] != MODE_DRY_RUN:
            return []
        root = Path(folder).resolve()
        counts: Counter = Counter()
        for row in self.journal.books(run["id"], OUTCOME_WOULD_MOVE):
            if (root / row["source"]).exists():
                counts[(row["batch"], row["genre"] or "", row["author"] or "", row["series"] or "")] += 1
        batches: Dict[str, Dict[str, Any]] = {}
        for (batch, genre, author, series), n in counts.items():
            b = batches.setdefault(batch, {"batch": batch, "books": 0, "units": []})
            b["books"] += n
            b["units"].append({"genre": genre, "author": author, "series": series, "books": n})
        for b in batches.values():
            b["units"].sort(key=lambda u: (u["genre"], u["author"], u["series"]))
        return sorted(batches.values(), key=lambda b: b["batch"].lower())

    def _watch_file(self, rel: str) -> Optional[Path]:
        """Файл папки наблюдения по пути из формы — только внутри неё."""
        folder = self.cfg["watch_folder"]
        if not folder or not rel:
            return None
        root = Path(folder).resolve()
        path = (root / rel).resolve()
        if path == root or root not in path.parents or not path.is_file():
            return None
        return path

    def _library_book(self, note: Dict[str, Any]) -> Path:
        """Книга библиотеки из заметки сверки (запись БД — путь до сжатия)."""
        library = Path(self.settings.get_library_path() or "")
        path = library / _slash(note.get("existing_file_path") or "")
        if not path.exists() and path.suffix.lower() == ".fb2":
            path = path.with_name(path.name + ".zip")
        return path

    def reconcile_info(self, rel: str, genre: str = "") -> Optional[Dict[str, Any]]:
        """Сравнение книги на «сверке автора» с книгой библиотеки — что
        показать человеку до решения. None — заметки нет или файла уже нет."""
        from . import ownership_hooks
        from .text_fingerprint import classify
        note = self.journal.reconciliation_notes().get(_slash(rel))
        incoming = self._watch_file(rel)
        if note is None or incoming is None:
            return None
        library = Path(self.settings.get_library_path() or "")
        lib_path = self._library_book(note)
        info: Dict[str, Any] = {
            "file": rel, "batch": Path(_slash(rel)).parts[0], "note": note,
            "incoming": {"path": _slash(rel), "author": note.get("incoming_author") or ""},
            "library": {"path": _slash(os.path.relpath(lib_path, library)) if lib_path.exists() else
                        _slash(note.get("existing_file_path") or ""),
                        "author": note.get("existing_author") or "", "exists": lib_path.exists()},
            "verdict": RECONCILE_DIFFERENT, "incoming_in_library": 0, "library_in_incoming": 0,
        }
        a = _book_facts(incoming)
        info["incoming"].update(text_chars=a["text_chars"], paras=a["print"].paras, file_bytes=a["file_bytes"])
        if lib_path.exists():
            b = _book_facts(lib_path)
            info["library"].update(text_chars=b["text_chars"], paras=b["print"].paras, file_bytes=b["file_bytes"],
                                   in_use=ownership_hooks.in_use(lib_path))
            shared = len(a["print"].sample & b["print"].sample)
            found = classify(shared, len(a["print"].sample), len(b["print"].sample))
            if a["print"].sample and b["print"].sample:
                info["incoming_in_library"] = round(100 * shared / len(a["print"].sample))
                info["library_in_incoming"] = round(100 * shared / len(b["print"].sample))
            if found and found[0] == "same":
                info["verdict"] = RECONCILE_SAME
            elif found and found[0] == "inside":
                info["verdict"] = RECONCILE_INCOMING_INSIDE if found[1] >= found[2] else RECONCILE_LIBRARY_INSIDE
            elif found:
                info["verdict"] = RECONCILE_EDITION
            info["library_fuller"] = b["text_chars"] >= a["text_chars"]
        # куда ляжет при переносе: жанр / автор (существующая папка — с тем же
        # написанием, что подберёт синхронизация) / серия
        genre = genre or note.get("genre") or ""
        author, series = note.get("incoming_author") or "", note.get("series") or ""
        info["target"] = "/".join(x for x in (genre, author, series) if x)
        info["target_author_exists"] = bool(genre and author and (library / genre / author).is_dir())
        return info

    def reconcile_delete(self, rel: str) -> bool:
        """Удалить книгу на «сверке автора» из папки наблюдения."""
        path = self._watch_file(rel)
        if path is None or _slash(rel) not in self.journal.reconciliation_notes():
            return False
        path.unlink()
        return True

    def reconcile_allow_move(self, rel: str) -> bool:
        """Разрешить перенос: синхронизация больше не держит эту книгу на
        сверке и переносит её как отдельную (решение по порции — следом)."""
        from .synchronization import _add_to_reconciliation_skip_set
        note = self.journal.reconciliation_notes().get(_slash(rel))
        if self._watch_file(rel) is None or note is None:
            return False
        # ключ — путь в точности как у синхронизации (record.file_path)
        _add_to_reconciliation_skip_set(note["incoming_file_path"])
        return True

    def reconcile_replacement(self, rel: str) -> Optional[Dict[str, str]]:
        """«Заменить книгу библиотеки пришедшей»: {путь входящей, как у
        синхронизации: путь книги в библиотеке} для decide(replace=...).
        None — книги на сверке нет или книги библиотеки уже нет."""
        note = self.journal.reconciliation_notes().get(_slash(rel))
        if note is None or self._watch_file(rel) is None:
            return None
        old = self._library_book(note)
        if not old.exists():
            return None
        library = Path(self.settings.get_library_path() or "")
        return {note["incoming_file_path"]: _slash(os.path.relpath(old, library))}

    def decide_all(self, batch: str, genre: str,
                   progress: Optional[Callable[[str], None]] = None) -> RunResult:
        """Один жанр всей порции (кнопка в Telegram, «Применить ко всем»)."""
        current = {b.name: b for b in self.inbox()}.get(batch)
        if current is None:
            return RunResult(MODE_MANUAL, RUN_ERROR, error=f"порции «{batch}» уже нет во «Входящих»")
        return self.decide(batch, {u.uid: genre for u in current.units}, progress)

    def decide(self, batch: str, choices: Dict[str, str],
               progress: Optional[Callable[[str], None]] = None,
               only: Optional[Iterable[str]] = None,
               replace: Optional[Dict[str, str]] = None) -> RunResult:
        """Решения человека по порции из «Входящих»: {id единицы: жанр}.
        Выбранные единицы получают жанр и синхронизируются; остальные книги
        порции остаются на месте. only — только эти книги единиц (кнопка
        «сверки автора» решает одну книгу)."""
        result = RunResult(MODE_MANUAL, RUN_DONE)
        inbox = {b.name: b for b in self.inbox()}
        if batch not in inbox:
            result.status, result.error = RUN_ERROR, f"порция «{batch}» не найдена во «Входящих»"
            return result
        root = Path(self.cfg["watch_folder"]).resolve()
        units = {u.uid: u for u in inbox[batch].units}
        chosen = {uid: g for uid, g in choices.items() if g and uid in units}
        only = set(only) if only is not None else None
        if not chosen or (only is not None and not any(f in only for uid in chosen for f in units[uid].files)):
            result.status, result.error = RUN_ERROR, "не выбран ни один жанр"
            return result
        try:
            with sync_lock(self.lock_path, "inbox", library=self.settings.get_library_path() or None):
                result.run_id = self.journal.start_run(MODE_MANUAL)
                by_genre: Dict[str, List[str]] = defaultdict(list)
                items: List[Dict[str, Any]] = []
                for uid, genre in chosen.items():
                    u = units[uid]
                    files = [f for f in u.files if only is None or f in only]
                    by_genre[genre].extend(files)
                    items += [{"batch": batch, "source": f, "author": u.author, "series": u.series, "genre": genre,
                               "blocker": "", "share": u.share, "signals": u.signals, "decided": True}
                              for f in files]
                decided = {i["source"] for i in items}
                batch_dir = root / batch
                hold = {os.path.relpath(os.path.join(d, n), root)
                        for d, _s, names in os.walk(batch_dir) for n in names if is_book_file(n)} - decided
                library = self.settings.get_library_path()
                if library and os.path.isdir(library):
                    # «дополнили серии / новые» — относительно текущей библиотеки
                    # (индекс строится в фоне — относительно того, что в нём есть)
                    self.memory.refresh_for_sync(library, progress=_index_progress(progress))
                known = self.memory.known_series_and_authors()
                stats, failed = self._assign_and_sync(root, by_genre, hold, {str(batch_dir)}, "user", progress,
                                                      replace=replace)
                rows = self._outcome_rows(root, items, stats, failed, result)
                result.details = run_details(known, stats, rows)
                self.journal.add_books(result.run_id, rows)
                self.journal.finish_run(result.run_id, result.status, {
                    "batch": batch, "moved": len(result.moved), "kept": result.kept,
                    "removed": result.removed, "notes": result.notes, **result.details})
        except SyncBusy as busy:
            result.status, result.error = RUN_BUSY, f"синхронизацию сейчас выполняет: {busy.owner}"
        return result


def _slash(path: str) -> str:
    return path.replace("\\", "/")


# ---------- «Входящие»: сверка автора (2026-12-04) ----------
# Книга оставлена синхронизацией на «сверку автора»: в библиотеке та же серия
# и название, но другой состав авторов, а текст не совпал (совпавший удаляет
# сама синхронизация). Человек решает во «Входящих», видя сравнение.

RECONCILE_SAME = "same"                    # та же книга
RECONCILE_INCOMING_INSIDE = "incoming_inside"  # пришедшая внутри библиотечной
RECONCILE_LIBRARY_INSIDE = "library_inside"    # библиотечная внутри пришедшей
RECONCILE_EDITION = "edition"              # другое издание: совпадает от половины до 90 %
RECONCILE_DIFFERENT = "different"          # разные книги


def _book_facts(path: Path) -> Dict[str, Any]:
    from .fb2_utils import fb2_body_text, read_fb2_bytes
    from .text_fingerprint import text_print
    raw = read_fb2_bytes(path)
    return {"print": text_print(raw), "text_chars": len(fb2_body_text(raw)), "file_bytes": path.stat().st_size}


def _author_names(author: str) -> List[str]:
    """Имена из папки автора: у соавторов они через запятую."""
    return [x.strip() for x in (author or "").split(",") if x.strip()]


def run_details(known: tuple, stats: Dict[str, Any], rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Итоги запуска для страницы «Входящие» (docs/watch-folder-autosync-design.md):
    по каждой серии, куда легли книги, — дополнена ли (серия уже была в
    библиотеке до запуска) или новая; новые авторы; замены более полными
    версиями, дубли, автокомпиляция. known — known_series_and_authors() до
    синхронизации."""
    series_known, authors_known = known
    # папка соавторов — «Абрамов Андрей, Карелин Сергей»: новизна — по каждому имени
    names_known = {n for a in authors_known for n in _author_names(a)}
    groups: Counter = Counter()
    for r in rows:
        if r.get("outcome") == OUTCOME_MOVED and r.get("library_path"):
            _genre, author, series = parse_library_path(r["library_path"])
            groups[(author, _SEP.join(series))] += 1
    series = []
    for (author, skey), n in sorted(groups.items(), key=lambda kv: (kv[0][0].lower(), kv[0][1].lower())):
        state = "none" if not skey else ("extended" if (author, skey) in series_known else "new")
        new_names = [x for x in _author_names(author) if x not in names_known]
        series.append({"author": author, "series": skey.replace(_SEP, " / "), "books": n, "state": state,
                       "new_author": bool(new_names), "new_names": new_names})
    compile_result = stats.get("compile_result") or {}

    def total(state):
        return sum(s["books"] for s in series if s["state"] == state)

    return {
        "series": series,
        "series_extended": sum(1 for s in series if s["state"] == "extended"),
        "books_extended": total("extended"),
        "series_new": sum(1 for s in series if s["state"] == "new"),
        "books_new_series": total("new"),
        "books_no_series": total("none"),
        "authors_new": sorted({x for s in series for x in s["new_names"]}, key=str.lower),
        "replaced": stats.get("replaced", 0),
        # duplicates_deleted — все удалённые дубли, в том числе тома, уже входящие в сборник
        "dup_compilation": stats.get("compilation_deletions", 0),
        "dup_library": max(0, stats.get("duplicates_deleted", 0) - stats.get("compilation_deletions", 0)),
        # из них — та же книга с другими авторами в описании (текст совпал)
        "dup_other_authors": stats.get("duplicates_other_authors", 0),
        # из них — тот же текст под другим именем или внутри книги библиотеки
        "dup_text": stats.get("duplicates_by_text", 0),
        "compiled": compile_result.get("built", compile_result.get("ok", 0)),
        "moved_present": stats.get("moved_present"),
        "compile_failed": compile_result.get("fail", 0),
        "compile_error": bool(compile_result.get("error")),
        # проверка по тексту пропущена: индекс строился ({done, total, since})
        "text_check_skipped": stats.get("text_check_skipped"),
    }


def notify(service: "AutosyncService", result: RunResult,
           link: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
           client=None, include: Optional[Callable[[Dict[str, Any]], bool]] = None,
           recipients: Optional[List[tuple]] = None) -> Dict[str, str]:
    """Telegram после планового запуска (и скана библиотеки): новинки — в
    канал, получателям — одно обобщённое сообщение: итог запуска и список
    порций, ждущих решения. Отдельных сообщений по порциям нет (2026-11-26:
    по сообщению с кнопками на каждую порцию — слишком много). Ошибки
    Telegram не пробрасываются: их видно в логе и в возвращаемом
    {адресат: "ok" | причина}.

    `recipients` — [(chat id, решает ли)]: суперпользователь получает ссылку
    на «Входящие», назначенный пользователь — то же сообщение без неё
    (docs/watch-folder-autosync-design.md, «Получатели оповещений»). Не задано — только «chat id
    суперпользователя» из настроек.

    `include(строка журнала)` — какие новинки можно показать в канале (он
    общий для всех привязанных пользователей: только книги открытых всем
    библиотек, docs/multiuser-design.md); остальные отмечаются объявленными
    без показа."""
    from .telegram_notify import (
        TelegramError,
        build_admin_report,
        build_new_books_message,
        client_for,
        explain_error,
    )

    cfg = service.cfg
    if not cfg["telegram_token"] or result.status in (RUN_OFF, RUN_BUSY):
        return {}
    client = client or client_for(cfg)
    sent: Dict[str, str] = {}
    journal = service.journal

    # Канал: всё перемещённое и ещё не объявленное (в т.ч. решения из «Входящих»).
    if cfg["telegram_channel"]:
        rows, run_ids = journal.unannounced()
        if include is not None:
            rows = [r for r in rows if include(r)]
        try:
            if rows:
                client.send_message(cfg["telegram_channel"], build_new_books_message(rows, link))
                sent["channel"] = "ok"
            journal.mark_announced(run_ids)
        except TelegramError as e:
            sent["channel"] = explain_error(e)
            _log.warning("autosync: сводка в канал не отправлена: %s", e.description)

    # Получатели: только когда есть что сказать — иначе каждую ночь одно и то же.
    if recipients is None:
        recipients = [(cfg["telegram_admin_chat"], True)] if cfg["telegram_admin_chat"] else []
    if recipients:
        pending = [{"batch": b.name, "books": b.books} for b in service.inbox()]
        signature = json.dumps(sorted((p["batch"], p["books"]) for p in pending), ensure_ascii=False)
        notes = result.notes or {}
        changed = (result.status == RUN_ERROR or result.moved or result.kept or result.would_move
                   or any(notes.values()))
        base = (cfg["public_url"] or "").rstrip("/")
        summary = {"status": result.status, "mode": result.mode, "moved": len(result.moved),
                   "kept": result.kept, "removed": result.removed, "would_move": result.would_move,
                   "error": result.error, "notes": notes}
        for chat, decides in recipients:
            chat = str(chat)
            key = _recipient_key(cfg, chat)
            if changed or signature != journal.get_state(f"admin_pending{key}"):
                inbox_url = f"{base}/fb2parser/inbox/" if base and decides else ""
                try:
                    client.send_message(chat, build_admin_report(summary, pending, inbox_url))
                    journal.set_state(f"admin_pending{key}", signature)
                    sent[f"admin{key}"] = "ok"
                except TelegramError as e:
                    sent[f"admin{key}"] = explain_error(e)
                    _log.warning("autosync: отчёт %s не отправлен: %s", chat, e.description)
    return sent


def _recipient_key(cfg: Dict[str, Any], chat: str) -> str:
    """Суффикс отметок «уже сказано» получателя: у «chat id суперпользователя»
    — прежние ключи (без суффикса), чтобы после обновления не было повторов."""
    return "" if chat == str(cfg["telegram_admin_chat"]).strip() else f":{chat}"


class _LogAdapter:
    """Logger-интерфейс GenreAssignmentService поверх logging."""

    def log(self, msg, *_a, **_k):
        _log.info(msg)
