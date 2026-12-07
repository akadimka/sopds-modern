"""
Мост к fb2parser_core — тонкий слой для функций, требующих config.json.
Все пользовательские данные (config, app_settings, genres.xml) хранятся
в src/fb2_data/ внутри проекта sopds-modern.
"""
import os
import subprocess
import sys
import time

_FB2_DATA_DIR      = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "fb2_data"))
_FB2_SETTINGS_DIR  = os.path.join(_FB2_DATA_DIR, "settings")
_FB2_CSV_DIR       = os.path.join(_FB2_DATA_DIR, "csv")


def _config_path() -> str:
    return os.path.join(_FB2_SETTINGS_DIR, "config.json")


def _genres_path() -> str:
    return os.path.join(_FB2_DATA_DIR, "genres.xml")


def _csv_dir() -> str:
    os.makedirs(_FB2_CSV_DIR, exist_ok=True)
    return _FB2_CSV_DIR


def get_genres_manager():
    from fb2parser_core.genres_manager import GenresManager
    gm = GenresManager(_genres_path())
    gm.load()
    return gm


def _memory_path() -> str:
    return os.path.join(_FB2_SETTINGS_DIR, "library_memory.db")


def _series_check_path() -> str:
    """Последний отчёт «Дубли серий» (opds_catalog/series_check.py)."""
    return os.path.join(_FB2_SETTINGS_DIR, "series_check.json")


def _series_check_cache_path() -> str:
    """Кэш «Дублей серий»: число символов и тома книг по файлу (series_check.BookStats)."""
    return os.path.join(_FB2_SETTINGS_DIR, "series_check_cache.db")


def _sync_lock_path() -> str:
    """Общая блокировка ручной синхронизации и автосинхронизации (sync_lock)."""
    return os.path.join(_FB2_SETTINGS_DIR, "sync.lock")


def get_library_memory():
    from fb2parser_core.library_memory import LibraryMemory
    return LibraryMemory(_memory_path(), start_build=start_index_build)


# Индекс библиотеки для дублей по тексту строится в фоне отдельным процессом
# (docs/text-duplicates-design.md, «Индекс»): первое построение — часы, ни
# синхронизация, ни «Входящие» его не ждут. Процесс один (замок в
# LibraryMemory.build_index), с пониженным приоритетом — сайт и OPDS не тормозят.
_SRC_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
_INDEX_SPAWN_EVERY = 120            # не чаще, секунд: процессу нужно время взять замок
_index_spawned_at = 0.0


def _index_build_command() -> list:
    cmd = [sys.executable, os.path.join(_SRC_DIR, "manage.py"), "library_text_index", "--background"]
    if os.name == "posix" and os.path.exists("/usr/bin/nice"):
        cmd = ["/usr/bin/nice", "-n", "10"] + cmd
    return cmd


def start_index_build() -> bool:
    """Запустить построение индекса в фоне (manage.py library_text_index).
    False — уже строится или запуск был только что."""
    global _index_spawned_at
    if time.monotonic() - _index_spawned_at < _INDEX_SPAWN_EVERY:
        return False
    from fb2parser_core.library_memory import LibraryMemory
    if LibraryMemory(_memory_path()).build_state() is not None:
        return False
    _index_spawned_at = time.monotonic()
    log_dir = os.path.join(_SRC_DIR, "log")
    os.makedirs(log_dir, exist_ok=True)
    kwargs = {"cwd": _SRC_DIR, "stdin": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
    else:
        kwargs["start_new_session"] = True
    with open(os.path.join(log_dir, "library_text_index.log"), "a", encoding="utf-8") as log:
        subprocess.Popen(_index_build_command(), stdout=log, stderr=subprocess.STDOUT, **kwargs)
    return True


def ensure_index_build() -> bool:
    """При старте службы: на машине, где синхронизируют библиотеку (задана
    папка наблюдения), индекс неполон — запустить построение. На зеркале
    (папки наблюдения нет) индекс не нужен и не строится. True — запущено."""
    from fb2parser_core.library_memory import SYNC_INDEX_LIMIT_BYTES
    from fb2parser_core.settings_manager import SettingsManager
    sm = SettingsManager(_config_path())
    watch = (sm.get_autosync_settings().get("watch_folder") or "").strip()
    library = sm.get_library_path()
    if not watch or not os.path.isdir(watch) or not library or not os.path.isdir(library):
        return False
    memory = get_library_memory()
    if memory.build_state() is not None:
        return False
    stats = memory.refresh(library, limit_bytes=SYNC_INDEX_LIMIT_BYTES)
    return bool(stats["pending"]) and start_index_build()


def index_build_view() -> dict:
    """Для «Входящих» и настроек: идёт ли построение индекса, сколько книг
    ждут проверки по тексту и что нашла проверка после прошлого построения."""
    memory = get_library_memory()
    state = memory.build_state()
    status = memory.build_status()
    view = {"building": state, "unchecked": memory.unchecked_count(), "found": [], "finished": None}
    if state is None and status.get("finished"):
        from datetime import datetime
        view["finished"] = datetime.fromtimestamp(status["finished"])
        view["found"] = status.get("found") or []
    if state is not None and state.get("total"):
        view["percent"] = int(100 * state["done"] / state["total"])
    return view


def _make_codes_recorder():
    """Запись исходных кодов <genre> в память автосинхронизации перед тем,
    как ручное назначение жанра их перепишет (docs/watch-folder-autosync-design.md).

    Порция — папка, которой назначают жанр; при назначении отдельным файлам
    — папка сканирования целиком (осторожно: несколько её подпапок считаются
    ОДНОЙ порцией, поэтому правило «код → жанр» из таких назначений
    становится надёжным не быстрее, чем на самом деле подтверждено).
    """
    from fb2parser_core.settings_manager import SettingsManager
    memory = get_library_memory()
    scan_root = SettingsManager(_config_path()).get_last_scan_path() or ""

    def record(fb2_path, content, batch):
        memory.record_from_text(content, batch or scan_root or os.path.dirname(str(fb2_path)), "user")

    return record


def get_genre_assignment_service(logger=None):
    from fb2parser_core.genre_assign import GenreAssignmentService
    return GenreAssignmentService(logger=logger, codes_recorder=_make_codes_recorder())


def get_autosync_service():
    from fb2parser_core.autosync_service import AutosyncService
    return AutosyncService(_config_path(), get_library_memory(), get_genres_manager(),
                           lock_path=_sync_lock_path())


def get_sync_service():
    from fb2parser_core.synchronization import SynchronizationService
    svc = SynchronizationService(_config_path())
    svc.memory = get_library_memory()   # дубли по тексту (docs/text-duplicates-design.md)
    return svc


def get_normalization_settings():
    from fb2parser_core.settings_manager import SettingsManager
    return SettingsManager(_config_path())
