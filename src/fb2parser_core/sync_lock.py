"""Блокировка синхронизации библиотеки между процессами.

Ручная синхронизация идёт в процессе веб-сервера, автосинхронизация — в
процессе планового скана (docs/watch-folder-autosync-design.md). Обе
перемещают файлы в одну библиотеку, поэтому одновременно работать им
нельзя. Блокировка — файл, созданный атомарно (O_EXCL); он хранит, кто,
на какой машине и когда её взял, и отметку «жив», которую держатель
обновляет раз в минуту. Брошенный упавшим процессом файл считается
устаревшим, если отметка не обновлялась BEAT_STALE или (на этой же машине)
процесса больше нет.

Кроме блокировки машины — общая в корне библиотеки (`library=`): с одной
библиотекой работают сервер и ПК по сети (SMB), и операции на них не должны
идти одновременно. Часы машин должны идти примерно одинаково (NTP): чужая
отметка сверяется по своим часам с запасом BEAT_STALE.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_log = logging.getLogger(__name__)

DEFAULT_STALE_AFTER = 6 * 3600      # блокировка без отметки «жив» (записанная до неё)
BEAT_EVERY = 60                     # держатель обновляет отметку «жив», секунд
BEAT_STALE = 30 * 60                # отметка старше — держатель упал или завис
LIBRARY_LOCK_NAME = ".sopds-sync.lock"
HOST = socket.gethostname()


class SyncBusy(RuntimeError):
    """Синхронизацию уже выполняет кто-то другой (owner — кто именно)."""

    def __init__(self, owner: str):
        super().__init__(owner)
        self.owner = owner


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _win_pid_alive(pid: int) -> bool:
    """Windows: процесс есть и ещё не завершился (код выхода STILL_ACTIVE).
    Раньше на Windows всегда True — зависшее состояние синхронизации
    («идёт», а процесса нет) не снималось никогда (баг №147)."""
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # нет доступа — процесс существует, но чужой; иначе — его нет
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        # os.kill(pid, 0) на Windows не проверяет, а завершает процесс.
        try:
            return _win_pid_alive(pid)
        except (OSError, AttributeError):
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Завершившийся, но ещё не прибранный родителем процесс («зомби») на
    # os.kill(pid, 0) отвечает как живой.
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as f:
            return f.read().rsplit(")", 1)[-1].split()[0] != "Z"
    except OSError:
        return True


def _is_stale(path: Path, info: dict, stale_after: float) -> bool:
    beat = info.get("beat")
    if beat is not None:
        # Держатель раз в BEAT_EVERY обновляет отметку: тишина дольше
        # BEAT_STALE — процесс упал или завис, сколько бы ни шла операция
        # (шаг 3 чистки — 6 часов). Блокировку другой машины (host) по PID
        # не проверить — только по отметке.
        if time.time() - float(beat) > BEAT_STALE:
            return True
        if info.get("host") != HOST:
            return False
    else:
        since = info.get("since")
        if since is None:
            try:
                since = path.stat().st_mtime
            except OSError:
                return True
        if time.time() - float(since) > stale_after:
            return True
    pid = info.get("pid")
    return isinstance(pid, int) and not _pid_alive(pid)


def _busy_owner(info: dict) -> str:
    owner = str(info.get("owner", "?"))
    host = info.get("host")
    return f"{owner} ({host})" if host and host != HOST else owner


def _acquire(path: Path, owner: str, stale_after: float) -> dict:
    if path.name != LIBRARY_LOCK_NAME:
        path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in (1, 2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            info = _read(path)
            if attempt == 1 and _is_stale(path, info, stale_after):
                _log.warning("sync_lock: снимаю устаревшую блокировку %s", info or path)
                path.unlink(missing_ok=True)
                continue
            raise SyncBusy(_busy_owner(info)) from None
        now = time.time()
        record = {"owner": owner, "host": HOST, "pid": os.getpid(), "since": now, "beat": now}
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f)
        return record
    raise SyncBusy("?")


def _heartbeat(paths, records, stop: threading.Event) -> None:
    while not stop.wait(BEAT_EVERY):
        for path, record in zip(paths, records):
            record["beat"] = time.time()
            # Целиком через временный файл: запись на месте на миг оставляла
            # файл пустым, и другая машина видела блокировку без хозяина.
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            try:
                tmp.write_text(json.dumps(record), encoding="utf-8")
                os.replace(tmp, path)
            except OSError as exc:      # сеть до библиотеки пропала — отметка догонит
                _log.warning("sync_lock: не обновлена отметка %s: %s", path, exc)
                tmp.unlink(missing_ok=True)


@contextmanager
def sync_lock(lock_path, owner: str, stale_after: float = DEFAULT_STALE_AFTER, library=None):
    """Блокировка этой машины (`lock_path`) и — если задана `library` — общая
    блокировка в корне библиотеки (`LIBRARY_LOCK_NAME`). Общую видят все
    машины, которые меняют библиотеку: сервер и ПК, работающий с ней по сети
    (2026-11-04: синхронизация с ПК шла одновременно с чисткой на сервере —
    у каждой машины была своя блокировка, они друг друга не видели)."""
    paths = [Path(lock_path)]
    if library and Path(library).is_dir():
        # Папки библиотеки нет (сеть до сервера пропала, не настроена) — её не
        # создаём: операция сама сообщит, что библиотеки нет.
        paths.append(Path(library) / LIBRARY_LOCK_NAME)
    taken = []
    records = []
    stop = threading.Event()
    beat = None
    try:
        for path in paths:
            records.append(_acquire(path, owner, stale_after))
            taken.append(path)
        beat = threading.Thread(target=_heartbeat, args=(taken, records, stop), daemon=True,
                                name="sync-lock-heartbeat")
        beat.start()
        yield
    finally:
        stop.set()
        if beat is not None:
            beat.join(timeout=5)
        for path in reversed(taken):
            path.unlink(missing_ok=True)


def lock_holder(lock_path) -> dict | None:
    """Кто сейчас держит блокировку `lock_path` ({owner, host, pid, since,
    beat}) или None — нет её или брошена."""
    path = Path(lock_path)
    if not path.exists():
        return None
    info = _read(path)
    if not info or _is_stale(path, info, DEFAULT_STALE_AFTER):
        return None
    return info


def library_lock_holder(library) -> dict | None:
    """Кто сейчас держит общую блокировку библиотеки ({owner, host, since})
    или None — для окна синхронизации: видно до запуска, что библиотека занята
    (в том числе другой машиной)."""
    if not library:
        return None
    return lock_holder(Path(library) / LIBRARY_LOCK_NAME)
