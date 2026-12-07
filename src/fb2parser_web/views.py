import json
import logging
import os
import re
import threading
import time
import unicodedata as _ud

from django.contrib.auth.decorators import user_passes_test
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils.html import escape
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views.decorators.http import require_http_methods

from fb2parser_core.path_safety import is_within
from opds_catalog import opdsdb
from opds_catalog.models import Author, Book, Catalog, Counter, Genre, Series
from opds_catalog.sopds_config import sopds_cfg as config
from opds_catalog.sopdscan import opdsScanner

from .job_state import JobFlag, JobState

# ── Состояние сканирования (общий кэш — виден всем worker-процессам gunicorn) ─
scan_job = JobState("fb2parser:scan", {
    "running": False,
    "done": False,
    "error": None,
    "processed": 0,
    "total": 0,
    "current": "",
    "books_added": 0,
    "books_skipped": 0,
    "bad_books": 0,
    "bad_list": [],   # [(rel_path/name, error_msg), ...]
    "stage": "",      # "autosync" | "scan" — см. opds_catalog/autosync_hooks.py
    "autosync": None,  # итог автосинхронизации перед полным сканом
})


# fb2parser — инструмент суперпользователя (роль — is_superuser, как на сайте;
# одного is_staff мало: он работает с файлами сервера и всей библиотекой).
superuser_required = user_passes_test(lambda u: u.is_active and u.is_superuser, login_url="/web/login/")


class _ErrorCapture(logging.Handler):
    """Перехватывает ERROR-записи сканера и складывает их в scan_job."""

    def emit(self, record):
        if record.levelno >= logging.ERROR:
            msg = self.format(record)
            state = scan_job.get()
            if len(state["bad_list"]) < 200:
                state["bad_list"].append(msg)
                scan_job.update(bad_list=state["bad_list"])


class _TrackingScanner(opdsScanner):
    """Сканер с перехватом processfile для обновления прогресса."""

    def processfile(self, name, full_path, file, cat, archive=0, file_size=0):
        scan_job.update(processed=scan_job["processed"] + 1, current=name)
        super().processfile(name, full_path, file, cat, archive, file_size)



# ── Журнал действий (docs/activity-log-design.md, шаг 4) ────────────────────

def activity_totals(stats):
    from sopds_web_backend.activity import totals
    return totals(stats)


def _journal(action, state, ok=True, **details):
    """Итог фоновой операции — в журнал: кто запустил — `started_by` в
    состоянии задачи."""
    from sopds_web_backend import activity
    activity.record_operation(action, (state or {}).get("started_by"), ok=ok, **details)


def _journal_deleted(request, what, deleted, errors):
    from sopds_web_backend import activity
    if deleted or errors:
        activity.record(request, "files_deleted", ok=not errors, what=what,
                        totals=activity_totals({"deleted": len(deleted) if isinstance(deleted, (list, tuple)) else deleted,
                                                "errors": len(errors) if isinstance(errors, (list, tuple)) else errors}))


_GENRE_EDIT_FIELDS = ("name", "new_name", "parent", "direction", "code", "pattern", "section", "genre")


def _journal_genres(view):
    """Правка списка жанров (genres.xml, привязки кодов) — в журнал, если
    удалась: какая операция и с чем."""
    from functools import wraps

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if response.status_code == 200 and b'"ok": false' not in response.content:
            from sopds_web_backend import activity
            values = [f"{f}={request.POST[f].strip()}" for f in _GENRE_EDIT_FIELDS if request.POST.get(f, "").strip()]
            activity.record(request, "genres_edited", operation=view.__name__.removeprefix("genres_"),
                            change="; ".join(values))
        return response
    return wrapper


def _count_files(root_path):
    """Предварительный подсчёт файлов книг для прогресс-бара."""
    try:
        extensions = set(
            e.lstrip(".") for e in config.SOPDS_BOOK_EXTENSIONS.split()
        )
        total = 0
        for _, _, files in os.walk(root_path, followlinks=True):
            for f in files:
                ext = os.path.splitext(f)[1].lower().lstrip(".")
                if ext in extensions or ext == "zip":
                    total += 1
        return total
    except Exception:
        return 0


def _is_scoped_scan(root_path) -> bool:
    """Точечный пересмотр подпапки библиотеки (а не всей библиотеки)."""
    if not config.SOPDS_ROOT_LIB:
        return False
    norm_root = os.path.normcase(os.path.normpath(root_path))
    norm_lib_root = os.path.normcase(os.path.normpath(config.SOPDS_ROOT_LIB))
    rel_path = os.path.relpath(root_path, config.SOPDS_ROOT_LIB)
    return norm_root != norm_lib_root and not rel_path.startswith("..")


def _run_scan_thread(root_path):
    """Тело фонового потока сканирования."""
    from django import db

    db.connections.close_all()
    autosync = None
    try:
        # Полный скан — как плановый: сначала автосинхронизация папки
        # наблюдения (книги попадут в этот же скан), Telegram — после скана.
        # Точечный пересмотр подпапки её не запускает: автосинхронизация
        # раскладывает книги по всей библиотеке, а такой скан их не увидит.
        if not _is_scoped_scan(root_path):
            from opds_catalog.autosync_hooks import run_autosync, summary
            scan_job.update(stage="autosync")
            autosync = run_autosync()
            scan_job.update(stage="scan", autosync=summary(autosync))
        total = _count_files(root_path)
        scan_job.update(total=total, processed=0, current="")

        scan_logger = logging.getLogger("fb2parser.scan")
        capture = _ErrorCapture()
        capture.setLevel(logging.ERROR)
        scan_logger.addHandler(capture)
        # also capture errors from the root scanner logger
        root_scan_logger = logging.getLogger("scanner")
        root_scan_logger.addHandler(capture)
        scanner = _TrackingScanner(scan_logger)

        # Баг: кнопка "Скан" всегда прогоняла ПОЛНОЕ пересканирование всей
        # библиотеки (scan_all() игнорирует переданный root_path — он
        # использовался только для оценки прогресс-бара) вне зависимости
        # от того, какая папка была отмечена в дереве. Пользователь отмечал
        # конкретную подпапку, ожидая точечного пересканирования — а на деле
        # результат (в т.ч. панель жанров) не менялся, потому что реально
        # сканировалось всё то же самое config.SOPDS_ROOT_LIB целиком.
        #
        # Точечное пересканирование одной подпапки уже реализовано и
        # используется в sopds_watch.py (avail_check_prepare_scoped +
        # scan_path + books_del_phisical_scoped + cleanup_orphan_entities) —
        # переиспользуем тот же приём здесь, когда root_path — настоящая
        # подпапка библиотеки (не сам её корень).
        rel_path = os.path.relpath(root_path, config.SOPDS_ROOT_LIB) if config.SOPDS_ROOT_LIB else None
        if _is_scoped_scan(root_path):
            opdsdb.avail_check_prepare_scoped(rel_path)
            scanner.scan_path(root_path)
            opdsdb.books_del_scoped(rel_path, config.SOPDS_DELETE_LOGICAL)
            opdsdb.cleanup_orphan_entities()
        else:
            scanner.scan_all()
        Counter.objects.update_known_counters()
        Counter.objects.update("manual_scan", scanner.books_added)

        scan_job.update(done=True, running=False,
                         books_added=scanner.books_added,
                         books_skipped=scanner.books_skipped,
                         bad_books=scanner.bad_books)
        if autosync is not None:
            from opds_catalog.autosync_hooks import notify_autosync
            notify_autosync(autosync)
    except Exception as exc:
        scan_job.update(error=str(exc), running=False)
    finally:
        from django import db as _db
        _db.connections.close_all()
        scan_job.finish()


def _ctx(page_id, title, **kwargs):
    return {"fb2_page": page_id, "fb2_title": title, **kwargs}


def _job_pct(state) -> int:
    """Процент выполнения фоновой задачи (JobState) для прогресс-бара."""
    total = state.get("total") or 0
    return min(100, int(state["processed"] / total * 100)) if total > 0 else 0


def _render_job(template, state, **extra):
    """HTML-фрагмент статуса фоновой задачи: state + pct + доп. контекст."""
    from django.template.loader import render_to_string
    return HttpResponse(render_to_string(template, {"state": state, "pct": _job_pct(state), **extra}))


@superuser_required
def dashboard(request):
    root = request.session.get('dashboard_root') or config.SOPDS_ROOT_LIB or ""
    state = genre_scan_job.get()
    return render(request, "fb2parser/dashboard.html", _ctx(
        "dashboard", _("Home"),
        root=root,
        state=state,
    ))


@superuser_required
@require_http_methods(["POST"])
def dashboard_set_root(request):
    from django.http import JsonResponse

    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    path = request.POST.get("path", "").strip()
    if path and os.path.isdir(path):
        request.session['dashboard_root'] = path
        SettingsManager(_config_path()).set_last_scan_path(path)
    return JsonResponse({"ok": True})


@superuser_required
def statistics(request):
    from django.db.models import Count
    stats = {
        "books":    Book.objects.count(),
        "authors":  Author.objects.count(),
        "genres":   Genre.objects.count(),
        "series":   Series.objects.count(),
        "catalogs": Catalog.objects.count(),
    }
    try:
        last_scan = Counter.objects.get(name="allbooks").update_time
    except Counter.DoesNotExist:
        last_scan = None
    top_genres = Genre.objects.annotate(cnt=Count("bgenre")).order_by("-cnt")[:5]
    recent_books = Book.objects.order_by("-id").prefetch_related("genres")[:10]
    return render(request, "fb2parser/statistics.html", _ctx(
        "statistics", _("Statistics"),
        stats=stats,
        last_scan=last_scan,
        top_genres=top_genres,
        recent_books=recent_books,
    ))


@superuser_required
def scan(request):
    root = config.SOPDS_ROOT_LIB or ""
    state = scan_job.get()
    return render(request, "fb2parser/scan.html", _ctx("scan", _("Scan into Catalog"), root=root, state=state))


@superuser_required
def scan_start(request):
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    if scan_job.get()["running"]:
        return _render_status(scan_job.get())
    root = request.POST.get("root", config.SOPDS_ROOT_LIB or "").strip()
    if not root or not os.path.isdir(root):
        return HttpResponse(
            '<div id="scan-status"><div class="callout alert">❌ ' + _("Folder not found: %(path)s") % {"path": escape(root)} + '</div></div>'
        )
    # Папка вне библиотеки не может попасть в каталог (пути книг считаются
    # от SOPDS_ROOT_LIB) — раньше такой выбор молча запускал полный скан.
    lib_root = config.SOPDS_ROOT_LIB or ""
    if not _is_within_folder(root, lib_root):
        return HttpResponse(
            '<div id="scan-status"><div class="callout alert">❌ '
            + _("Folder is outside the SOPDS library (%(lib)s): %(path)s")
            % {"lib": escape(lib_root) or _("not set"), "path": escape(root)}
            + '</div></div>'
        )
    if not scan_job.try_start(root=root):
        return _render_status(scan_job.get())

    t = threading.Thread(target=_run_scan_thread, args=(root,), daemon=True)
    t.start()
    return _render_status(scan_job.get())


@superuser_required
def scan_status(request):
    return _render_status(scan_job.get())


def _render_status(state):
    return _render_job("fb2parser/scan_status.html", state)


# ── Сканирование жанровых наборов ────────────────────────────────────────────
# Отдельный от scan_job инструмент: тот сканер каталогизирует книги в БД и
# группирует по одному нормализованному жанру из таксономии Genre; этот читает
# FB2 напрямую из произвольной папки и группирует по ТОЧНОЙ строке из
# <genre>-тегов — так виден полный набор жанров каждого файла и файлы вообще
# без жанра (значение "Не определено"). Портировано из десктопного варианта
# (scan_service.py → fb2parser_core/genre_scan_service.py).
genre_scan_job = JobState("fb2parser:genre_scan", {
    "running": False,
    "done": False,
    "error": None,
    "processed": 0,
    "total": 0,
    "current": "",
    "folder": "",
    "results": {},     # {genre_combo: [rel_path, ...]}
    "errors": [],
    "stopped": False,
    "discovered_codes_count": 0,  # баг №114 — новых кодов дописано в справочник за этот скан
})
genre_scan_stop_flag = JobFlag("fb2parser:genre_scan_stop")


def _genre_scan_folder_key(folder_paths):
    """Каноничный ключ набора папок — для кэша на диске и отображения.

    Баг №78 (docs/quality-roadmap.md): кнопка "Скан" в инструменте
    извлечения жанров должна уметь работать не только с ОДНОЙ папкой из
    текстового поля, но и с несколькими папками, отмеченными на дашборде
    (те же галочки в дереве, что берёт синхронизация) — как для sync,
    набор путей объединяется в
    один прогон, поэтому кэш/состояние адресуются по всему набору целиком.
    """
    return "|".join(sorted(folder_paths))


# ── Отметка «новый» в справочнике кодов ──────────────────────────────────
# Коды, впервые найденные сканом жанров (register_discovered_codes), —
# локальная пометка «ещё не разобран» для таблицы «по кодам» Менеджера
# жанров. Снимается, когда коду назначен жанр или он исключён, либо кнопкой
# «Снять отметки». Хранится рядом с кешем скана (машинно-локально).

def _new_codes_path():
    return os.path.join(os.path.dirname(__file__), "_genre_scan_cache", "new_codes.json")


def _new_codes_load() -> set:
    import json
    try:
        with open(_new_codes_path(), encoding="utf-8") as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def _new_codes_save(codes) -> None:
    import json
    path = _new_codes_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(codes), f, ensure_ascii=False)


def _new_codes_add(codes) -> None:
    codes = {c.strip().lower() for c in codes if c and c.strip()}
    if codes:
        _new_codes_save(_new_codes_load() | codes)


def _new_codes_discard(*codes) -> None:
    current = _new_codes_load()
    left = current - {c.strip().lower() for c in codes if c}
    if left != current:
        _new_codes_save(left)


def _genre_scan_cache_path(folder_key):
    import hashlib
    h = hashlib.md5(folder_key.encode("utf-8", errors="replace")).hexdigest()[:16]
    cache_dir = os.path.join(os.path.dirname(__file__), "_genre_scan_cache")
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, f"genre_scan_{h}.json")


def _genre_scan_cache_save(folder_key, results, errors):
    import json
    try:
        data = {"folder": folder_key, "results": results, "errors": errors}
        with open(_genre_scan_cache_path(folder_key), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        logging.getLogger(__name__).warning("genre scan cache not saved: %s", e)


def _genre_scan_cache_load(folder_key):
    import json
    try:
        p = _genre_scan_cache_path(folder_key)
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("folder") != folder_key:
            return None
        return data["results"], data["errors"]
    except Exception:
        return None


def _run_genre_scan_thread(folder_paths):
    """Тело фонового потока сканирования жанровых наборов по НАБОРУ папок.

    Результаты каждой папки объединяются в один набор — тот же вид отчёта,
    как если бы все файлы лежали в одной папке (баг №78).
    """
    from django import db
    db.connections.close_all()
    try:
        from pathlib import Path

        from fb2parser_core.genre_scan_service import scan_fb2_genres

        from .fb2parser_bridge import _config_path

        folder_key = _genre_scan_folder_key(folder_paths)
        base_total = genre_scan_job.get()["total"]
        merged_results = {}
        merged_errors = []
        total_processed = 0
        stopped = False

        def _on_progress(done, total, pct):
            genre_scan_job.update(processed=total_processed + done, total=base_total)

        for folder in folder_paths:
            if genre_scan_stop_flag.is_set():
                stopped = True
                break
            data = scan_fb2_genres(
                Path(folder), _config_path(),
                on_progress=_on_progress,
                stop_check=genre_scan_stop_flag.is_set,
            )
            # Абсолютные пути, а не относительно СВОЕЙ папки: при
            # многопапочном скане (баг №78) `genre_scan_assign` не может
            # знать, из какой именно папки набора пришёл каждый файл, чтобы
            # восстановить путь — а `state["folder"]` при нескольких папках
            # уже не единственный путь, а их объединённый ключ.
            for combo, rel_paths in data["results"].items():
                abs_paths = [str(Path(folder, rel)) for rel in rel_paths]
                merged_results.setdefault(combo, []).extend(abs_paths)
            merged_errors.extend(data["errors"])
            total_processed += data["processed"]
            if data["stopped"]:
                stopped = True
                break

        _genre_scan_cache_save(folder_key, merged_results, merged_errors)

        # Баг №114: новые (ранее неизвестные) латинские коды сразу
        # дописываются в справочник — не теряются, доступны для разметки
        # в Менеджере жанров. Не должно валить сам скан, если не удалось.
        discovered_codes_count = 0
        try:
            from .fb2parser_bridge import get_genres_manager
            gm = get_genres_manager()
            all_codes = set()
            for combo in merged_results:
                for code in combo.split(','):
                    code = code.strip()
                    if code:
                        all_codes.add(code)
            discovered_codes_count = gm.register_discovered_codes(all_codes) or 0
            _new_codes_add(getattr(gm, "last_discovered", []))
        except Exception as e:
            logging.getLogger(__name__).warning("discovered genre codes not registered: %s", e)

        genre_scan_job.update(
            done=True, running=False, folder=folder_key,
            processed=total_processed, total=base_total,
            results=merged_results, errors=merged_errors,
            stopped=stopped,
            discovered_codes_count=discovered_codes_count,
        )
    except Exception as exc:
        genre_scan_job.update(error=str(exc), running=False)
    finally:
        genre_scan_stop_flag.clear()
        from django import db as _db
        _db.connections.close_all()
        genre_scan_job.finish()


def _resolve_scan_folders(request):
    """Набор папок для скана жанров из запроса (`main_scan_start`).

    Приоритет: отмеченные в дереве папки (POST "paths", JSON-массив, тот
    же формат, что и sync_start) — если хотя бы одна валидна, используются
    они; иначе одиночное поле "root".

    Returns:
        Tuple[List[str], int, Optional[str]]: (папки, число FB2-файлов в
        них, сообщение об ошибке). Если папок не нашлось/не существуют —
        список пуст и есть сообщение.
    """
    import json as _json
    try:
        requested_paths = _json.loads(request.POST.get("paths", "[]"))
    except Exception:
        requested_paths = []
    folder_paths = [p for p in requested_paths if p and os.path.isdir(p)]

    if not folder_paths:
        root = request.POST.get("root", "").strip()
        if not root or not os.path.isdir(root):
            return [], 0, _("Folder not found: %(path)s") % {"path": root}
        folder_paths = [root]

    from pathlib import Path

    from fb2parser_core.fb2_utils import fb2_rglob
    try:
        total = sum(len(fb2_rglob(Path(folder))) for folder in folder_paths)
    except Exception:
        total = 0
    if total == 0:
        shown = ", ".join(folder_paths)
        return [], 0, _("No FB2 files in folder: %(path)s") % {"path": shown}

    return folder_paths, total, None


@superuser_required
def genre_scan_results(request):
    """Вид «По наборам жанров» на главной: жанровые наборы / ошибки / файлы.

    Баг №82: для каждого набора жанров пытаемся предложить корневой жанр
    автоматически (`GenresManager.resolve_combo()` — точные ассоциации +
    грубые правила по семейству кода + приоритетный список). Ничего не
    применяется молча — только подсказка в UI и групповая кнопка
    "Применить предложенное" (см. `genre_scan_assign`).
    """
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path, get_genres_manager

    state = genre_scan_job.get()
    # Состояние задачи живёт в памяти процесса и пропадает при рестарте
    # сервера; результаты последнего скана этого пользователя лежат ещё и на
    # диске (_run_genre_scan_thread) — подхватываем их.
    folder_key = request.session.get("genre_scan_key")
    if not state["done"] and not state["running"] and folder_key:
        cached = _genre_scan_cache_load(folder_key)
        if cached is not None:
            results, errors = cached
            total = sum(len(v) for v in results.values())
            state = genre_scan_job.update(
                done=True, running=False, folder=folder_key,
                results=results, errors=errors,
                processed=total, total=total,
            )
    try:
        gm = get_genres_manager()
        priority_order = SettingsManager(_config_path()).get_genre_priority_order()
    except Exception:
        gm = None
        priority_order = []

    combos = []
    for k, v in state["results"].items():
        suggested, suggested_exact = gm.resolve_combo(k, priority_order) if gm else (None, None)
        combos.append({
            "combo": k, "cnt": len(v),
            "suggested": suggested, "suggested_exact": suggested_exact,
        })
    combos.sort(key=lambda r: r["combo"])

    return render(request, "fb2parser/genre_scan_results.html", {
        "state": state,
        "combos": combos,
        "auto_resolved_count": sum(1 for c in combos if c["suggested"]),
    })


@superuser_required
def genre_scan_files(request):
    """Файлы для выбранного набора жанров (панель Детали)."""
    combo = request.GET.get("combo", "")
    state = genre_scan_job.get()
    files = state["results"].get(combo, [])
    codes = [c.strip() for c in combo.split(",") if c.strip()]
    from django.template.loader import render_to_string
    html = render_to_string("fb2parser/genre_scan_files.html", {"files": files, "combo": combo, "codes": codes})
    return HttpResponse(html)


@superuser_required
def genre_scan_assign(request):
    """Присвоить целевой жанр файлам одного или нескольких найденных наборов
    (combo → genre). POST JSON: {mappings: {combo: genre, ...}}.

    В отличие от assign_genre_multi (папка целиком → один жанр) — здесь
    жанр применяется только к файлам конкретного набора (combo), так что
    один и тот же разножанровый сборник может получить разные целевые жанры
    для разных своих файлов за один вызов (несколько ключей mappings).
    """
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    mappings = data.get("mappings") or {}
    if not mappings:
        return JsonResponse({"error": "mappings required"}, status=400)

    state = genre_scan_job.get()

    from pathlib import Path

    from .fb2parser_bridge import get_genre_assignment_service
    try:
        service = get_genre_assignment_service()
    except Exception as e:
        return JsonResponse({"error": _("Could not load fb2parser: %(error)s") % {"error": e}}, status=500)

    # Баг №82: каждое подтверждённое (авто или вручную) назначение сразу
    # запоминается как точная ассоциация код→корневой жанр — следующий скан
    # (эта же или любая другая папка) разрешит такой код автоматически, без
    # повторного ручного решения.
    #
    # Баг №113: но НЕ безусловно — раньше запоминался КАЖДЫЙ код
    # применённой комбинации, включая коды совсем других произведений,
    # случайно оказавшихся в одном сборнике, и коды-форматы публикации
    # ("compilation" и т.п.), которые вообще не жанровый сигнал. Учим
    # только когда это РЕАЛЬНАЯ коррекция/заполнение пробела — код
    # дискриминирующий (`is_discriminating_code`) И его текущее
    # разрешение расходится с применяемым жанром.
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path, get_genres_manager
    try:
        gm = get_genres_manager()
        priority_order = SettingsManager(_config_path()).get_genre_priority_order()
    except Exception:
        gm = None
        priority_order = []

    results = {}
    applied_combos = []
    # Баг №102: собираем все пары (код, жанр) за весь батч и сохраняем в
    # genres.xml ОДНИМ associate_many() после цикла — раньше gm.associate()
    # вызывался на каждый код каждого комбо, а он сам делает полный
    # load()+save() genres.xml на каждый вызов (до M циклов чтения+
    # перезаписи вместо одного load, N мутаций, одного save).
    # Код → жанры, с которыми он применён в этом батче: код, попавший в
    # наборы с РАЗНЫМИ жанрами, не учим — неясно, какой из них его.
    learned_genres: dict = {}

    for combo, genre in mappings.items():
        genre = (genre or "").strip()
        # Уже абсолютные пути (баг №78/№80 — при скане нескольких папок
        # сразу нет единственной "своей" папки, от которой можно было бы
        # достроить путь по относительному, см. _run_genre_scan_thread).
        abs_paths = state["results"].get(combo, [])
        if not genre or not abs_paths:
            results[combo] = {"success": 0, "failed": len(abs_paths)}
            continue
        per_file = service.assign_genre_to_files(abs_paths, genre)
        success_count = sum(1 for ok in per_file.values() if ok)
        failed_count = len(per_file) - success_count
        results[combo] = {"success": success_count, "failed": failed_count}
        if success_count:
            applied_combos.append(combo)
            if gm is not None:
                for code in combo.split(','):
                    code = code.strip()
                    if not code or not gm.is_discriminating_code(code):
                        continue
                    existing_genre, _exact = gm.resolve_code(code, priority_order)
                    if existing_genre != genre:
                        learned_genres.setdefault(code, set()).add(genre)

    pending_associations = [
        (code, next(iter(genres))) for code, genres in learned_genres.items() if len(genres) == 1
    ]
    if gm is not None and pending_associations:
        gm.associate_many(pending_associations)

    # Раз файлы уже переписаны — старая группировка "combo → файлы" для них
    # больше не соответствует содержимому файлов на диске. Не пытаемся
    # пересчитать новую группу вживую (не знаем итоговый набор жанров без
    # повторного чтения файла) — просто убираем удовлетворённые combo и даём
    # пользователю понять, что для полной картины нужен повторный скан.
    if applied_combos:
        new_results = dict(state["results"])
        for combo in applied_combos:
            new_results.pop(combo, None)
        genre_scan_job.update(results=new_results)

    return JsonResponse({"results": results})


# ── Сжатие FB2 в библиотеке (только library_path, только голые .fb2) ─────────

compress_job = JobState("fb2parser:compress", {
    "running": False,
    "done": False,
    "error": None,
    "processed": 0,
    "total": 0,
    "current": "",
    "compressed": 0,
    "bytes_saved": 0,
    "errors": [],
    "stopped": False,
})
compress_stop_flag = JobFlag("fb2parser:compress_stop")


def _run_compress_thread(library_path):
    from django import db
    db.connections.close_all()
    try:
        from pathlib import Path

        from fb2parser_core.compress_service import compress_library
        from fb2parser_core.sync_lock import SyncBusy, sync_lock

        from .compress_catalogs import catalog_updater
        from .fb2parser_bridge import _sync_lock_path

        def _on_progress(done, total, current):
            compress_job.update(processed=done, total=total, current=current)

        # Баг №159: сжатие меняет пути книг — каталог OPDS и БД библиотеки
        # обновляются на месте (catalog_updater); синхронизация/компиляция в это
        # время не должны переносить и удалять файлы библиотеки.
        try:
            with sync_lock(_sync_lock_path(), "compress", library=library_path):
                update, close = catalog_updater(Path(library_path))
                try:
                    result = compress_library(
                        Path(library_path),
                        progress_callback=_on_progress,
                        stop_check=compress_stop_flag.is_set,
                        on_compressed=update,
                    )
                finally:
                    close()
        except SyncBusy:
            compress_job.update(error=str(_("Synchronization is running right now — try again later.")),
                                running=False)
            return
        compress_job.update(
            done=True, running=False,
            processed=result["processed"], total=result["total"],
            compressed=result["compressed"], bytes_saved=result["bytes_saved"],
            errors=result["errors"], stopped=result["stopped"],
        )
        _journal("library_compressed", compress_job.get(), ok=not result["errors"],
                 totals=activity_totals({k: result[k] for k in ("processed", "compressed", "bytes_saved", "errors")}),
                 stopped=bool(result["stopped"]))
    except Exception as exc:
        compress_job.update(error=str(exc), running=False)
        _journal("library_compressed", compress_job.get(), ok=False, error=str(exc))
    finally:
        compress_stop_flag.clear()
        from django import db as _db
        _db.connections.close_all()
        compress_job.finish()


@superuser_required
def compress(request):
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    library_path = SettingsManager(_config_path()).get_library_path()
    return render(request, "fb2parser/compress.html", _ctx(
        "compress", _("Compress"), library_path=library_path, state=compress_job.get(),
    ))


@superuser_required
def compress_start(request):
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    if compress_job.get()["running"]:
        return _render_compress_status(compress_job.get())

    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    library_path = SettingsManager(_config_path()).get_library_path()
    if not library_path or not os.path.isdir(library_path):
        return HttpResponse(
            '<div id="compress-status"><div class="callout alert">❌ '
            + _("Library folder not found: %(path)s") % {"path": escape(library_path)}
            + '</div></div>'
        )

    compress_stop_flag.clear()
    if not compress_job.try_start(library_path=library_path, started_by=request.user.pk):
        return _render_compress_status(compress_job.get())

    _spawn_compress_process(library_path)
    return _render_compress_status(compress_job.get())


def _spawn_compress_process(library_path):
    """Сжатие — отдельным процессом с низким приоритетом (баг №159): часы
    работы по всей библиотеке не должны ни грузить сервер, ни погибать вместе
    с рабочим процессом gunicorn (таймаут, перезапуск службы) — как
    синхронизация (баг №144). Без общего кэша (LocMemCache) — потоком."""
    import subprocess
    import sys
    from pathlib import Path

    from django.conf import settings as dj_settings

    if not _cache_shared_between_processes():
        threading.Thread(target=_run_compress_thread, args=(library_path,), daemon=True).start()
        return
    base = Path(dj_settings.BASE_DIR)
    cmd = [sys.executable, str(base / "manage.py"), "fb2parser_compress"]
    kwargs = {"cwd": str(base), "stdin": subprocess.DEVNULL,
              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "posix":
        kwargs["start_new_session"] = True
        cmd = _low_priority_cmd(cmd)
    log_dir = base / "log"
    if log_dir.is_dir():
        kwargs["stderr"] = open(log_dir / "compress-job.log", "ab")  # noqa: SIM115 — передаётся процессу
    proc = subprocess.Popen(cmd, **kwargs)
    if kwargs["stderr"] is not subprocess.DEVNULL:
        kwargs["stderr"].close()
    compress_job.update(pid=proc.pid)
    threading.Thread(target=proc.wait, daemon=True).start()


def _low_priority_cmd(cmd, have_ionice=None):
    """Команда с наименьшим приоритетом процессора (nice 19) и диска (ionice
    idle — диск получает, только когда он больше никому не нужен)."""
    if have_ionice is None:
        import shutil
        have_ionice = bool(shutil.which("ionice"))
    return ["nice", "-n", "19"] + (["ionice", "-c3"] if have_ionice else []) + list(cmd)


def _reap_dead_compress_job():
    """Состояние «идёт», а процесса сжатия нет — снять «идёт»."""
    from fb2parser_core.sync_lock import _pid_alive

    state = compress_job.get()
    pid = state.get("pid")
    if state.get("running") and isinstance(pid, int) and not _pid_alive(pid):
        compress_job.update(running=False, error=str(_(
            "The compression process ended unexpectedly. Files already compressed stay compressed.")))
        compress_job.finish()


@superuser_required
@require_http_methods(["POST"])
def compress_stop(request):
    compress_stop_flag.set()
    return _render_compress_status(compress_job.get())


@superuser_required
def compress_status(request):
    _reap_dead_compress_job()
    return _render_compress_status(compress_job.get())


def _render_compress_status(state):
    return _render_job("fb2parser/compress_status.html", state)


# ── Браузер папок ────────────────────────────────────────────────────────────

@superuser_required
def browse_folders(request):
    """Возвращает HTML-список подпапок (и опционально файлов) для picker."""
    path = request.GET.get("path", "").strip()
    target_input = request.GET.get("target", "")
    # target — id поля ввода; он подставляется в onclick="…('{{ target }}')",
    # где HTML-экранирование не защищает JS-строку, поэтому только id-символы.
    if not re.fullmatch(r"[A-Za-z0-9_-]*", target_input):
        return HttpResponse(status=400)
    show_files = request.GET.get("show_files", "")       # непустое → показывать файлы
    ext_filter  = request.GET.get("ext", "").lower()     # ".csv" → только .csv файлы

    entries = []
    error = None
    parent = None

    # Поле может хранить путь к файлу (например genres_file_path) — открываем
    # его содержащую папку, а не пытаемся os.listdir() сам файл.
    if path and os.path.isfile(path):
        path = os.path.dirname(path.rstrip("/\\")) or path

    if not path:
        import string
        if os.name == "nt":
            drives = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
            entries = [{"name": d, "path": d, "is_drive": True, "is_file": False} for d in drives]
        else:
            path = "/"

    if path:
        try:
            parent = str(os.path.dirname(path.rstrip("/\\")) or path)
            if parent == path.rstrip("/\\"):
                parent = None
            entries = []
            for name in sorted(os.listdir(path), key=str.lower):
                full = os.path.join(path, name)
                if os.path.isdir(full):
                    entries.append({"name": name, "path": full, "is_drive": False, "is_file": False})
                elif show_files:
                    if not ext_filter or name.lower().endswith(ext_filter):
                        entries.append({"name": name, "path": full, "is_drive": False, "is_file": True})
        except PermissionError:
            error = "Нет доступа к папке"
        except Exception as e:
            error = str(e)

    from django.template.loader import render_to_string
    html = render_to_string("fb2parser/folder_browser.html", {
        "path": path,
        "parent": parent,
        "entries": entries,
        "target": target_input,
        "error": error,
        "show_files": show_files,
        "ext_filter": ext_filter,
    })
    return HttpResponse(html)


# ── Дерево папок (главная страница) ──────────────────────────────────────────

@superuser_required
def folder_tree(request):
    """Возвращает один уровень дерева папок (ленивая загрузка)."""
    import hashlib
    path = request.GET.get("path", "").strip()
    if not path or not os.path.isdir(path):
        return HttpResponse(
            "<div style='padding:1.5rem; color:#7f8c8d; text-align:center;'>" + _("Choose a folder to show its structure") + "</div>"
        )
    try:
        names = sorted(os.listdir(path), key=str.lower)
    except PermissionError:
        return HttpResponse("<div style='padding:0.5rem 1rem; color:#c0392b; font-size:0.83rem;'>⚠ " + _("No access to the folder") + "</div>")
    except Exception as e:
        return HttpResponse(f"<div style='padding:0.5rem 1rem; color:#c0392b; font-size:0.83rem;'>⚠ {escape(str(e))}</div>")

    # Раньше здесь для КАЖДОЙ подпапки делался ещё один listdir (узнать,
    # показывать ли стрелку "развернуть" и не пустая ли папка целиком) — на
    # сетевой шаре (SMB) это лишний round trip на каждую запись, и на паре
    # сотен папок последовательно (а параллельно в потоках — тоже не сильно
    # быстрее, упирается в сам SMB-сервер) складывается в десятки секунд ради
    # одного уровня дерева. Дерево и так ленивое (folder_tree грузит один
    # уровень по клику) — просто считаем каждую папку потенциально
    # разворачиваемой и не скрываем "пустые": разворачивание пустой папки
    # покажет "No folders with FB2 files" вместо того, чтобы вообще не
    # показывать стрелку — сильно дешевле для реального размера библиотек.
    entries = []
    for name in names:
        full = os.path.join(path, name)
        if not os.path.isdir(full):
            continue
        node_id = "n" + hashlib.md5(full.encode("utf-8", errors="replace")).hexdigest()[:12]
        entries.append({
            "path": full,
            "name": name,
            "has_subdirs": True,
            "node_id": node_id,
        })

    from django.template.loader import render_to_string
    html = render_to_string("fb2parser/folder_tree.html", {"folders": entries})
    return HttpResponse(html)


@superuser_required
@require_http_methods(["POST"])
def server_restart(request):
    """Touch manage.py to trigger Django dev server autoreload; under
    gunicorn, actually restart the systemd unit via a narrowly-scoped
    passwordless sudo rule.

    В продакшене (gunicorn, sopds.settings.gunicorn: reload=False)
    касание manage.py ничего не делает — gunicorn-воркеры не следят за
    изменениями файлов. Раньше это тихо игнорировалось и ответ ВСЕГДА
    рапортовал успех перезапуска (баг №90) — определяем реальный сервер
    по SERVER_SOFTWARE и не обещаем то, что физически не выполняем.

    /etc/sudoers.d/sopds-modern-restart даёт www-data ТОЛЬКО одну точную
    команду без аргументов (NOPASSWD: /usr/bin/systemctl restart
    sopds-modern) — не общий sudo, только этот один системный юнит.
    Сам себя вызывающий процесс не может дождаться результата команды,
    которая его же и убивает — поэтому, как и в dev-ветке ниже, команда
    запускается из фонового потока ПОСЛЕ того, как ответ уже отправлен
    браузеру, а не до.
    """
    from sopds_web_backend import activity
    activity.record(request, "server_restarted")
    if "gunicorn" in request.META.get("SERVER_SOFTWARE", "").lower():
        import subprocess
        import threading
        import time

        def _restart_service():
            time.sleep(0.3)
            subprocess.run(
                ["sudo", "-n", "systemctl", "restart", "sopds-modern"],
                check=False,
            )

        threading.Thread(target=_restart_service, daemon=True).start()
        return HttpResponse(
            '<script>setTimeout(function(){location.reload();},5000);</script>'
            '<span style="color:#27ae60">⟳ ' + _("Restarting sopds-modern...") + '</span>',
            content_type="text/html; charset=utf-8",
        )
    import pathlib
    import threading
    import time
    manage_py = pathlib.Path(__file__).parent.parent / "manage.py"
    def _touch():
        time.sleep(0.3)
        manage_py.touch()
    threading.Thread(target=_touch, daemon=True).start()
    return HttpResponse(
        '<script>setTimeout(function(){location.reload();},2500);</script>'
        '<span style="color:#27ae60">⟳ ' + _("Reloading...") + '</span>',
        content_type="text/html; charset=utf-8",
    )


@superuser_required
def folder_count(request):
    """Рекурсивный подсчёт FB2 в папке — вызывается асинхронно после рендера узла.

    Баг №91: раньше без декоратора авторизации — любой неавторизованный
    мог обходить произвольные папки на диске и вызывать неограниченные
    рекурсивные os.walk() (в т.ч. по медленным сетевым шарам).
    """
    path = request.GET.get("path", "").strip()
    if not path or not os.path.isdir(path):
        return HttpResponse("")
    count = 0
    try:
        for _, _, files in os.walk(path):
            count += sum(1 for f in files if f.lower().endswith(".fb2"))
    except Exception:
        pass
    if count == 0:
        return HttpResponse("")
    return HttpResponse(
        f'<span class="ftree-count">{count} fb2</span>',
        content_type="text/html; charset=utf-8",
    )


@superuser_required
def genre_names(request):
    """Список всех имён жанров для picker-а (HTML-частичка).

    ?cb=<jsFuncName> — имя глобальной JS-функции, вызываемой при клике на
    жанр (по умолчанию "gpSelectGenre", как раньше). Нужно, когда на одной
    странице сразу несколько независимых picker'ов (баг №80 — свой picker
    для множественного выбора наборов жанров на Home, сосуществующий с уже
    имеющимся picker'ом дерева папок — оба на dashboard.html, общая JS-
    область видимости, разные имена функций не пересекаются).
    """
    from django.template.loader import render_to_string

    from .fb2parser_bridge import get_genres_manager
    callback = request.GET.get("cb", "gpSelectGenre")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", callback):
        callback = "gpSelectGenre"
    try:
        gm = get_genres_manager()
        names = []
        def _collect(nodes):
            for n in nodes:
                names.append(n.name)
                _collect(n.children)
        _collect(gm.root_nodes)
        names.sort()
        error = None
    except Exception as e:
        names = []
        error = str(e)
    html = render_to_string("fb2parser/genre_picker_list.html", {"names": names, "error": error, "callback": callback})
    return HttpResponse(html)


# ── Присвоение жанра папке(ам) ───────────────────────────────────────────────
# Раньше выполнялось СИНХРОННО внутри самого HTTP-запроса — на больших папках
# (десятки файлов по несколько десятков МБ каждый, реальный случай —
# "Книжная полка Дозора": 2458 файлов / 14.6 ГБ) операция не укладывалась в
# таймаут воркера gunicorn (WEB_TIMEOUT, 120с — см. sopds/settings/gunicorn.py),
# воркер убивался посреди работы, а с точки зрения браузера это выглядело как
# зависание навечно без какой-либо обратной связи. Теперь — фоновый поток с
# прогрессом на уровне файлов (не папок), тот же JobState-паттерн, что и у
# genre_scan_job выше.
genre_assign_job = JobState("fb2parser:genre_assign", {
    "running": False,
    "done": False,
    "error": None,
    "processed": 0,
    "total": 0,
    "current": "",
    "results": [],   # [{path, success, count?, conflicts?, error?}, ...]
})


def _run_assign_genre_thread(genre, paths):
    from django import db
    db.connections.close_all()
    try:
        from pathlib import Path

        from fb2parser_core.fb2_utils import fb2_rglob

        from .fb2parser_bridge import _config_path, get_genre_assignment_service
        from .genre_conflict_check import check_genre_conflicts

        base_total = genre_assign_job.get()["total"]
        service = get_genre_assignment_service()
        results = []
        base = 0

        for path in paths:
            if not os.path.isdir(path):
                results.append({"path": path, "success": False, "error": _("Folder not found")})
                genre_assign_job.update(results=list(results))
                continue

            folder_total = len(fb2_rglob(Path(path)))
            try:
                # Сигнальная (не блокирующая) проверка ДО перезаписи: если у автора
                # файла уже есть заметная история в каталоге SOPDS целиком в другом
                # жанре — предупреждаем, но всё равно применяем присвоение, решение
                # за пользователем (см. обсуждение — жёсткий блок даёт много ложных
                # срабатываний для авторов, реально пишущих в нескольких жанрах).
                conflicts = []
                try:
                    conflicts = check_genre_conflicts(path, genre, _config_path())
                except Exception as e:
                    logging.getLogger(__name__).warning("genre conflict check failed for %s: %s", path, e)

                def _on_progress(idx, _total, filename, _base=base):
                    genre_assign_job.update(processed=_base + idx, current=filename)

                count = service.assign_genre_to_folder(path, genre, progress_callback=_on_progress)
                if count > 0:
                    result = {"path": path, "success": True, "count": count}
                    if conflicts:
                        result["conflicts"] = conflicts
                    results.append(result)
                else:
                    results.append({"path": path, "success": False, "count": 0,
                                     "error": _("No FB2 files found or none changed")})
            except Exception as e:
                results.append({"path": path, "success": False, "error": str(e)})

            base += folder_total
            genre_assign_job.update(results=list(results), processed=base)

        genre_assign_job.update(done=True, running=False, processed=base_total, current="")
        _journal("genre_assigned", genre_assign_job.get(), ok=all(r.get("success") for r in results), genre=genre,
                 totals=activity_totals({"folders": len(paths),
                                         "files": sum(r.get("count") or 0 for r in results),
                                         "failed_folders": sum(1 for r in results if not r.get("success"))}))
    except Exception as exc:
        genre_assign_job.update(error=str(exc), running=False)
        _journal("genre_assigned", genre_assign_job.get(), ok=False, genre=genre, error=str(exc))
    finally:
        from django import db as _db
        _db.connections.close_all()
        genre_assign_job.finish()


@superuser_required
def assign_genre_multi(request):
    """Запустить фоновое присвоение жанра нескольким папкам сразу.
    POST JSON: {genre, paths:[...]} → {started: true}. Прогресс и итоговые
    результаты — через assign_genre_multi_status (см. _run_assign_genre_thread).
    """
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json

    from django.http import JsonResponse
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    genre = data.get("genre", "").strip()
    paths = data.get("paths", [])
    if not genre or not paths:
        return JsonResponse({"error": "genre and paths required"}, status=400)

    if genre_assign_job.get()["running"]:
        return JsonResponse({"error": _("Genre assignment is already running")}, status=409)

    from pathlib import Path

    from fb2parser_core.fb2_utils import fb2_rglob
    total = sum(len(fb2_rglob(Path(p))) for p in paths if os.path.isdir(p))

    if not genre_assign_job.try_start(total=total, results=[], started_by=request.user.pk):
        return JsonResponse({"error": _("Genre assignment is already running")}, status=409)

    t = threading.Thread(target=_run_assign_genre_thread, args=(genre, paths), daemon=True)
    t.start()
    return JsonResponse({"started": True})


@superuser_required
def assign_genre_multi_status(request):
    from django.http import JsonResponse
    return JsonResponse(genre_assign_job.get())


@superuser_required
def main_scan_start(request):
    """Запускает извлечение жанров (`genre_scan_service.scan_fb2_genres`)
    для папок, отмеченных в дереве на главной. Результаты показывает вид
    «По наборам жанров» (`genre_scan_results`).

    Баг №79: раньше эта кнопка прогоняла OPDS-каталожный скан
    (`opdsScanner.scan_all()`) вне зависимости от отмеченных папок.
    OPDS-каталогизация для читалок — отдельная кнопка "Scan" в самом SOPDS
    Modern (`sopds_web_backend.views.sopds_scan_start`).
    """
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    if genre_scan_job.get()["running"]:
        return _render_main_status(genre_scan_job.get())

    folder_paths, total, error = _resolve_scan_folders(request)
    if error:
        return HttpResponse(f'<span style="color:#c0392b;">❌ {escape(error)}</span>')

    genre_scan_stop_flag.clear()
    folder_key = _genre_scan_folder_key(folder_paths)
    if not genre_scan_job.try_start(folder=folder_key, total=total):
        return _render_main_status(genre_scan_job.get())
    # Ключ результатов на диске — чтобы genre_scan_results восстановил их
    # после рестарта сервера.
    request.session["genre_scan_key"] = folder_key
    t = threading.Thread(target=_run_genre_scan_thread, args=(folder_paths,), daemon=True)
    t.start()
    return _render_main_status(genre_scan_job.get())


@superuser_required
@require_http_methods(["POST"])
def main_scan_stop(request):
    genre_scan_stop_flag.set()
    return _render_main_status(genre_scan_job.get())


@superuser_required
def main_scan_status(request):
    return _render_main_status(genre_scan_job.get())


def _render_main_status(state):
    return _render_job("fb2parser/main_scan_statusbar.html", state)


@superuser_required
def archive(request):
    return render(request, "fb2parser/archive.html", _ctx("archive", _("Archive")))


@superuser_required
def database(request):
    return render(request, "fb2parser/database.html", _ctx("database", _("Database")))


# ── Жанры ────────────────────────────────────────────────────────────────────

def _genre_tree_to_list(nodes, depth=0, parent_name=None):
    """Рекурсивно сериализует дерево жанров в плоский список для шаблона.

    parent_name/is_first/is_last нужны кнопкам редактирования иерархии
    (вверх/вниз/сделать дочерним/поднять на уровень), чтобы шаблон мог
    решить, какие кнопки активны, не обращаясь к дереву напрямую.
    """
    result = []
    total = len(nodes)
    for i, node in enumerate(nodes):
        result.append({
            "name": node.name,
            "depth": depth,
            "assigned": sorted(node.assigned),
            "patterns": list(node.patterns),
            "has_children": bool(node.children),
            "parent": parent_name,
            "is_first": i == 0,
            "is_last": i == total - 1,
        })
        result.extend(_genre_tree_to_list(node.children, depth + 1, node.name))
    return result


@superuser_required
def genres(request):
    from .fb2parser_bridge import get_genres_manager
    error = None
    genre_list = []
    genre_names_sorted = []
    sections = []
    excluded_codes = []
    reference_codes = []
    try:
        gm = get_genres_manager()
        genre_list = _genre_tree_to_list(gm.root_nodes)
        # Дерево слева отражает иерархию (порядок задаёт пользователь через
        # move/indent/outdent) — а вот выпадающие списки жанра в справочнике
        # должны быть предсказуемо алфавитными, без привязки к структуре
        # дерева, и не подлежат ручной перестановке пользователем.
        genre_names_sorted = sorted(g["name"] for g in genre_list)
        sections = gm.list_sections()
        excluded_codes = sorted(gm.get_excluded_codes())
        reference_codes = gm.list_reference_codes()
        # «Новый» — впервые найден сканом жанров и ещё не разобран; «без жанра» —
        # ни к чему не ведёт и не исключён. Такие строки — первыми.
        new_codes = _new_codes_load()
        excluded = set(gm.get_excluded_codes())
        for c in reference_codes:
            c["is_new"] = c["code"] in new_codes
            c["no_genre"] = not c["genre"] and c["code"] not in excluded
        reference_codes.sort(key=lambda c: (not c["is_new"], not c["no_genre"], c["code"]))
    except Exception as e:
        error = str(e)
    return render(request, "fb2parser/genres.html", _ctx(
        "genres", _("Genre Reference"),
        genre_list=genre_list,
        genre_names_sorted=genre_names_sorted,
        sections=sections,
        excluded_codes=excluded_codes,
        reference_codes=reference_codes,
        multi_linked_count=sum(1 for c in reference_codes if len(c["exact_genres"]) > 1),
        new_codes_count=sum(1 for c in reference_codes if c.get("is_new")),
        no_genre_count=sum(1 for c in reference_codes if c.get("no_genre")),
        error=error,
    ))


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_add(request):
    from .fb2parser_bridge import get_genres_manager
    name = request.POST.get("name", "").strip()
    parent = request.POST.get("parent", "").strip() or None
    gm = get_genres_manager()
    ok = gm.add_node(name, parent)
    return JsonResponse({"ok": ok})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_rename(request):
    from .fb2parser_bridge import get_genres_manager
    old_name = request.POST.get("name", "").strip()
    new_name = request.POST.get("new_name", "").strip()
    gm = get_genres_manager()
    ok = gm.rename_node(old_name, new_name)
    return JsonResponse({"ok": ok})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_delete(request):
    from .fb2parser_bridge import get_genres_manager
    name = request.POST.get("name", "").strip()
    gm = get_genres_manager()
    ok = gm.delete_node(name)
    return JsonResponse({"ok": ok})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_move(request):
    from .fb2parser_bridge import get_genres_manager
    name = request.POST.get("name", "").strip()
    direction = request.POST.get("direction", "").strip()
    gm = get_genres_manager()
    ok = gm.move_node(name, direction)
    return JsonResponse({"ok": ok})


# ── Менеджер жанров: интерактивная работа со справочником и ассоциациями
#    (баг №113) ────────────────────────────────────────────────────────────────

@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_associate_add(request):
    from .fb2parser_bridge import get_genres_manager
    name = request.POST.get("name", "").strip()
    code = request.POST.get("code", "").strip()
    if not name or not code:
        return JsonResponse({"ok": False})
    gm = get_genres_manager()
    gm.associate(code, name)
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_associate_remove(request):
    from .fb2parser_bridge import get_genres_manager
    name = request.POST.get("name", "").strip()
    code = request.POST.get("code", "").strip()
    gm = get_genres_manager()
    gm.remove_association(code, name)
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_pattern_add(request):
    from .fb2parser_bridge import get_genres_manager
    name = request.POST.get("name", "").strip()
    pattern = request.POST.get("pattern", "").strip()
    if not name or not pattern:
        return JsonResponse({"ok": False})
    gm = get_genres_manager()
    gm.associate_pattern(pattern, name)
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_pattern_remove(request):
    from .fb2parser_bridge import get_genres_manager
    name = request.POST.get("name", "").strip()
    pattern = request.POST.get("pattern", "").strip()
    gm = get_genres_manager()
    gm.remove_pattern_association(pattern, name)
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_section_map_set(request):
    from .fb2parser_bridge import get_genres_manager
    section = request.POST.get("section", "").strip()
    genre_name = request.POST.get("genre", "").strip()
    if not section:
        return JsonResponse({"ok": False})
    gm = get_genres_manager()
    gm.set_section_mapping(section, genre_name)
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_code_assign_set(request):
    from .fb2parser_bridge import get_genres_manager
    code = request.POST.get("code", "").strip()
    genre_name = request.POST.get("genre", "").strip()
    if not code:
        return JsonResponse({"ok": False})
    gm = get_genres_manager()
    gm.set_code_association(code, genre_name)
    if genre_name:
        _new_codes_discard(code)  # разобран — больше не «новый»
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_excluded_code_add(request):
    from .fb2parser_bridge import get_genres_manager
    code = request.POST.get("code", "").strip()
    if not code:
        return JsonResponse({"ok": False})
    gm = get_genres_manager()
    gm.add_excluded_code(code)
    _new_codes_discard(code)
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_new_codes_clear(request):
    """Снять отметку «новый» со всех кодов — просмотрены, решено оставить как есть."""
    from django.http import JsonResponse
    _new_codes_save(set())
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_excluded_code_remove(request):
    from .fb2parser_bridge import get_genres_manager
    code = request.POST.get("code", "").strip()
    gm = get_genres_manager()
    gm.remove_excluded_code(code)
    return JsonResponse({"ok": True})


@superuser_required
@require_http_methods(["POST"])
@_journal_genres
def genres_clear_assigned(request):
    from .fb2parser_bridge import get_genres_manager
    gm = get_genres_manager()
    gm.clear_all_assigned()
    return JsonResponse({"ok": True})


# ── Нормализация ──────────────────────────────────────────────────────────────

norm_job = JobState("fb2parser:normalize", {
    "running": False, "done": False, "error": None,
    "processed": 0, "total": 0, "log": [],
    "records": [], "records_total": 0,
    "current_file": "", "folder": "",
})
norm_stop_flag = JobFlag("fb2parser:normalize:stop")


@superuser_required
def normalize_setup(request):
    """Сохраняет выбранные папки в сессии и возвращает URL для редиректа."""
    import json as _json
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    data = _json.loads(request.body)
    folder = data.get("folder", "")
    filter_paths = data.get("filter_paths", [])
    mode = data.get("mode", "normalize")

    rel_subfolders = []
    for p in filter_paths:
        try:
            rel = os.path.relpath(str(p), str(folder))
            if not rel.startswith(".."):
                rel_subfolders.append(rel)
        except ValueError:
            pass

    request.session["norm_filter_subfolders"] = rel_subfolders
    request.session["norm_filter_folder"] = folder
    request.session["norm_mode"] = mode

    from django.urls import reverse
    return JsonResponse({"redirect": reverse("fb2parser:normalize")})


@superuser_required
def normalize_clear_filter(request):
    """Явно снять фильтр подпапок (кнопка "✕ Clear filter" на странице нормализации)."""
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    request.session.pop("norm_filter_subfolders", None)
    request.session.pop("norm_filter_folder", None)
    return HttpResponse("ok")


@superuser_required
def normalize(request):
    import json as _json

    from opds_catalog.sopds_config import sopds_cfg as cfg

    from .fb2parser_bridge import get_normalization_settings

    # .get(), не .pop(): страница нормализации может перерисоваться (обычный
    # F5, переход по меню и обратно) до того, как пользователь нажал "Create
    # CSV" — .pop() снимал фильтр с первого же такого рендера, скрытое поле
    # тихо становилось "[]", и следующий запуск обрабатывал уже всю папку
    # вместо выбранных подпапок. Теперь фильтр переживает обычные перерисовки
    # и снимается только явно — см. normalize_clear_filter().
    filter_subfolders = request.session.get("norm_filter_subfolders", None)
    filter_folder = request.session.get("norm_filter_folder", None)
    norm_mode = request.session.pop("norm_mode", "normalize")
    last_path = get_normalization_settings().get_last_normalize_path()

    state = norm_job.get()
    # Если в общем кэше пусто (первый запрос после деплоя/рестарта memcached)
    # — пробуем восстановить с диска
    if not state["records"] and not state["running"]:
        folder = state.get("folder") or filter_folder or last_path or cfg.SOPDS_ROOT_LIB or ""
        if folder:
            _norm_restore_from_cache(folder)
            state = norm_job.get()
    root = filter_folder or state.get("folder") or last_path or cfg.SOPDS_ROOT_LIB or ""
    return render(request, "fb2parser/normalize.html", _ctx(
        "normalize", _("Normalization"),
        root=root,
        state=state,
        filter_subfolders=filter_subfolders,
        filter_subfolders_json=_json.dumps(filter_subfolders or []),
        norm_mode=norm_mode,
    ))


def _norm_cache_path(folder_path):
    import hashlib
    h = hashlib.md5(folder_path.encode("utf-8", errors="replace")).hexdigest()[:16]
    cache_dir = os.path.join(os.path.dirname(__file__), "_norm_cache")
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, f"norm_{h}.json")


def _norm_cache_save(folder_path, records):
    import json
    try:
        data = {"folder": folder_path, "ts": time.time(), "records": records}
        with open(_norm_cache_path(folder_path), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        logging.getLogger(__name__).warning("normalization cache not saved: %s", e)


def _norm_cache_load(folder_path, max_age_hours=24):
    import json
    try:
        p = _norm_cache_path(folder_path)
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        age_h = (time.time() - data.get("ts", 0)) / 3600
        if age_h > max_age_hours:
            return None
        if data.get("folder") != folder_path:
            return None
        return data["records"]
    except Exception:
        return None


def _norm_restore_from_cache(folder_path):
    """Загружает кэш в norm_job если он есть и актуален. Возвращает True при успехе."""
    records = _norm_cache_load(folder_path)
    if records is None:
        return False
    norm_job.update(
        done=True, running=False, error=None,
        processed=len(records), total=len(records),
        records=records, records_total=len(records),
        folder=folder_path, current_file="",
    )
    return True


def _bookrecord_to_norm_dict(r) -> dict:
    """Сериализовать BookRecord в plain dict для JSON-кэша norm_job
    (переживает перезапуск сервера — см. `_norm_cache_save`).

    Явный whitelist полей: любое новое поле BookRecord (напр.
    `series_display_root` — баг №109, продолжение) молча выпадало бы
    из кэша, не будучи здесь перечислено, и `compiler_scan()` (через
    `_rec_to_ns`) никогда бы его не увидело — хотя `regen_csv.py` сам
    поле давно заполняет корректно. Реальный случай: пользователь видел
    старую компиляцию без организационного корня даже после фикса и
    перезапуска сервера — причина была здесь, не в стейле сервера.
    """
    return {
        "file_path":        getattr(r, "file_path", ""),
        "metadata_authors": getattr(r, "metadata_authors", ""),
        "proposed_author":  getattr(r, "proposed_author", ""),
        "author_source":    getattr(r, "author_source", ""),
        "metadata_series":  getattr(r, "metadata_series", ""),
        "proposed_series":  getattr(r, "proposed_series", ""),
        "series_number":    getattr(r, "series_number", ""),
        "series_number_source": getattr(r, "series_number_source", ""),
        "series_source":    getattr(r, "series_source", ""),
        "book_title":       getattr(r, "file_title", ""),
        "metadata_genre":   getattr(r, "metadata_genre", ""),
        "series_display_root": getattr(r, "series_display_root", ""),
    }


def _run_normalize_thread(folder_path, filter_subfolders=None):
    from django import db
    db.connections.close_all()
    try:
        from fb2parser_core import regen_csv

        from .fb2parser_bridge import _config_path, _csv_dir, get_normalization_settings
        config_path = _config_path()
        service = regen_csv.RegenCSVService(config_path)

        # regen_csv.generate_csv() only writes an actual .csv file to disk when
        # given an explicit output_csv_path — otherwise it silently skips saving,
        # regardless of the "generate_csv" checkbox in Settings. Honor it here.
        output_csv_path = None
        sm = get_normalization_settings()
        if sm.get_generate_csv():
            csv_dir = sm.get_normalizer_folder() or _csv_dir()
            os.makedirs(csv_dir, exist_ok=True)
            safe_name = re.sub(r'[^\w-]+', '_', os.path.basename(folder_path.rstrip('/\\')) or 'root')
            output_csv_path = os.path.join(csv_dir, f"regen_{safe_name}.csv")

        def _progress(current, total, status=""):
            if norm_stop_flag.is_set():
                raise InterruptedError("Остановлено пользователем")
            fields = {"processed": current, "total": max(total, 1)}
            if status:
                log = norm_job["log"]
                log.append(str(status))
                fields["current_file"] = str(status)[:120]
                fields["log"] = log[-200:]
            norm_job.update(**fields)

        filter_paths = None
        if filter_subfolders:
            from pathlib import Path as _Path
            filter_paths = [str((_Path(folder_path) / sub).resolve()) for sub in filter_subfolders]

        records = service.generate_csv(
            folder_path, output_csv_path=output_csv_path,
            progress_callback=_progress, filter_paths=filter_paths,
        ) or []

        recs_dicts = [_bookrecord_to_norm_dict(r) for r in records]

        norm_job.update(
            done=True, running=False,
            processed=len(recs_dicts), total=len(recs_dicts),
            records=recs_dicts, records_total=len(recs_dicts),
            csv_path=str(output_csv_path) if output_csv_path else "",
        )
        # Сохраняем кэш на диск — переживёт перезапуск сервера/memcached
        _norm_cache_save(folder_path, recs_dicts)
    except Exception as exc:
        import traceback
        tb = traceback.format_exc()
        log = norm_job["log"]
        log.append(tb)
        norm_job.update(error=str(exc), running=False, log=log)
    finally:
        from django import db as _db
        _db.connections.close_all()
        norm_job.finish()


@superuser_required
def normalize_start(request):
    import json as _json
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    folder = request.POST.get("folder", "").strip()
    filter_subfolders_str = request.POST.get("filter_subfolders", "").strip()
    filter_subfolders = []
    if filter_subfolders_str:
        try:
            filter_subfolders = _json.loads(filter_subfolders_str)
        except Exception:
            pass
    if not folder or not os.path.isdir(folder):
        return HttpResponse('<div id="norm-status"><div class="callout alert">❌ ' + _("Folder not found: %(path)s") % {"path": escape(folder)} + '</div></div>')
    from .fb2parser_bridge import get_normalization_settings
    get_normalization_settings().set_last_normalize_path(folder)
    norm_stop_flag.clear()
    if not norm_job.try_start(
        folder=folder,
        filter_subfolders=filter_subfolders,
        records=[], records_total=0, current_file="", log=[],
    ):
        return _render_norm_status(norm_job.get())
    threading.Thread(target=_run_normalize_thread, args=(folder, filter_subfolders), daemon=True).start()
    return _render_norm_status(norm_job.get())


@superuser_required
@require_http_methods(["POST"])
def normalize_stop(request):
    """Прервать текущий фоновый проход нормализации (см. norm_stop_flag —
    проверяется в _progress() внутри _run_normalize_thread, как sync_stop_flag
    в синхронизации)."""
    norm_stop_flag.set()
    return _render_norm_status(norm_job.get())


@superuser_required
@require_http_methods(["POST"])
def normalize_set_root(request):
    """Сохранить путь, введённый в поле "Папка для Input", не дожидаясь запуска нормализации."""
    from django.http import JsonResponse

    from .fb2parser_bridge import get_normalization_settings
    path = request.POST.get("path", "").strip()
    if path and os.path.isdir(path):
        get_normalization_settings().set_last_normalize_path(path)
    return JsonResponse({"ok": True})


@superuser_required
def normalize_status(request):
    return _render_norm_status(norm_job.get())


def _render_norm_status(state):
    return _render_job("fb2parser/normalize_bar.html", state)


def _with_umbrella_cycle_numbers(page, all_records):
    """Строки таблицы нормализации с номером подцикла «зонтика» (баг №155).

    В CSV его нет (`proposed_series` — «Корень\\Подцикл», ключ группировки
    и путь в библиотеке), его показывает компиляция («Сумеречные охотники 1.
    Адские механизмы»). Здесь — тот же расчёт по именам файлов
    (`evidence.umbrella_cycle_number`) для серии автора, все тома которой
    пронумерованы как тома подцикла; строке добавляются `series_root`,
    `series_sub`, `cycle_n` — только для отображения."""
    from collections import defaultdict

    from fb2parser_core.evidence import UMBRELLA_ARC_SN_SOURCE, umbrella_cycle_number

    def key(r):
        return (r.get("proposed_author") or "", r.get("proposed_series") or "")

    groups = defaultdict(list)
    for r in all_records:
        if "\\" in key(r)[1]:
            groups[key(r)].append(r)
    cycles = {}
    for (author, series), rows in groups.items():
        if all(r.get("series_number_source") == UMBRELLA_ARC_SN_SOURCE for r in rows):
            names = (re.split(r"[\\/]", r.get("file_path") or "")[-1] for r in rows)
            n = umbrella_cycle_number(names, series.split("\\", 1)[0])
            if n is not None:
                cycles[(author, series)] = n
    out = []
    for r in page:
        n = cycles.get(key(r))
        root, _sep, sub = key(r)[1].partition("\\")
        if n is None or re.match(r"^\d+\.\s", sub.strip()):
            out.append(r)
        else:
            out.append(dict(r, series_root=root, series_sub=sub, cycle_n=n))
    return out


@superuser_required
def normalize_table(request):
    """Возвращает HTML-строки таблицы нормализации (постранично)."""
    offset = int(request.GET.get("offset", 0))
    limit = 1000
    q = request.GET.get("q", "").strip().lower()
    _state = norm_job.get()
    records = list(_state["records"])
    total_all = _state["records_total"]
    if q:
        records = [r for r in records if any(q in str(v).lower() for v in r.values())]
    total = len(records)
    page = _with_umbrella_cycle_numbers(records[offset:offset + limit], _state["records"])
    has_more = (offset + limit) < total
    from django.template.loader import render_to_string
    html = render_to_string("fb2parser/normalize_table.html", {
        "records": page,
        "has_more": has_more,
        "next_offset": offset + limit,
        "total": total,
        "total_all": total_all,
        "q": q,
    })
    return HttpResponse(html)


@superuser_required
def names_from_csv(request):
    """GET ?csv_path=... → список авторов с неизвестным полом из CSV-файла."""
    import csv as _csv
    import re as _re
    csv_path = request.GET.get("csv_path", "").strip()

    if not csv_path:
        return HttpResponse(
            '<div style="padding:1rem;color:#7f8c8d;">' + _("Enter the path to a CSV file.") + '</div>')
    if not os.path.isfile(csv_path):
        return HttpResponse(
            '<div style="padding:1rem;color:#c0392b;">❌ ' + _("File not found: %(path)s") % {"path": escape(csv_path)} + '</div>')

    from fb2parser_core.author_pipeline_service import guess_first_name
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    sm = SettingsManager(_config_path())
    male_set   = {n.lower() for n in sm.get_male_names()}
    female_set = {n.lower() for n in sm.get_female_names()}

    seen = set()
    rows = []
    try:
        with open(csv_path, encoding='utf-8', newline='') as f:
            for row in _csv.DictReader(f):
                if row.get('delete_flag'):
                    continue
                combined = (row.get('proposed_author') or '').strip()
                if not combined or combined == 'Сборник':
                    continue
                source    = row.get('author_source') or row.get('series_source') or ''
                file_path = row.get('file_path') or ''
                for author in (a.strip() for a in _re.split(r'[,;]+', combined) if a.strip()):
                    if author in seen:
                        continue
                    seen.add(author)
                    gender = ''
                    for word in author.split():
                        w = word.lower()
                        if w in male_set:
                            gender = 'М'
                            break
                        if w in female_set:
                            gender = 'Ж'
                            break
                    if gender:
                        continue
                    rows.append({'source': source, 'author': author,
                                 'first_name': guess_first_name(author, source),
                                 'file_path': file_path})
    except Exception as e:
        return HttpResponse(
            '<div style="padding:1rem;color:#c0392b;">❌ ' + _("CSV read error: %(error)s") % {"error": escape(str(e))} + '</div>')

    from django.template.loader import render_to_string
    html = render_to_string("fb2parser/names_list.html", {"rows": rows})
    return HttpResponse(html)


@superuser_required
def names_list(request):
    """Возвращает список авторов с неизвестным полом из текущего norm_job.

    Баг №91: раньше без декоратора авторизации — отдавал внутренние
    данные библиотеки (имена авторов, пути файлов) любому анонимному
    посетителю.
    """
    import re as _re
    _state = norm_job.get()
    records = list(_state["records"])
    cached_folder = _state.get("folder", "")
    # Пробуем восстановить из дискового кэша если пусто (напр. после рестарта memcached)
    if not records and cached_folder:
        _norm_restore_from_cache(cached_folder)
        records = list(norm_job["records"])
    if not records:
        return HttpResponse('<div style="padding:1rem;color:#7f8c8d;">' + _("Create the CSV first.") + '</div>')

    from fb2parser_core.author_pipeline_service import guess_first_name
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    sm = SettingsManager(_config_path())
    male_set   = {n.lower() for n in sm.get_male_names()}
    female_set = {n.lower() for n in sm.get_female_names()}

    seen = set()
    rows = []
    for r in records:
        combined = (r.get("proposed_author") or "").strip()
        if not combined or combined == "Сборник":
            continue
        source = r.get("author_source") or ""
        for author in (a.strip() for a in _re.split(r'[,;]+', combined) if a.strip()):
            if author in seen:
                continue
            seen.add(author)
            gender = ""
            for word in author.split():
                w = word.lower()
                if w in male_set:
                    gender = "М"
                    break
                if w in female_set:
                    gender = "Ж"
                    break
            if gender:
                continue
            first_name = guess_first_name(author, source)
            rows.append({"source": source, "author": author,
                         "first_name": first_name, "file_path": r.get("file_path", "")})

    from django.template.loader import render_to_string
    html = render_to_string("fb2parser/names_list.html", {"rows": rows})
    return HttpResponse(html)


@superuser_required
def names_save(request):
    """POST {male: [...], female: [...]} — добавляет имена в app_settings.json."""
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json

    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    male_new   = [n.strip() for n in data.get("male", [])   if n.strip()]
    female_new = [n.strip() for n in data.get("female", []) if n.strip()]

    if not male_new and not female_new:
        return JsonResponse({"added": 0})

    sm = SettingsManager(_config_path())

    male_added = female_added = 0
    if male_new:
        existing = set(sm.get_male_names())
        actual = set(male_new) - existing
        if actual:
            merged = sorted(existing | actual, key=str.lower)
            sm.set_male_names(merged)
            male_added = len(actual)

    if female_new:
        existing = set(sm.get_female_names())
        actual = set(female_new) - existing
        if actual:
            merged = sorted(existing | actual, key=str.lower)
            sm.set_female_names(merged)
            female_added = len(actual)

    return JsonResponse({"added": male_added + female_added,
                         "male": male_added, "female": female_added})


@superuser_required
def names_check_online(request):
    """POST {authors: ["Иванов Иван", ...]} → StreamingHttpResponse с SSE.
    Каждое событие: data: {"author": "...", "gender": "М"|"Ж"|"", "status": "ok"|"unknown"|"error"|"rate_limit"}
    """
    import json

    from django.http import StreamingHttpResponse
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    try:
        data = json.loads(request.body)
        authors = [a.strip() for a in data.get("authors", []) if a.strip()]
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    from fb2parser_core.gender_lookup import STATUS_FOUND, GenderLookupService
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path

    def event_stream():
        # Передаём settings явно — иначе GenderLookupService() падает на
        # SettingsManager() без обязательного config_path (баг №88),
        # молча проглатывает исключение и никогда не применяет
        # writer_occupation_qids из config.json; попутно settings уже
        # сам кладёт gender_cache.db рядом с config.json.
        svc = GenderLookupService(settings=SettingsManager(_config_path()))
        for author in authors:
            try:
                result = svc.lookup_one(author)
                gender = ""
                if result.status == STATUS_FOUND:
                    gender = "М" if result.gender_ru == "Муж." else "Ж" if result.gender_ru == "Жен." else ""
                payload = json.dumps({"author": author, "gender": gender,
                                      "status": result.status,
                                      "first_name": result.first_name or ""},
                                     ensure_ascii=False)
            except Exception as e:
                payload = json.dumps({"author": author, "gender": "", "status": "error",
                                      "detail": str(e)}, ensure_ascii=False)
            yield f"data: {payload}\n\n".encode()
        yield b'data: {"done": true}\n\n'

    resp = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    resp["Cache-Control"] = "no-cache"
    resp["X-Accel-Buffering"] = "no"
    return resp


# ── Великомученницы ───────────────────────────────────────────────────────────

def _is_female_author(author_str: str, male_set: set, female_set: set) -> bool:
    """Автор женщина: ни одно слово не мужское, хотя бы одно женское."""
    parts = author_str.split()
    if not parts:
        return False
    for word in parts:
        if word.lower() in male_set:
            return False
    for word in parts:
        if word.lower() in female_set:
            return True
    return False


@superuser_required
def martyrs_list(request):
    """Возвращает список файлов, у которых все авторы — женщины."""
    import re as _re
    _SKIP = {"Сборник", "Соавторство", "[unknown]"}

    _state = norm_job.get()
    records = list(_state["records"])
    folder  = _state.get("folder", "")

    if not records and folder:
        _norm_restore_from_cache(folder)
        _state = norm_job.get()
        records = list(_state["records"])
        folder  = _state.get("folder", "")

    if not records:
        return HttpResponse('<div style="padding:1rem;color:#7f8c8d;">' + _("Create the CSV first.") + '</div>')

    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    sm = SettingsManager(_config_path())
    male_set   = {n.lower() for n in sm.get_male_names()}
    female_set = {n.lower() for n in sm.get_female_names()}

    rows = []
    for rec in records:
        combined = (rec.get("proposed_author") or "").strip()
        if not combined or combined in _SKIP:
            continue
        authors = [a.strip() for a in _re.split(r'[,;]+', combined) if a.strip()]
        if authors and all(_is_female_author(a, male_set, female_set) for a in authors):
            file_path = rec.get("file_path", "")
            full_path = os.path.join(folder, file_path) if folder and not os.path.isabs(file_path) else file_path
            rows.append({"file_path": file_path, "full_path": full_path, "authors": combined})

    from django.template.loader import render_to_string
    return HttpResponse(render_to_string("fb2parser/martyrs.html", {"rows": rows, "folder": folder}))


def _is_within_folder(path, folder):
    """True если `path` реально находится внутри `folder`.

    Баг №93: `martyrs_delete`/`broken_files_delete`/`duplicates_delete`
    принимают список путей от клиента (JSON-тело POST-запроса) и
    удаляли их через os.remove() без этой проверки — `folder`
    использовался только ПОСЛЕ удаления, для чистки пустых папок,
    а не как граница доверия перед самим удалением.
    """
    return is_within(path, folder)


def _delete_paths_confined(paths, folder):
    """Удаляет файлы из `paths` (только те, что реально лежат внутри
    `folder` — см. `_is_within_folder`, баг №93) и чистит опустевшие
    родительские папки вверх до `folder`. Общая логика для
    `martyrs_delete`/`broken_files_delete`/`duplicates_delete` — раньше
    была продублирована в этих трёх view почти буквально.

    Returns:
        (deleted_count, errors) — как и раньше возвращали все три view.
    """
    from fb2parser_core import ownership_hooks

    deleted, errors = 0, []
    deleted_dirs = set()
    for p in paths:
        if not _is_within_folder(p, folder):
            errors.append(f"{p}: путь вне отсканированной папки, отказано")
            continue
        try:
            if os.path.isfile(p):
                parent = os.path.dirname(p)
                os.remove(p)
                ownership_hooks.release(p, file_exists=False)
                deleted += 1
                deleted_dirs.add(parent)
        except Exception as e:
            errors.append(f"{p}: {e}")

    # Удаляем пустые папки вверх до корня библиотеки
    for d in sorted(deleted_dirs, key=len, reverse=True):
        try:
            cur = d
            while cur and os.path.isdir(cur) and not os.listdir(cur):
                if folder and os.path.normpath(cur) == os.path.normpath(folder):
                    break
                os.rmdir(cur)
                cur = os.path.dirname(cur)
        except Exception:
            pass

    return deleted, errors


@superuser_required
def martyrs_delete(request):
    """POST {paths: [...]} — удаляет файлы и пустые папки вверх до корня."""
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json
    try:
        data  = json.loads(request.body)
        paths = [p.strip() for p in data.get("paths", []) if p.strip()]
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    folder = norm_job["folder"]
    deleted, errors = _delete_paths_confined(paths, folder)
    _journal_deleted(request, "martyrs", deleted, errors)
    return JsonResponse({"deleted": deleted, "errors": errors})


# ── Битые/неполные файлы ───────────────────────────────────────────────────────

_FRAGMENT_MARKER = "Конец ознакомительного фрагмента"


def _classify_broken_or_incomplete(path):
    """Вернуть 'broken' (файл не парсится), 'incomplete' (ознакомительный
    фрагмент вместо полного текста) или None (файл в порядке).

    Реальный случай: несколько книг в библиотеке пользователя — это
    ознакомительные фрагменты (например, "Шопперт Андрей - И опять
    Пожарский (Гепталогия).fb2" — 6-й из 7 томов внутри обрезан на фразе
    "Конец ознакомительного фрагмента"), а не полный текст. Ни один
    существующий проход (regen_csv/fb2_compiler) не проверяет содержимое
    файла на этот признак — такие файлы молча компилируются и
    синхронизируются как полноценные тома.
    """
    from io import BytesIO

    from book_tools.exceptions import FB2StructureException
    from book_tools.format.parsers import FB2 as _FB2Parser
    from fb2parser_core.fb2_utils import read_fb2_bytes

    try:
        raw = read_fb2_bytes(path)
    except Exception:
        return "broken"

    if _FRAGMENT_MARKER in raw.decode("utf-8", errors="ignore"):
        return "incomplete"

    try:
        _FB2Parser(BytesIO(raw))
    except FB2StructureException:
        return "broken"
    except Exception:
        return "broken"
    return None


# Баг №99: раньше broken_files_list сканировала и парсила ВСЮ библиотеку
# СИНХРОННО внутри самого HTTP-запроса — тот же анти-паттерн, что уже был
# найден и исправлен для genre_assign_job (см. комментарий у него выше):
# на большой библиотеке это не укладывается в таймаут воркера gunicorn
# (WEB_TIMEOUT, 120с), воркер убивается посреди работы, а для пользователя
# это выглядит как зависание навечно без обратной связи. Тот же
# JobState-паттерн, что и у compress_job/genre_assign_job.
broken_files_job = JobState("fb2parser:broken_files", {
    "running": False,
    "done": False,
    "error": None,
    "processed": 0,
    "total": 0,
    "current": "",
    "rows": [],
    "folder": "",
})


def _run_broken_files_thread(folder):
    from django import db
    db.connections.close_all()
    try:
        from pathlib import Path as _Path

        from fb2parser_core.fb2_utils import fb2_rglob

        folder_path = _Path(folder)
        all_paths = fb2_rglob(folder_path)
        total = len(all_paths)
        rows = []

        for idx, path in enumerate(all_paths, 1):
            reason = _classify_broken_or_incomplete(path)
            if reason:
                try:
                    rel = str(path.relative_to(folder_path))
                except ValueError:
                    rel = str(path)
                rows.append({"file_path": rel, "full_path": str(path), "reason": reason})
            broken_files_job.update(processed=idx, total=total, current=path.name, rows=list(rows))

        broken_files_job.update(done=True, running=False, processed=total, total=total)
    except Exception as exc:
        broken_files_job.update(error=str(exc), running=False)
    finally:
        from django import db as _db
        _db.connections.close_all()
        broken_files_job.finish()


@superuser_required
def broken_files_start(request):
    """Запускает фоновое сканирование библиотеки на битые/неполные файлы.
    Прогресс и итоговый список — через broken_files_status."""
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])

    if broken_files_job.get()["running"]:
        return _render_broken_files_status(broken_files_job.get())

    _state = norm_job.get()
    folder = _state.get("folder", "")
    if not folder:
        from opds_catalog.sopds_config import sopds_cfg as _cfg
        folder = _cfg.SOPDS_ROOT_LIB or ""

    if not folder or not os.path.isdir(folder):
        return HttpResponse('<div style="padding:1rem;color:#7f8c8d;">' + _("Create the CSV first.") + '</div>')

    if not broken_files_job.try_start(folder=folder):
        return _render_broken_files_status(broken_files_job.get())

    t = threading.Thread(target=_run_broken_files_thread, args=(folder,), daemon=True)
    t.start()
    return _render_broken_files_status(broken_files_job.get())


@superuser_required
def broken_files_status(request):
    return _render_broken_files_status(broken_files_job.get())


def _render_broken_files_status(state):
    return _render_job(
        "fb2parser/broken_files_status.html", state,
        rows=state.get("rows", []), folder=state.get("folder", ""),
    )


@superuser_required
def broken_files_delete(request):
    """POST {paths: [...]} — удаляет файлы и пустые папки вверх до корня."""
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json
    try:
        data  = json.loads(request.body)
        paths = [p.strip() for p in data.get("paths", []) if p.strip()]
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    folder = norm_job["folder"]
    deleted, errors = _delete_paths_confined(paths, folder)
    _journal_deleted(request, "broken", deleted, errors)
    return JsonResponse({"deleted": deleted, "errors": errors})


# ── Дубликаты ─────────────────────────────────────────────────────────────────


_RGET_ALIASES = {'file_title': 'book_title', 'book_title': 'file_title'}


def _rget(rec, attr, default=''):
    """Универсальный геттер: работает и с dataclass-объектами, и с dict (из JSON-кэша).

    Обрабатывает алиасы полей (file_title ↔ book_title).
    """
    if isinstance(rec, dict):
        v = rec.get(attr)
        if v is None and attr in _RGET_ALIASES:
            v = rec.get(_RGET_ALIASES[attr])
        return v if v is not None else default
    return getattr(rec, attr, default)


_DUP_COLLECTION = re.compile(
    r'\b(сборник|антология|anthology|collection|omnibus|сборн)\b',
    re.IGNORECASE | re.UNICODE,
)
_DUP_RNG_SN = re.compile(r'^\d+\s*[-–—]\s*\d+')


def _dup_priority(path, rec=None) -> float:
    score = 0.0
    if rec is not None and (_rget(rec, 'proposed_series') or '').strip():
        score += 2.0
    if not any(_DUP_COLLECTION.search(p) for p in path.parts):
        score += 1.0
    score += len(path.parts) * 0.1
    return score


def _dup_norm_str(s: str) -> str:
    s = _ud.normalize('NFKC', s or '').lower().replace('ё', 'е')
    s = re.sub(r'[«»"\'„"‟\(\)\[\]…]', '', s)
    return re.sub(r'\s+', ' ', s).strip()


def _dup_norm_author(s: str) -> str:
    s = _ud.normalize('NFKC', s or '').lower().replace('ё', 'е')
    return re.sub(r'\s+', ' ', re.sub(r'\.', ' ', s)).strip()


def _dup_rec_authors(rec) -> frozenset:
    proposed = _rget(rec, 'proposed_author') or ''
    meta = _rget(rec, 'metadata_authors') or ''
    src = proposed if proposed else meta
    return frozenset(a for a in (_dup_norm_author(p) for p in re.split(r'[;,]', src)) if len(a) >= 3)


def _find_duplicates(records, folder_path) -> dict:
    """Двухфазный поиск дубликатов: хэш + метаданные.

    Возвращает {dup_path: {source, reasons, series}}.
    """
    from pathlib import Path as _Path
    _PLACEHOLDER = {'no title', 'без названия', 'untitled', 'unknown'}

    def _abs(fp):
        p = _Path(fp)
        return p if p.is_absolute() else folder_path / p

    # Индекс record → Path
    rec_by_path = {}
    for rec in records:
        fp = _rget(rec, 'file_path') or ''
        if fp:
            rec_by_path[_abs(fp)] = rec

    def _pick_src(paths_with_recs):
        scored = sorted(paths_with_recs,
                        key=lambda pr: (-_dup_priority(pr[0], pr[1]), str(pr[0])))
        return scored[0][0], [p for p, _ in scored[1:]]

    result = {}

    # Фаза 1: хэш-дубликаты
    hash_map = {}
    for rec in records:
        h = _rget(rec, 'content_hash') or ''
        fp = _rget(rec, 'file_path') or ''
        if h and fp:
            hash_map.setdefault(h, []).append(_abs(fp))
    for paths in hash_map.values():
        if len(paths) < 2:
            continue
        src, dups = _pick_src([(p, rec_by_path.get(p)) for p in paths])
        for dup in dups:
            result.setdefault(dup, {'source': src, 'reasons': set(), 'series': ''})['reasons'].add('Хэш')

    # Фаза 2: метадата-дубликаты
    _RNG_IN_STEM = re.compile(r'\b(\d+)\s*[-–—]\s*(\d+)\s*$')

    def _precomp_range(rec):
        """Возвращает нормализованную строку диапазона ('N-M') или '' если не предкомпиляция."""
        sn = (_rget(rec, 'series_number') or '').strip()
        m = _DUP_RNG_SN.match(sn) if sn else None
        if m:
            return sn
        fp = _rget(rec, 'file_path') or ''
        stem = _Path(fp).stem if fp else ''
        last = stem.rsplit('. ', 1)[-1] if '. ' in stem else stem
        m2 = _RNG_IN_STEM.search(last)
        return m2.group(0).strip() if m2 else ''

    def _is_subcomp(rec):
        return (_Path(_rget(rec, 'file_path') or '').stem.count('. ') >= 2)

    title_map = {}
    for rec in records:
        t = _dup_norm_str(_rget(rec, 'file_title') or '')
        if t and len(t) >= 4 and t not in _PLACEHOLDER:
            title_map.setdefault(t, []).append(rec)

    for recs in title_map.values():
        if len(recs) < 2:
            continue
        recs_sorted = sorted(recs, key=lambda r: str(_rget(r, 'file_path')))
        for i, ra in enumerate(recs_sorted):
            auth_a = _dup_rec_authors(ra)
            if not auth_a:
                continue
            for rb in recs_sorted[i + 1:]:
                auth_b = _dup_rec_authors(rb)
                if not auth_b or not (auth_a & auth_b):
                    continue
                rng_a, rng_b = _precomp_range(ra), _precomp_range(rb)
                # Предкомпиляция vs одиночная книга → не дубликаты
                if bool(rng_a) != bool(rng_b):
                    continue
                # Две предкомпиляции с разными диапазонами → не дубликаты
                if rng_a and rng_b and rng_a != rng_b:
                    continue
                if _is_subcomp(ra) != _is_subcomp(rb):
                    continue
                fp_a = _rget(ra, 'file_path') or ''
                fp_b = _rget(rb, 'file_path') or ''
                if not fp_a or not fp_b:
                    continue
                pa, pb = _abs(fp_a), _abs(fp_b)
                if not pb.exists():
                    continue
                if _dup_priority(pa, ra) >= _dup_priority(pb, rb):
                    src_p, dup_p, dup_rec = pa, pb, rb
                else:
                    src_p, dup_p, dup_rec = pb, pa, ra
                    if not src_p.exists():
                        continue
                series = (_rget(dup_rec, 'proposed_series') or
                          _rget(ra, 'proposed_series') or
                          _rget(rb, 'proposed_series') or '')
                entry = result.setdefault(dup_p, {'source': src_p, 'reasons': set(), 'series': ''})
                entry['reasons'].add('Метаданные')
                if series and not entry['series']:
                    entry['series'] = series

    return result


@superuser_required
def duplicates_find(request):
    """GET — ищет дубликаты в записях текущего сеанса нормализации."""
    from pathlib import Path as _Path
    _state = norm_job.get()
    records = list(_state["records"])
    folder = _state.get("folder", "")

    if not records and not folder:
        from opds_catalog.sopds_config import sopds_cfg as _cfg
        folder = _cfg.SOPDS_ROOT_LIB or ""
    if not records and folder:
        _norm_restore_from_cache(folder)
        _state = norm_job.get()
        records = list(_state["records"])
        folder = _state.get("folder", folder)

    if not records:
        return render(request, "fb2parser/duplicates.html", {
            "rows": [], "groups": [],
            "error": _("No data — run normalization first."),
        })

    folder_path = _Path(folder) if folder else _Path(".")

    # Диагностика: проверяем первые записи
    diag = []
    for r in records[:2]:
        fp = _rget(r, 'file_path') or 'N/A'
        ft = (_rget(r, 'file_title') or '')[:40]
        pa = (_rget(r, 'proposed_author') or '')[:30]
        diag.append(f"fp={fp!r} title={ft!r} author={pa!r}")
    diag_str = " | ".join(diag)

    try:
        all_dups = _find_duplicates(records, folder_path)
    except Exception as exc:
        return render(request, "fb2parser/duplicates.html", {
            "rows": [], "groups": [], "error": f"{exc}\n\nDIAG: {diag_str}",
        })

    # Группируем по оригиналу (source)
    from collections import defaultdict
    groups_map = defaultdict(list)
    total_bytes = 0
    for dup_path in sorted(all_dups):
        info = all_dups[dup_path]
        try:
            sz = dup_path.stat().st_size if dup_path.exists() else 0
        except Exception:
            sz = 0
        total_bytes += sz
        sz_str = (f"{sz // 1024} КБ" if sz < 1_048_576
                  else f"{sz / 1_048_576:.1f} МБ")
        reason = '+'.join(sorted(info['reasons']))
        src = info['source']
        try:
            rel = str(dup_path.relative_to(folder_path))
        except ValueError:
            rel = str(dup_path)
        try:
            src_rel = str(src.relative_to(folder_path)) if src else ''
        except ValueError:
            src_rel = str(src) if src else ''
        groups_map[str(src)].append({
            "full_path": str(dup_path),
            "file_path": rel,
            "reason": reason,
            "series": info.get('series', ''),
            "size": sz_str,
            "size_bytes": sz,
            "src_rel": src_rel,
        })

    groups = [{"source_full": src, "source_rel": rows[0]["src_rel"], "rows": rows}
              for src, rows in sorted(groups_map.items())]
    total_mb = total_bytes / 1_048_576
    total_size_str = f"{total_mb:.1f} МБ" if total_bytes >= 1_048_576 else f"{total_bytes // 1024} КБ"

    return render(request, "fb2parser/duplicates.html", {
        "groups": groups,
        "total_dups": len(all_dups),
        "total_files": len(records),
        "total_size": total_size_str,
        "diag": diag_str,
    })


@superuser_required
def duplicates_delete(request):
    """POST {paths: [...]} — удаляет отмеченные дубликаты и пустые папки."""
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json
    try:
        data = json.loads(request.body)
        paths = [p.strip() for p in data.get("paths", []) if p.strip()]
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    folder = norm_job["folder"]
    deleted, errors = _delete_paths_confined(paths, folder)
    _journal_deleted(request, "duplicates", deleted, errors)
    return JsonResponse({"deleted": deleted, "errors": errors})


# ── Компилятор ────────────────────────────────────────────────────────────────

compiler_job = JobState("fb2parser:compiler", {
    "groups": [],           # List[CompilationGroup] — pickled into the shared cache
    "folder": "",
    "running": False,
    "done": False,
    "error": None,
    "progress": 0,
    "total": 0,
    "current": "",
    "log": [],
})


def _rec_to_ns(rec):
    """Конвертировать dict-запись (из JSON-кэша) в SimpleNamespace для FB2CompilerService."""
    from types import SimpleNamespace
    if isinstance(rec, dict):
        d = dict(rec)
        # Алиас: кэш хранит book_title, а FB2CompilerService ожидает file_title
        if 'book_title' in d and 'file_title' not in d:
            d['file_title'] = d['book_title']
        # Гарантируем наличие всех полей BookRecord
        _defaults = {
            'file_path': '', 'file_title': '', 'metadata_authors': '',
            'proposed_author': '', 'author_source': '', 'metadata_series': '',
            'proposed_series': '', 'series_source': '', 'metadata_genre': '',
            'series_number': '', 'series_number_source': '', 'content_hash': '',
            'needs_filename_fallback': False, 'delete_flag': False,
            'series_display_root': '',
        }
        for k, v in _defaults.items():
            d.setdefault(k, v)
        return SimpleNamespace(**d)
    return rec


_COMPILER_SORT_LABEL = {
    "series_number": _lazy("Volume number"),
    "filename":      _lazy("File name"),
    "title_date":    _lazy("Date (title)"),
    "publish_date":  _lazy("Date (publication)"),
}


def _serialize_compiler_group(svc, g):
    """Сериализовать CompilationGroup в (строка таблицы групп, состав группы).

    Общая логика для первоначального скана и для повторной отдачи состава
    группы после ручного исключения/восстановления книги (compiler_exclude).
    """
    from pathlib import Path

    from fb2parser_core.fb2_compiler import FB2CompilerService

    if g.cleanup_only:
        status = "cleanup"
    elif g.alphabetical_order:
        status = "alpha"
    elif not g.order_determined:
        status = "partial"
    else:
        status = "ok"

    books_list = []
    for n, book in enumerate(g.books, 1):
        title = (getattr(book.record, 'file_title', '') or
                 getattr(book.record, 'book_title', '') or
                 book.abs_path.stem)
        try:
            sz = book.abs_path.stat().st_size
            sz_str = f"{sz // 1024} КБ" if sz < 1_048_576 else f"{sz / 1_048_576:.1f} МБ"
        except Exception:
            sz_str = "—"
        vol = book.volume_label or ("α" if g.alphabetical_order else ("?" if book.order_ambiguous else "—"))
        books_list.append({
            "n": n,
            "title": title[:80],
            "file": book.abs_path.name,
            "path": str(book.abs_path),
            "sort_src": _COMPILER_SORT_LABEL.get(book.sort_source, book.sort_source or "—"),
            "vol": vol,
            "ambiguous": book.order_ambiguous,
            "size": sz_str,
        })

    dups_list = [str(p) for p in (g.duplicate_paths or [])]
    excl_list = [str(p) for p in (g.excluded_paths or [])]
    auto_excl = [str(p) for p in (g.auto_excluded_paths or [])]
    kept_list = [str(p) for p in (g.kept_paths or [])]

    try:
        # Единый источник с реальной сборкой (compile_group() в fb2_compiler.py)
        # — раньше здесь была отдельная урезанная копия формулы суффикса,
        # из-за чего превью могло показывать "Дилогия", а реальная сборка —
        # "Дилогия в 8 книгах" (2 арки, каждая — уже готовая тетралогия).
        suffix, _lo, _hi = svc.compute_group_suffix(g)
        if g.cleanup_only and not suffix and g.kept_paths:
            # Вырожденный cleanup_only без настоящего диапазона томов
            # (напр. дедуп свёлся к единственному выжившему файлу) —
            # compile_group() в этом случае НЕ переименовывает файл,
            # оставляет как есть (docs/quality-roadmap.md, баг №36).
            # Превью должно показывать РЕАЛЬНЫЙ итог, а не выдуманное
            # "Автор - Серия.fb2" по шаблону.
            out_name = Path(g.kept_paths[0]).name
        else:
            # Баг №109 (продолжение): display_root ("Мир Вальдиры") не
            # входит в g.series (не путать нумерацию), но должен быть виден
            # в превью — иначе "Кроу" выглядит как самостоятельная серия,
            # а не подсерия своего мира.
            clean_s = FB2CompilerService._clean_series_name(
                FB2CompilerService._group_series_for_naming(g))
            safe_a = re.sub(r'[\\/:*?"<>|]', '_', g.author)
            safe_s = re.sub(r'[/:*?"<>|]', '_', FB2CompilerService._series_to_display(clean_s))
            if suffix:
                suffix = svc._suppress_redundant_suffix(safe_s, suffix)
            out_name = f"{safe_a} - {safe_s} ({suffix}).fb2" if suffix else f"{safe_a} - {safe_s}.fb2"
    except Exception:
        out_name = ""

    series_disp = FB2CompilerService._series_to_display(
        FB2CompilerService._group_series_for_naming(g))
    row = {
        "author": g.author,
        "series": series_disp,
        "count": len(g.books),
        "range": g.volume_range or "",
        "status": status,
        "cleanup_only": g.cleanup_only,
    }
    detail = {
        "books": books_list,
        "dups": dups_list,
        "excluded": excl_list,
        "auto_excluded": auto_excl,
        "kept": kept_list,
        "output_name": out_name,
        "cleanup_only": g.cleanup_only,
    }
    return row, detail


@superuser_required
def compiler_scan(request):
    """GET — ищет группы для компиляции из записей текущего сеанса нормализации."""
    from pathlib import Path as _Path
    _state = norm_job.get()
    records = list(_state["records"])
    folder = _state.get("folder", "")

    if not records and not folder:
        from opds_catalog.sopds_config import sopds_cfg as _cfg
        folder = _cfg.SOPDS_ROOT_LIB or ""
    if not records and folder:
        _norm_restore_from_cache(folder)
        _state = norm_job.get()
        records = list(_state["records"])
        folder = _state.get("folder", folder)

    if not records:
        return render(request, "fb2parser/compiler_groups.html", {
            "groups": [], "error": _("No data — run normalization first."),
        })

    ns_records = [_rec_to_ns(r) for r in records]
    folder_path = _Path(folder) if folder else _Path(".")

    try:
        from fb2parser_core.fb2_compiler import FB2CompilerService
        svc = FB2CompilerService()
        groups = svc.find_groups(ns_records, folder_path)
    except Exception as exc:
        import traceback as _tb
        return render(request, "fb2parser/compiler_groups.html", {
            "groups": [], "error": str(exc) + "\n" + _tb.format_exc()[-500:],
        })

    compiler_job.update(
        groups=groups,
        folder=str(folder_path),
        done=False, running=False, error=None, log=[],
    )


    group_data = []
    groups_books_js = {}   # idx → {books, dups, excluded, auto_excluded, output_name}

    for i, g in enumerate(groups):
        row, detail = _serialize_compiler_group(svc, g)
        row["idx"] = i
        group_data.append(row)
        groups_books_js[i] = detail

    return render(request, "fb2parser/compiler_groups.html", {
        "groups": group_data,
        "total": len(groups),
        "groups_books": groups_books_js,
    })


@superuser_required
def compiler_exclude(request):
    """POST {group_idx, path, action} — вручную исключить/вернуть книгу в группе.

    action:
      "exclude"        — не включать в компиляцию, файл остаётся на диске
      "exclude_delete" — не включать И пометить на удаление
      "restore"        — вернуть ранее исключённую/помеченную книгу обратно

    Пересчитывает непрерывные ранки тома (см. FB2CompilerService.recalc_consecutive_runs)
    и возвращает свежий состав группы — тот же формат, что compiler_scan отдаёт
    в groups_books_json, плюс обновлённые author/series/count/range/status для
    строки в верхней таблице.
    """
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json as _json
    try:
        data = _json.loads(request.body)
        group_idx = int(data.get("group_idx"))
        path = str(data.get("path", ""))
        action = str(data.get("action", ""))
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    if action not in ("exclude", "exclude_delete", "restore"):
        return JsonResponse({"error": "unknown action"}, status=400)
    if not path:
        return JsonResponse({"error": "path required"}, status=400)

    all_groups = list(compiler_job["groups"])
    if group_idx < 0 or group_idx >= len(all_groups):
        return JsonResponse({"error": "unknown group"}, status=404)
    group = all_groups[group_idx]
    if getattr(group, "cleanup_only", False):
        return JsonResponse({"error": "group is cleanup-only"}, status=400)

    from fb2parser_core.fb2_compiler import FB2CompilerService
    svc = FB2CompilerService()

    if action == "restore":
        svc.restore_book(group, path)
    else:
        svc.exclude_book(group, path, delete=(action == "exclude_delete"))

    # Записываем изменённую группу обратно в общий (cache-backed) список —
    # JobState.get() возвращает копию, мутация on-the-fly не сохранится сама.
    all_groups[group_idx] = group
    compiler_job.update(groups=all_groups)

    row, detail = _serialize_compiler_group(svc, group)
    row["idx"] = group_idx
    return JsonResponse({"ok": True, "row": row, "detail": detail})


def _run_compiler_thread(indices, delete_sources):
    """Фоновый поток: компилирует выбранные группы."""
    try:
        try:
            from fb2parser_core.fb2_compiler import FB2CompilerService
        except ImportError:
            from fb2parser_core.fb2_compiler import FB2CompilerService  # noqa

        all_groups = list(compiler_job["groups"])

        groups_to_run = [all_groups[i] for i in indices if i < len(all_groups)]
        total = len(groups_to_run)
        svc = FB2CompilerService()
        log = []

        for n, group in enumerate(groups_to_run, 1):
            _series_disp = FB2CompilerService._series_to_display(
                FB2CompilerService._group_series_for_naming(group))
            compiler_job.update(
                progress=n - 1, total=total,
                current=f"{group.author} / {_series_disp}",
            )

            try:
                result = svc.compile_group(group, output_dir=None, delete_sources=delete_sources)
                if result.success:
                    if result.output_path:
                        log.append({"ok": True, "msg": f"✓ {result.output_path.name}"})
                    else:
                        log.append({"ok": True, "msg": f"♻ Очищено: {group.author} / {_series_disp}"})
                else:
                    log.append({"ok": False, "msg": f"✗ {group.author} / {_series_disp}: {result.error}"})
            except Exception as exc:
                log.append({"ok": False, "msg": f"✗ {group.author} / {_series_disp}: {exc}"})

            compiler_job.update(log=log[:])

        compiler_job.update(
            running=False, done=True,
            progress=total, total=total,
            current="", log=log,
        )
        failed = sum(1 for entry in log if not entry["ok"])
        _journal("library_compiled", compiler_job.get(), ok=not failed,
                 totals=activity_totals({"groups": total, "failed": failed}), delete_sources=delete_sources)
    except Exception as exc:
        compiler_job.update(error=str(exc), running=False)
        _journal("library_compiled", compiler_job.get(), ok=False, error=str(exc))
    finally:
        compiler_job.finish()


@superuser_required
def compiler_run(request):
    """POST {indices:[...], delete_sources:bool} — запускает компиляцию в фоне."""
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json
    try:
        data = json.loads(request.body)
        indices = [int(i) for i in data.get("indices", [])]
        delete_sources = bool(data.get("delete_sources", False))
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    if not indices:
        return JsonResponse({"error": _("No groups selected")}, status=400)

    if compiler_job["running"]:
        return JsonResponse({"error": _("Compilation is already running")}, status=409)
    # groups/folder must survive this reset — try_start() only overlays `fields`
    # on top of the class default, which would otherwise wipe the scan results.
    if not compiler_job.try_start(
        groups=compiler_job["groups"], folder=compiler_job["folder"],
        done=False, error=None,
        progress=0, total=len(indices), current="", log=[], started_by=request.user.pk,
    ):
        return JsonResponse({"error": _("Compilation is already running")}, status=409)

    t = threading.Thread(target=_run_compiler_thread, args=(indices, delete_sources), daemon=True)
    t.start()
    return JsonResponse({"ok": True, "total": len(indices)})


@superuser_required
def compiler_status(request):
    """GET — текущий статус компиляции (для polling)."""
    s = compiler_job.get()
    s.pop("groups", None)
    s["folder"] = str(s.get("folder", ""))
    return JsonResponse(s)


# ── Синхронизация ─────────────────────────────────────────────────────────────

sync_job = JobState("fb2parser:sync", {
    "running": False, "done": False, "error": None,
    "processed": 0, "total": 0, "current": "",
    "stats": {},
    "stats_rows": [],
    "reconciliation_notes": [],
    "genre_unified_notes": [],
    "genre_conflict_notes": [],
    "unknown_genre_notes": [],
    "log": [],
})
sync_stop_flag = JobFlag("fb2parser:sync:stop")


def _top_level_paths(paths):
    """Отмеченные папки без вложенных в другие отмеченные (галочка на папке
    в дереве отмечает и все её загруженные подпапки) — правило допуска и
    синхронизация всё равно охватывают папку целиком."""
    norm = sorted({os.path.abspath(p) for p in paths if isinstance(p, str) and p.strip()},
                  key=lambda p: (len(p), p))
    top = []
    for p in norm:
        if not any(p == t or _is_within_folder(p, t) for t in top):
            top.append(p)
    return sorted(top, key=str.lower)


def _check_sync_folders(paths, scan_path):
    """Проверить отмеченные на дашборде папки по правилу допуска к
    синхронизации (fb2parser_core.sync_eligibility): все FB2-файлы на любой
    глубине размечены жанрами дерева. Папка вне исходной (scan_path) не
    допускается — синхронизация обрабатывает только её содержимое."""
    from fb2parser_core.sync_eligibility import FolderCheck, check_folder

    from .fb2parser_bridge import get_genres_manager
    names = get_genres_manager().all_genre_names()
    root = os.path.abspath(scan_path) if scan_path else ""
    checks = []
    for p in _top_level_paths(paths):
        if root and (p == root or _is_within_folder(p, root)):
            checks.append(check_folder(p, names))
        else:
            checks.append(FolderCheck(path=p, outside=True))
    return checks


def _requested_sync_paths(request):
    import json as _json
    try:
        paths = _json.loads(request.POST.get("paths") or request.GET.get("paths") or "[]")
    except ValueError:
        return []
    return paths if isinstance(paths, list) else []


@superuser_required
def sync(request):
    """Окно синхронизации. Папки — те, что отмечены галочками в дереве на
    главной (POST/GET `paths`, JSON); каждая проверяется по правилу допуска
    (`_check_sync_folders`), непрошедшие показываются недоступными."""
    state = sync_job.get()
    if not state["running"] and (state["done"] or state["error"]):
        # Re-opening the sync panel after a previous run finished — don't show
        # its leftover "complete"/error summary as if it belonged to a run
        # that hasn't started yet.
        state = sync_job.reset()
    pct = _job_pct(state)
    scan_path = (request.POST.get("scan_path") or request.GET.get("scan_path", "")).strip()
    folders = _check_sync_folders(_requested_sync_paths(request), scan_path)
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    sm = SettingsManager(_config_path())
    library_path = sm.get_library_path()
    from datetime import datetime

    from fb2parser_core.sync_lock import HOST, library_lock_holder
    holder = library_lock_holder(library_path)
    return render(request, "fb2parser/sync.html", {
        "state": state, "pct": pct,
        "scan_path": scan_path,
        "library_path": library_path,
        # Библиотека по сети (\сервер\папка): владельцы и каталог —
        # в базе той машины, здесь их не обновить (2026-11-04).
        "library_remote": str(library_path or "").startswith(("\\\\", "//")),
        "library_busy": holder and {
            "owner": holder.get("owner", "?"),
            "host": holder.get("host") if holder.get("host") != HOST else "",
            "since": datetime.fromtimestamp(float(holder.get("since", 0))),
        },
        "folders": folders,
        "eligible_count": sum(1 for f in folders if f.eligible),
    })


@superuser_required
def sync_reconciliation_resolve(request):
    """POST — разрешить ОДНУ запись из "Requires manual reconciliation"
    (см. _build_folder_structure() в synchronization.py). JSON:
    {action: 'delete'|'move'|'skip', note: {...}} — note берётся как есть
    из state.reconciliation_notes (несёт genre/incoming_author/series/
    subseries, посчитанные во время самой синхронизации — повторный
    прогон анализа не нужен).

    Действия:
      delete — подтверждённый дубликат: удалить входящий файл (тот же
               confined-delete, что у duplicates/broken-files).
      move   — не дубликат: перенести файл в его собственную папку по
               вычисленному автору (создаёт новую запись в библиотеке).
      skip   — отложить: не трогать файл, но и не поднимать снова эту
               конкретную пару (incoming, existing) на будущих синхрони-
               зациях — см. _add_to_reconciliation_skip_set().
    """
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json
    try:
        data = json.loads(request.body)
        action = data.get("action")
        note = data.get("note") or {}
        incoming_file_path = note["incoming_file_path"]
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    if action not in ("delete", "move", "skip"):
        return JsonResponse({"error": _("Unknown action")}, status=400)

    from .fb2parser_bridge import get_sync_service
    state = sync_job.get()
    scan_path = state.get("scan_path") or ""
    if not scan_path:
        _svc0 = get_sync_service()
        scan_path = str(_svc0.last_scan_path) if _svc0.last_scan_path else ""
    if not scan_path:
        return JsonResponse({"error": _("The source scan folder is unknown")}, status=400)

    from pathlib import Path as _Path
    abs_incoming = str(_Path(scan_path) / incoming_file_path)
    # note приходит от клиента: абсолютный путь или "..\\" вывели бы
    # перемещение/удаление за пределы папки сканирования.
    if not _is_within_folder(abs_incoming, scan_path):
        return JsonResponse({"error": _("File is outside the source scan folder")}, status=400)

    try:
        if action == "delete":
            deleted, errors = _delete_paths_confined([abs_incoming], scan_path)
            if errors:
                return JsonResponse({"error": "; ".join(errors)}, status=500)
            if not deleted:
                return JsonResponse({"error": _("File not found in the source folder")}, status=404)
            result_msg = "🗑️ " + _("Deleted as a confirmed duplicate")

        elif action == "skip":
            from fb2parser_core.synchronization import _add_to_reconciliation_skip_set
            _add_to_reconciliation_skip_set(incoming_file_path)
            result_msg = "➡ " + _("Postponed — the next sync will treat it as a new, separate entry")

        else:  # move
            svc = get_sync_service()
            genre = note.get("genre") or "Без жанра"
            author = note.get("incoming_author") or "Неизвестный автор"
            series = note.get("series") or ""
            subseries = note.get("subseries") or ""

            target_dir = svc.library_path / genre / author
            if series:
                target_dir = target_dir / series
            if subseries:
                target_dir = target_dir / subseries

            # genre/author/series приходят в note от клиента — путь не должен
            # выйти за пределы библиотеки (в т.ч. в соседнюю "<library>2").
            if not _is_within_folder(str(target_dir), str(svc.library_path)):
                return JsonResponse({"error": _("Invalid target path")}, status=400)

            if not _Path(abs_incoming).exists():
                return JsonResponse({"error": _("Source file not found")}, status=404)

            target_dir.mkdir(parents=True, exist_ok=True)
            target_name = svc._shorten_filename_for_path_limit(target_dir, _Path(incoming_file_path).name)
            target_file = target_dir / target_name
            if target_file.exists():
                return JsonResponse({"error": _("A file with this name already exists in the target folder: %(path)s") % {"path": target_file}}, status=409)

            import shutil

            from fb2parser_core import ownership_hooks
            shutil.move(abs_incoming, str(target_file))
            ownership_hooks.assign(target_file)
            result_msg = "✓ " + _("Moved as a new entry: %(path)s") % {"path": f"{genre}/{author}" + (f"/{series}" if series else "")}

    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)

    # Убираем разрешённую запись из текущего состояния — панель обновится
    # без повторного запуска всей синхронизации.
    notes = [n for n in (state.get("reconciliation_notes") or [])
             if n.get("incoming_file_path") != incoming_file_path]
    sync_job.update(reconciliation_notes=notes)

    return JsonResponse({"ok": True, "message": result_msg, "remaining": len(notes)})


@superuser_required
def sync_genre_conflict_resolve(request):
    """POST {author, series, genre} — выбрать жанр для серии, тома которой
    получили поровну разные жанры (см. SynchronizationService.
    _unify_series_genres). Жанр прописывается в FB2-файлы этой серии в
    исходной папке; перенесёт их в библиотеку следующая синхронизация —
    обычным путём, с переименованием и записью в БД.

    Файлы берутся из состояния последнего прогона на сервере, а не из
    запроса, — клиент выбирает только серию и один из её жанров.
    """
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    import json
    try:
        data = json.loads(request.body)
        author, series, genre = data["author"], data["series"], data["genre"]
    except Exception:
        return JsonResponse({"error": "bad json"}, status=400)

    state = sync_job.get()
    notes = state.get("genre_conflict_notes") or []
    note = next((n for n in notes if n["author"] == author and n["series"] == series), None)
    if note is None:
        return JsonResponse({"error": _("Conflict not found — run the sync again")}, status=404)
    if genre not in note["genres"]:
        return JsonResponse({"error": _("The genre is not one of this series' options")}, status=400)

    from .fb2parser_bridge import get_genre_assignment_service, get_sync_service
    scan_path = state.get("scan_path") or ""
    if not scan_path:
        _svc = get_sync_service()
        scan_path = str(_svc.last_scan_path) if _svc.last_scan_path else ""
    if not scan_path:
        return JsonResponse({"error": _("The source scan folder is unknown")}, status=400)

    from pathlib import Path as _Path
    root = _Path(scan_path).resolve()
    abs_paths = []
    for f in note["files"]:
        p = (root / f["file_path"]).resolve()
        if p == root or not _is_within_folder(str(p), str(root)):
            return JsonResponse({"error": _("Invalid file path")}, status=400)
        abs_paths.append(str(p))

    try:
        per_file = get_genre_assignment_service().assign_genre_to_files(abs_paths, genre)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)
    failed = [p for p, ok in per_file.items() if not ok]
    if failed:
        return JsonResponse({"error": _("Could not write the genre to %(failed)d of %(total)d files") % {"failed": len(failed), "total": len(abs_paths)}}, status=500)

    notes = [n for n in notes if n is not note]
    sync_job.update(genre_conflict_notes=notes)
    return JsonResponse({
        "ok": True,
        "message": "✓ " + _("Genre «%(genre)s» written to %(count)d files — they will be moved on the next sync") % {"genre": genre, "count": len(abs_paths)},
        "remaining": len(notes),
    })


def _run_compile_pass(target_path, on_log, label, filter_paths=None, pending=None):
    """Скомпилировать серии, найденные в target_path (папка-источник или библиотека).

    ``compile_group`` пишет результат рядом с исходными файлами группы (см.
    fb2_compiler.py) — компиляция не привязана к структуре библиотеки и
    одинаково работает что над свежесканированной исходной папкой, что над
    самой библиотекой.

    Args:
        target_path: папка для сканирования и компиляции.
        on_log: callback(message_str) для логирования.
        label: подпись прохода для лога ("до перемещения" / "по библиотеке").
        filter_paths: опциональный набор разрешённых подпапок — ограничивает
            обработку только ими (как в synchronize()).
        pending: PendingCompile — после завершённой компиляции из него
            убираются filter_paths (баг №150); при «Стоп» или сбое остаются.

    Returns:
        Tuple[int, int]: (успешно скомпилировано групп, ошибок).
    """
    from fb2parser_core.auto_compile_service import auto_compile_library

    from .fb2parser_bridge import _config_path
    on_log("─" * 40)
    on_log(f"🔧 Авто-компиляция серий ({label})...")
    sync_job["current"] = "Авто-компиляция серий..."

    def _on_group(author, series, success):
        on_log(f"{'✓' if success else '✗'} {author} — {series}")
        sync_job["current"] = f"{author} — {series}"

    def _progress(current, total, status=""):
        # «Стоп» синхронизации — и во время автокомпиляции (между группами:
        # каждая серия компилируется целиком или не трогается).
        if sync_stop_flag.is_set():
            raise InterruptedError("Остановлено пользователем")
        if status:
            sync_job["current"] = status

    try:
        result = auto_compile_library(
            str(target_path), on_group=_on_group, config_path=_config_path(),
            filter_paths=filter_paths, progress_callback=_progress,
        )
        on_log(f"✅ Компиляция завершена: {result['ok']} групп, ошибок: {result['fail']}")
        if pending is not None and filter_paths:
            pending.discard(filter_paths)
        return result["ok"], result["fail"]
    except InterruptedError:
        on_log("⏹ Автокомпиляция остановлена пользователем")
        raise
    except Exception as exc:
        on_log(f"❌ Ошибка компиляции: {exc}")
        return 0, 0


def _run_sync_thread():
    from django import db

    from fb2parser_core.pending_compile import PendingCompile
    from fb2parser_core.sync_lock import SyncBusy, sync_lock

    from .fb2parser_bridge import _sync_lock_path, get_sync_service
    db.connections.close_all()
    try:
        svc = get_sync_service()
        _state = sync_job.get()
        scan_path = _state.get("scan_path")
        allowed_folders = _state.get("allowed_folders")
        auto_compile = _state.get("auto_compile", False)
        # Баг №147: без выбранных папок synchronize() берёт ВСЮ исходную
        # папку — так дочерний процесс с пустым кэшем унёс в библиотеку весь
        # Test1. Окно синхронизации без папок не запускает, значит, их нет
        # только если параметры потерялись: ничего не трогаем.
        if not _state.get("running") or not allowed_folders:
            raise RuntimeError(str(_("Synchronization parameters were not received (no folders selected) — "
                                     "nothing was moved.")))
        if scan_path:
            from pathlib import Path as _Path
            svc.last_scan_path = _Path(scan_path)
        log_lines = []

        def on_progress(cur, tot, msg):
            if sync_stop_flag.is_set():
                raise InterruptedError("Остановлено пользователем")
            sync_job.update(processed=cur, total=tot, current=msg)

        def on_log(msg):
            log_lines.append(msg)
            sync_job["log"] = log_lines[-200:]

        compiled_groups = compile_errors = 0
        # Папки, ждущие автокомпиляции, — на диске, а не только в памяти
        # процесса: компиляцию, не доделанную прерванной синхронизацией,
        # доделывает следующая (баг №150).
        pending = PendingCompile.beside(_sync_lock_path()) if auto_compile else None
        svc.pending_compile = pending

        with sync_lock(_sync_lock_path(), "web", library=svc.library_path):
            stats = dict(svc.synchronize(
                progress_callback=on_progress,
                log_callback=on_log,
                allowed_folders=allowed_folders,
            ) or {})

            touched_dirs = set(stats.get("touched_author_dirs") or ())
            leftover = (pending.load() - touched_dirs) if pending else set()
            if leftover:
                on_log(f"Доделываю автокомпиляцию прерванной синхронизации: авторов — {len(leftover)}")
            if auto_compile and (touched_dirs or leftover):
                # Компилируем ПОСЛЕ перемещения в библиотеку — так find_groups()
                # видит все тома серии разом, в т.ч. одиночные тома, лежавшие в
                # библиотеке ещё до этой синхронизации, и корректно решает,
                # завершена ли серия (см. series_complete в fb2_compiler.py).
                #
                # Раньше здесь был ещё один проход "до перемещения", сканировавший
                # только свежую входящую папку — это экономило запись+удаление
                # файла в библиотеке для серий, целиком приехавших одним заходом,
                # но был слеп к уже лежащим в библиотеке одиночным томам той же
                # серии: свежую партию (например тома 1-8) он видел "завершённой"
                # (нет тома 10 в его поле зрения) и называл файл по числу томов
                # ("Окталогия"), хотя на самом деле серия неполная и должна
                # называться диапазоном ("т. 1-8") — ровно как при ручной
                # компиляции, которая сканирует библиотеку целиком.
                #
                # Ограничиваем этот проход папками genre/author, куда РЕАЛЬНО
                # переместился хотя бы один файл (touched_author_dirs, см.
                # SynchronizationService._move_files) — не всей библиотекой.
                # Корректность не страдает: серия принадлежит ровно одному автору,
                # так что все её тома (включая уже лежавшие там раньше) находятся
                # внутри той же папки автора — сканировать остальных авторов не
                # нужно. При синхронизации 5-10 файлов одного автора это сотни, а
                # не тысячи файлов на прогон, если в библиотеке есть другие,
                # никак не связанные авторы.
                ok, fail = _run_compile_pass(
                    svc.library_path, on_log, "по затронутым авторам",
                    filter_paths=touched_dirs | leftover, pending=pending,
                )
                compiled_groups += ok
                compile_errors += fail

        stats["compiled_groups"] = compiled_groups
        stats["compile_errors"] = compile_errors

        # Технический служебный набор путей для фильтрации автокомпиляции
        # (см. комментарий выше) — не предназначен для показа пользователю
        # в отчёте синхронизации (sync_status.html рендерит все ключи stats).
        stats.pop("touched_author_dirs", None)
        stats.pop("moved_books", None)
        _journal("library_synced", sync_job.get(), totals=activity_totals(stats))

        # Список файлов, требующих ручной сверки автора (баг №72 доп.,
        # docs/quality-roadmap.md) — список словарей, не годится для общей
        # таблицы "ключ/значение" ниже. Выносим отдельным полем, которое
        # sync_status.html рендерит отдельным блоком.
        reconciliation_notes = stats.pop("reconciliation_notes", None) or []
        genre_unified_notes = stats.pop("genre_unified_notes", None) or []
        genre_conflict_notes = stats.pop("genre_conflict_notes", None) or []
        unknown_genre_notes = stats.pop("unknown_genre_notes", None) or []
        text_duplicate_notes = stats.pop("text_duplicate_notes", None) or []
        library_inside_notes = stats.pop("library_inside_notes", None) or []
        # Проверка по тексту пропущена — индекс строится в фоне ({done, total}).
        text_check_skipped = stats.pop("text_check_skipped", None)

        # duplicates_found и duplicates_deleted считают РАЗНОЕ (см.
        # SynchronizationService.stats): duplicates_found — только точные
        # совпадения (автор, серия, название) с БД или коллизии итогового
        # имени файла компиляции; duplicates_deleted — суммарно ВСЕ реально
        # удалённые файлы-дубли за прогон (включая гораздо более частую
        # дедупликацию отдельных томов, покрытых уже готовыми сборниками).
        # Одинаковые "duplicates_*" названия вводили пользователя в
        # заблуждение (выглядело как "found=6, но удалено=86" — будто
        # второе должно быть подмножеством первого). Переименовываем ключи
        # только для отображения — сам stats из SynchronizationService не
        # трогаем.
        _display_labels = {
            "duplicates_found": "точных совпадений (БД/имя файла)",
            "duplicates_deleted": "всего удалено дублей",
        }
        # Подсказки (title, при наведении) только для этих двух неочевидных
        # строк — пользователь путал их местами (см. обсуждение выше).
        _display_tooltips = {
            "duplicates_found": (
                "Файл получил (автор, серия, название, номер тома), точно "
                "совпадающее с уже существующей записью в базе SOPDS, "
                "либо итоговое имя файла в библиотеке совпало с уже "
                "лежащим там файлом (для одиночного тома или готовой "
                "компиляции)."
            ),
            "duplicates_deleted": (
                "Все файлы, реально удалённые за прогон — включая случаи "
                "выше, плюс (самое частое) отдельные тома, уже целиком "
                "покрытые готовой компиляцией среди исходников, и "
                "«мягкие» совпадения по серии и названию у слегка иначе "
                "определённого автора."
            ),
        }
        stats_rows = [
            {
                "label": _display_labels.get(k, k),
                "value": v,
                "tooltip": _display_tooltips.get(k, ""),
            }
            for k, v in stats.items()
        ]
        stats = {_display_labels.get(k, k): v for k, v in stats.items()}

        sync_job.update(done=True, running=False, stats=stats, stats_rows=stats_rows,
                        reconciliation_notes=reconciliation_notes,
                        genre_unified_notes=genre_unified_notes,
                        genre_conflict_notes=genre_conflict_notes,
                        unknown_genre_notes=unknown_genre_notes,
                        text_duplicate_notes=text_duplicate_notes,
                        library_inside_notes=library_inside_notes,
                        text_check_skipped=text_check_skipped)

    except SyncBusy:
        sync_job.update(error=str(_("Automatic synchronization is running right now — try again in a few minutes.")),
                        running=False)
    except Exception as exc:
        sync_job.update(error=str(exc), running=False)
        _journal("library_synced", sync_job.get(), ok=False, error=str(exc))
    finally:
        from django import db as _db
        _db.connections.close_all()
        sync_job.finish()


@superuser_required
def sync_start(request):
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    _reap_dead_sync_job()
    if sync_job["running"]:
        return _render_sync_status(sync_job.get())
    scan_path = request.POST.get("scan_path", "").strip() or None
    auto_compile = request.POST.get("auto_compile") == "1"
    # Папки, отмеченные в окне синхронизации (= галочки в дереве на главной).
    # Правило допуска перепроверяется здесь же: файлы могли измениться с
    # момента открытия окна, а запрос — прийти не из окна.
    folders = _check_sync_folders(_requested_sync_paths(request), scan_path)
    rejected = [f.path for f in folders if not f.eligible]
    if not folders or rejected:
        from django.template.loader import render_to_string
        error = (_("These folders cannot be synchronized: not every FB2 file has genres from the genre tree — %(paths)s")
                 % {"paths": ", ".join(rejected)}) if rejected else _("No folders selected for sync.")
        html = render_to_string("fb2parser/sync_status.html", {
            "state": {"running": False, "done": False, "error": error, "log": []},
            "pct": 0,
        })
        return HttpResponse(html)
    allowed = {f.path for f in folders}
    sync_stop_flag.clear()
    if not sync_job.try_start(
        processed=0, total=0, current="", stats={}, log=[],
        scan_path=scan_path, allowed_folders=allowed,
        auto_compile=auto_compile, started_by=request.user.pk,
    ):
        return _render_sync_status(sync_job.get())

    _spawn_sync_process()
    return _render_sync_status(sync_job.get())


def _spawn_sync_process():
    """Запустить синхронизацию отдельным процессом (баг №144).

    Внутри рабочего процесса gunicorn долгая синхронизация с автокомпиляцией
    погибала вместе с ним (WORKER TIMEOUT на сервере 2026-10-13), а
    состояние «идёт» оставалось в кэше. Своему процессу таймауты gunicorn не
    страшны; всё общение с ним — через общий кэш, как и было.
    """
    import subprocess
    import sys
    from pathlib import Path

    from django.conf import settings as dj_settings

    if not _cache_shared_between_processes():
        # Баг №147: кэш в памяти процесса (LocMemCache — локальная разработка,
        # тесты). Дочерний процесс получил бы СВОЙ пустой кэш: не увидел бы
        # выбранных папок (и синхронизировал бы всё подряд), а этот процесс —
        # ни прогресса, ни завершения. Здесь синхронизация — потоком, как до
        # бага №144: таймаутов gunicorn в такой конфигурации нет.
        threading.Thread(target=_run_sync_thread, daemon=True).start()
        return

    base = Path(dj_settings.BASE_DIR)
    kwargs = {"cwd": str(base), "stdin": subprocess.DEVNULL,
              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    log_dir = base / "log"
    if log_dir.is_dir():
        kwargs["stderr"] = open(log_dir / "sync-job.log", "ab")  # noqa: SIM115 — передаётся процессу
    if os.name == "posix":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen([sys.executable, str(base / "manage.py"), "fb2parser_sync_job"], **kwargs)
    if kwargs["stderr"] is not subprocess.DEVNULL:
        kwargs["stderr"].close()
    sync_job.update(pid=proc.pid)
    # Прибрать завершившийся процесс, чтобы он не висел «зомби» у этого воркера.
    threading.Thread(target=proc.wait, daemon=True).start()


def _cache_shared_between_processes() -> bool:
    """Видят ли другие процессы этот кэш (memcached/redis/БД/файлы — да;
    LocMemCache и DummyCache — нет, у каждого процесса своя копия)."""
    from django.core.cache import caches
    from django.core.cache.backends.dummy import DummyCache
    from django.core.cache.backends.locmem import LocMemCache
    return not isinstance(caches["default"], (LocMemCache, DummyCache))


def _reap_dead_sync_job():
    """Состояние «идёт», а процесса синхронизации нет — снять «идёт» (баг №144)."""
    from fb2parser_core.sync_lock import _pid_alive

    state = sync_job.get()
    pid = state.get("pid")
    if state.get("running") and isinstance(pid, int) and not _pid_alive(pid):
        sync_job.update(running=False, error=str(_(
            "The synchronization process ended unexpectedly. Files already moved stay in "
            "the library; see the operation log.")))
        sync_job.finish()


@superuser_required
def sync_status(request):
    _reap_dead_sync_job()
    return _render_sync_status(sync_job.get())


@superuser_required
def sync_stop(request):
    if request.method != "POST":
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(["POST"])
    sync_stop_flag.set()
    return _render_sync_status(sync_job.get())


def _render_sync_status(state):
    return _render_job("fb2parser/sync_status.html", state)


@superuser_required
def log(request):
    return render(request, "fb2parser/log.html", _ctx("log", _("Log")))


@superuser_required
def search(request):
    return render(request, "fb2parser/search.html", _ctx("search", _("Metadata Search")))


@superuser_required
def new_books(request):
    return render(request, "fb2parser/new_books.html", _ctx("new_books", _("New Books")))


@superuser_required
def series_gaps(request):
    return render(request, "fb2parser/series_gaps.html", _ctx("series_gaps", _("Series with Gaps")))


# ── Дубли серий (opds_catalog/series_check.py, docs/series-duplicates.md) ─────

series_check_job = JobState("fb2parser:series_check", {
    "running": False, "done": False, "error": None, "processed": 0, "total": 0, "current": "",
})


def _run_series_check_thread(root):
    """Отчёт — в файл (_series_check_path): в кэше он может не поместиться,
    а из файла страница показывает последний отчёт без нового прогона."""
    import json

    from django import db
    from django.utils import timezone

    from opds_catalog import series_check as sc

    from .fb2parser_bridge import _series_check_cache_path, _series_check_path
    db.connections.close_all()
    try:
        report = sc.check(root, progress=lambda done, total, current: series_check_job.update(
            processed=done, total=total, current=current), cache_path=_series_check_cache_path())
        payload = {"created": timezone.now().isoformat(), "root": root, "report": report}
        tmp = _series_check_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, default=str)
        os.replace(tmp, _series_check_path())
        series_check_job.update(done=True, running=False)
    except Exception as exc:
        logging.getLogger(__name__).exception("series check failed")
        series_check_job.update(error=str(exc), running=False)
    finally:
        db.connections.close_all()


def _load_series_check():
    import json
    from datetime import datetime

    from opds_catalog import series_check as sc

    from .fb2parser_bridge import _series_check_path
    try:
        with open(_series_check_path(), encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, ValueError):
        return None
    report = payload["report"]
    for row in report["series"]:
        row["issue_labels"] = [str(sc.ISSUES[i]) for i in row["issues"] if i in sc.ISSUES]
        for e in row["extras"]:
            label, action = sc.KINDS.get(e["kind"], (e["kind"], ""))
            e["label"], e["action"], e["added"] = str(label), str(action), str(e["added"])[:10]
    kinds = [{"key": k, "label": str(label), "action": str(action), "count": report["kind_counts"].get(k, 0)}
             for k, (label, action) in sc.KINDS.items()]
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    conversions = SettingsManager(_config_path()).get_author_surname_conversions()
    for p in report["pseudonyms"]:
        p["options"], p["default"] = sc.alias_spellings(p["alias"], p["name"], p["folders"])
        p["merged_into"] = conversions.get(p["alias"], "")
    return {"created": datetime.fromisoformat(payload["created"]), "report": report,
            "kinds": [k for k in kinds if k["count"]]}


@superuser_required
def series_check(request):
    return render(request, "fb2parser/series_check.html", _ctx(
        "series_check", _("Series duplicates"),
        state=series_check_job.get(), pct=_job_pct(series_check_job.get()), last=_load_series_check(),
    ))


@superuser_required
@require_http_methods(["POST"])
def series_check_alias(request):
    """«Объединить» пару «псевдоним — имя» из отчёта: все написания автора →
    выбранное, в author_surname_conversions (app_settings.json). Дальше
    пайплайн (pass1/pass6) и синхронизация кладут книги под одно имя.
    Записи, указывавшие на объединённые написания, переводятся на выбранное —
    без цепочек «А → Б → В»."""
    from django.shortcuts import redirect
    from django.urls import reverse

    from fb2parser_core.settings_manager import SettingsManager
    from opds_catalog import series_check as sc

    from .fb2parser_bridge import _config_path
    alias = request.POST.get("alias", "").strip()
    name = request.POST.get("name", "").strip()
    folders = [f for f in request.POST.getlist("folders") if f.strip()]
    target = request.POST.get("target", "").strip()
    options, _default = sc.alias_spellings(alias, name, folders)
    if not alias or not name or target not in options:
        return HttpResponse(escape(_("Choose one of the offered spellings.")), status=400)
    variants = sc.alias_variants(alias, name, folders) - {target}
    sm = SettingsManager(_config_path())
    conversions = sm.get_author_surname_conversions()
    for key, value in list(conversions.items()):
        if value in variants:
            conversions[key] = target
    for v in variants:
        conversions[v] = target
    conversions.pop(target, None)
    sm.set_author_surname_conversions(conversions)
    from sopds_web_backend import activity
    activity.record(request, "alias_merged", change=f"{', '.join(sorted(variants))} → {target}")
    return redirect(reverse("fb2parser:series_check") + "#pseudonyms")


@superuser_required
@require_http_methods(["POST"])
def series_check_start(request):
    root = config.SOPDS_ROOT_LIB or ""
    if not root or not os.path.isdir(root):
        return HttpResponse('<div class="callout alert">' + escape(_("Library folder not found.")) + '</div>')
    if series_check_job.try_start():
        threading.Thread(target=_run_series_check_thread, args=(root,), daemon=True).start()
    return series_check_status(request)


@superuser_required
def series_check_status(request):
    """Пока идёт — прогресс (опрос каждые 2 с); готово — перезагрузить
    страницу, она покажет новый отчёт."""
    state = series_check_job.get()
    if state["running"]:
        return _render_job("fb2parser/series_check_status.html", state)
    if state["error"]:
        return HttpResponse('<div class="callout alert">' + escape(state["error"]) + '</div>')
    response = HttpResponse("")
    response["HX-Refresh"] = "true"
    return response


@superuser_required
def integrity(request):
    return render(request, "fb2parser/integrity.html", _ctx("integrity", _("FB2 Integrity Check")))


# ── Настройки FB2Parser ───────────────────────────────────────────────────────

# Описания показываются на странице настроек — переводятся при отрисовке.
_SETTINGS_LISTS = {
    'filename_blacklist': _lazy('Words/phrases that are never series names (genre terms etc.)'),
    'service_words': _lazy('Service words ignored when analysing file names'),
    'series_value_patterns': _lazy('Regex patterns that recognise series numbers (e.g. «том N», «книга N»)'),
    'abbreviations_preserve_case': _lazy('Abbreviations whose case is kept (СССР, РФ, США)'),
    'author_initials_and_suffixes': _lazy('Author suffixes/initials ignored when comparing (мл, ст, ср)'),
    'genre_category_words': _lazy('Series category words used to recognise the series type'),
    'male_names': _lazy("Male first names used to detect the author's gender"),
    'female_names': _lazy("Female first names used to detect the author's gender"),
    'no_series_folder_names': _lazy('Folder names meaning «no series» (Вне серий, Без серии, standalone)'),
    'variant_folder_keywords': _lazy('Words marking an alternative/draft version of a work (вариант, редакция, draft)'),
    'collection_keywords': _lazy('Words marking collections/anthologies/complete works (сборник, антология, лучшее)'),
    'special_series_values': _lazy('Series values kept as they are, without normalisation'),
    'series_folder_blacklist': _lazy('Folder names that are not series names (Разное, Рассказы, Без цикла)'),
    'series_folder_prefixes_to_strip': _lazy('Prefixes stripped from a folder name when taking the series from it'),
    'author_subfolder_collections': _lazy('Collection folders whose direct subfolders are always author folders'),
    'series_cleanup_patterns': _lazy('Regex patterns cut out of a series value during cleanup ((АСТ), (Эксмо) etc.)'),
    'publisher_prefixes': _lazy('Publisher series prefixes stripped from a series value (Серия «, Серия - )'),
    'translator_folder_prefixes': _lazy('Translation folder prefixes that are not author folders (Переводы)'),
    'genre_folder_prefixes': _lazy('Folders with genre/publisher prefixes — not author folders'),
    'author_folder_name_patterns': _lazy('Regex patterns that extract the author name from a folder name'),
    'system_folder_names': _lazy('Service folder names skipped while scanning (tmp, cache, covers)'),
    'writer_occupation_qids': _lazy('Wikidata QIDs of writing occupations — preferred when detecting gender'),
    'name_particles': _lazy('Particles of foreign names (де, ван, фон, ла) skipped when comparing'),
}


@superuser_required
def fb2parser_settings(request):
    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path, _csv_dir, _genres_path
    sm = SettingsManager(_config_path())

    if request.method == 'POST':
        sm.set_library_path(request.POST.get('library_path', '').strip())
        genres = request.POST.get('genres_file_path', '').strip()
        sm.set_genres_file_path(genres or _genres_path())
        lim = request.POST.get('folder_parse_limit', '').strip()
        if lim.isdigit():
            sm.set_folder_parse_limit(int(lim))
        sm.set_generate_csv(request.POST.get('generate_csv') == 'on')
        norm_folder = request.POST.get('normalizer_folder', '').strip()
        sm.set_normalizer_folder(norm_folder or _csv_dir())
        sm.save()
        from django.shortcuts import redirect as _redir
        from django.urls import reverse as _rev
        return _redir(_rev('fb2parser:fb2parser_settings') + '?saved=1')

    ctx = _ctx("settings", _("Settings"))
    ctx['saved'] = request.GET.get('saved') == '1'

    # Подставляем дефолты если пути не заданы
    genres_path = sm.get_genres_file_path()
    if not genres_path or genres_path in ('.', ''):
        genres_path = _genres_path()
        sm.set_genres_file_path(genres_path)
    norm_folder = sm.get_normalizer_folder()
    if not norm_folder:
        norm_folder = _csv_dir()
        sm.set_normalizer_folder(norm_folder)

    ctx['library_path']       = sm.get_library_path()
    ctx['genres_file_path']   = genres_path
    ctx['normalizer_folder']  = norm_folder
    ctx['folder_parse_limit'] = sm.get_folder_parse_limit()
    ctx['generate_csv']       = sm.get_generate_csv()
    ctx['lists_meta']         = list(_SETTINGS_LISTS.items())
    ctx['first_list_key']     = list(_SETTINGS_LISTS.keys())[0]
    ctx['lists_data']         = {k: sm.get_list(k) or [] for k in _SETTINGS_LISTS}
    ctx['conversions']        = sm.get_author_surname_conversions() or {}
    return render(request, "fb2parser/settings.html", ctx)


@superuser_required
def settings_list_op(request):
    """POST {key, value, action:'add'|'delete'} → JSON."""
    import json as _json
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        body = _json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'bad JSON'}, status=400)
    key    = body.get('key', '')
    value  = (body.get('value') or '').strip()
    action = body.get('action', '')
    if key not in _SETTINGS_LISTS:
        return JsonResponse({'error': 'unknown key'}, status=400)
    if not value:
        return JsonResponse({'error': 'empty value'}, status=400)

    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    sm = SettingsManager(_config_path())
    lst = list(sm.get_list(key) or [])
    if action == 'add':
        if value not in lst:
            lst.append(value)
            sm.set_list(key, lst)
    elif action == 'delete':
        lst = [x for x in lst if x != value]
        sm.set_list(key, lst)
    else:
        return JsonResponse({'error': 'unknown action'}, status=400)
    return JsonResponse({'ok': True, 'list': lst})


@superuser_required
def settings_conv_op(request):
    """POST {from_val, to_val?, action:'add'|'delete'} → JSON."""
    import json as _json
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        body = _json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'bad JSON'}, status=400)
    action   = body.get('action', '')
    from_val = (body.get('from_val') or '').strip()

    from fb2parser_core.settings_manager import SettingsManager

    from .fb2parser_bridge import _config_path
    sm = SettingsManager(_config_path())
    convs = dict(sm.get_author_surname_conversions() or {})

    if action == 'add':
        to_val = (body.get('to_val') or '').strip()
        if not from_val or not to_val:
            return JsonResponse({'error': 'both fields required'}, status=400)
        convs[from_val] = to_val
        sm.set_author_surname_conversions(convs)
    elif action == 'delete':
        if not from_val:
            return JsonResponse({'error': 'from_val required'}, status=400)
        convs.pop(from_val, None)
        sm.set_author_surname_conversions(convs)
    else:
        return JsonResponse({'error': 'unknown action'}, status=400)
    return JsonResponse({'ok': True, 'conversions': convs})


# ═══════════════════════════════════════════════════════════════════════════
# «Входящие» автосинхронизации — docs/watch-folder-autosync-design.md
# ═══════════════════════════════════════════════════════════════════════════

inbox_job = JobState("fb2parser:inbox", {
    "running": False, "done": False, "kind": "", "batch": "", "current": "", "log": [],
    "status": "", "error": "", "mode": "", "moved": 0, "pending": 0, "kept": 0, "removed": 0,
})

_INBOX_BLOCKERS = {
    "no_signal": _lazy("no genre signals at all"),
    "low_share": _lazy("the genre votes are split"),
    "low_score": _lazy("the genre signals are too weak"),
    "no_anchor": _lazy("new batch: nothing in the library to rely on yet"),
    "assign_failed": _lazy("could not write the genre into the file"),
    "sync_kept": _lazy("kept by the synchronization (author check or series genre conflict)"),
}

_INBOX_SIGNALS = {
    "series": _lazy("series in the library"),
    "pub": _lazy("publisher series"),
    "codes": _lazy("genre codes"),
    "profile": _lazy("author profile"),
    "batch": _lazy("whole batch"),
}


def _inbox_genre_choices(svc):
    """Жанры для выбора: дерево жанров, затем жанровые папки библиотеки,
    которых нет в дереве (их тоже выбирал пользователь)."""
    from fb2parser_core.library_memory import NO_GENRE_FOLDER
    names = list(svc.gm.all_genre_names())
    library = svc.settings.get_library_path()
    if library and os.path.isdir(library):
        extra = sorted(e.name for e in os.scandir(library)
                       if e.is_dir() and e.name not in names and e.name != NO_GENRE_FOLDER)
        names += extra
    return names


def _inbox_blocker_detail(u):
    """Почему не решено автоматически — подробно, для строки «Входящих»
    (2026-11-26: «93% Фантастика, а не разложено — почему?»)."""
    totals = {}
    for key, w in (u.signals or {}).items():
        genre = key.partition(":")[2]
        totals[genre] = totals.get(genre, 0.0) + w
    codes = ", ".join(u.codes or [])
    if u.blocker == "no_anchor":
        if codes:
            return _("%(genre)s %(share)s%%, but there is nothing to rely on: no series of this author "
                     "in the library, no known publisher series, and the genre codes of the book "
                     "(%(codes)s) do not reliably mean one genre.") % {
                "genre": u.genre, "share": round((u.share or 0) * 100), "codes": codes}
        return _("%(genre)s %(share)s%%, but there is nothing to rely on: no series of this author "
                 "in the library, no known publisher series, and the book has no genre codes.") % {
            "genre": u.genre, "share": round((u.share or 0) * 100)}
    if u.blocker == "low_share" and totals:
        whole = sum(totals.values()) or 1.0
        split = ", ".join(f"{g} {round(w / whole * 100)}%"
                          for g, w in sorted(totals.items(), key=lambda kv: -kv[1])[:3])
        return _("The votes are split: %(split)s.") % {"split": split}
    if u.blocker == "low_score" and totals:
        return _("Even the leader has too few votes: %(genre)s — %(score)s.") % {
            "genre": u.genre, "score": f"{max(totals.values()):.1f}"}
    if u.blocker == "no_signal":
        if codes:
            return _("The genre codes of the book (%(codes)s) are not known to the library yet, "
                     "and neither its series nor its author is in the library.") % {"codes": codes}
        return _("The book has no genre codes, and neither its series nor its author is in the library.")
    return ""


def _inbox_signal_text(signals):
    shown = sorted(((w, k) for k, w in signals.items() if w >= 0.5), reverse=True)[:3]
    parts = []
    for w, key in shown:
        kind, _sep, genre = key.partition(":")
        parts.append(f"{_INBOX_SIGNALS.get(kind, kind)} → {genre} ({w:.1f})")
    return "; ".join(parts)


def _inbox_run_view(run):
    """Запуск из журнала — для итогов во «Входящих»: время, длительность, цифры."""
    from datetime import datetime
    s = run["summary"]
    notes = s.get("notes") or {}
    view = {"mode": run["mode"], "status": run["status"], "s": s, "has_details": "series" in s,
            "reconciliation": len(notes.get("reconciliation_notes") or []),
            "genre_conflicts": len(notes.get("genre_conflict_notes") or []),
            "unknown_genres": len(notes.get("unknown_genre_notes") or []),
            "text_duplicates": notes.get("text_duplicate_notes") or [],
            "library_inside": notes.get("library_inside_notes") or []}
    if s.get("moved_present") is not None:   # с v2.52.001: что стало с перенесёнными после компиляции
        view["in_compilations"] = max(0, (s.get("moved") or 0) - s["moved_present"])
    try:
        started = datetime.fromisoformat(run["started"])
        finished = datetime.fromisoformat(run["finished"]) if run.get("finished") else None
    except (TypeError, ValueError):
        started = finished = None
    view["at"] = finished or started
    seconds = int((finished - started).total_seconds()) if started and finished else None
    view["minutes"], view["seconds"] = (divmod(seconds, 60) if seconds is not None else (None, None))
    return view


@superuser_required
def inbox(request):
    from .fb2parser_bridge import get_autosync_service
    svc = get_autosync_service()
    batches = svc.inbox()
    for b in batches:
        for u in b.units:
            u.blocker_text = _INBOX_BLOCKERS.get(u.blocker, u.blocker)
            u.blocker_detail = _inbox_blocker_detail(u)
            u.signal_text = _inbox_signal_text(u.signals)
            u.title = u.series or (os.path.basename(u.files[0]) if len(u.files) == 1 else "")
    last = svc.journal.last_run(modes=("dry_run", "auto"))
    if last:
        try:
            last["totals"] = json.loads(last.get("summary") or "{}")
        except ValueError:
            last["totals"] = {}
    plan = svc.dry_run_plan()
    runs = [_inbox_run_view(r) for r in svc.journal.recent_runs(10)]
    state = inbox_job.get()
    if state.get("done") and not state.get("running"):
        inbox_job.reset()  # итог прошлой задачи показываем один раз
    # идёт решение по порции, которая есть на странице, — прогресс опрашивает её статус
    # (рядом с заголовком), общий наверху обновляется вместе с ним
    batch_polls = bool(state.get("running") and state.get("kind") == "decide"
                       and any(b.name == state.get("batch") for b in batches))
    from .fb2parser_bridge import index_build_view
    return render(request, "fb2parser/inbox.html", _ctx(
        "inbox", _("Inbox"), batches=batches, genres=_inbox_genre_choices(svc),
        autosync=svc.cfg, last_run=last, plan=plan, runs=runs, state=state,
        batch_polls=batch_polls, index_build=index_build_view(),
    ))


def _run_inbox_thread(kind, batch=None, choices=None, only=None, replace=None):
    from django import db

    from .fb2parser_bridge import get_autosync_service
    db.connections.close_all()
    try:
        log = []

        def progress(msg):
            log.append(msg)
            inbox_job.update(current=msg, log=log[-50:])

        svc = get_autosync_service()
        res = (svc.run(progress=progress) if kind == "run"
               else svc.decide(batch, choices or {}, progress=progress, only=only, replace=replace))
        inbox_job.update(done=True, running=False, status=res.status, error=res.error, mode=res.mode,
                         moved=len(res.moved), pending=res.pending, kept=res.kept, removed=res.removed)
    except Exception as exc:
        logging.getLogger(__name__).exception("inbox job failed")
        inbox_job.update(done=True, running=False, status="error", error=str(exc))
    finally:
        db.connections.close_all()
        inbox_job.finish()


def _render_inbox_status(state, slot=""):
    """Статус задачи «Входящих»: общий (наверху) или порции slot — рядом с её
    заголовком, вместе с общим (hx-swap-oob), чтобы прогресс был виден у
    порции внизу страницы и наверху."""
    slot = slot if str(slot).isdigit() else ""
    return _render_job("fb2parser/inbox_status.html", state, slot=slot, top_oob=bool(slot))


@superuser_required
@require_http_methods(["POST"])
def inbox_run(request):
    """«Обработать сейчас»: запуск автосинхронизации вне расписания."""
    if not inbox_job.try_start(kind="run"):
        return _render_inbox_status(inbox_job.get())
    threading.Thread(target=_run_inbox_thread, args=("run",), daemon=True).start()
    return _render_inbox_status(inbox_job.get())


@superuser_required
@require_http_methods(["POST"])
def inbox_decide(request):
    """Решение по порции: жанр каждой выбранной единицы → синхронизация."""
    batch = request.POST.get("batch", "")
    slot = request.POST.get("slot", "")
    choices = {k[len("unit_"):]: v.strip() for k, v in request.POST.items() if k.startswith("unit_") and v.strip()}
    if not batch or not choices:
        return _render_job("fb2parser/inbox_status.html", {
            "done": True, "status": "error", "error": _("Choose a genre for at least one book.")},
            slot=slot if slot.isdigit() else "")
    if not inbox_job.try_start(kind="decide", batch=batch, current=batch):
        running = inbox_job.get()
        if running.get("running") and running.get("kind") == "decide" and running.get("batch") == batch:
            return _render_inbox_status(running, slot)  # повторное нажатие — прогресс той же порции
        return _render_job("fb2parser/inbox_status.html", {"done": True, "status": "busy"},
                           slot=slot if slot.isdigit() else "")
    threading.Thread(target=_run_inbox_thread, args=("decide", batch, choices), daemon=True).start()
    return _render_inbox_status(inbox_job.get(), slot)


def _reconcile_unit(svc, rel):
    """Единица «Входящих» с этой книгой на «сверке автора» — (порция,
    единица, путь книги в точности как в единице)."""
    want = rel.replace("\\", "/")
    for b in svc.inbox():
        for u in b.units:
            for f in u.files if u.reconcile else ():
                if f.replace("\\", "/") == want:
                    return b, u, f
    return None, None, None


@superuser_required
@require_http_methods(["GET", "POST"])
def inbox_reconcile(request):
    """«Сверка автора» во «Входящих»: GET — сравнение пришедшей книги с книгой
    библиотеки (что показать до решения), POST action=delete — удалить
    пришедшую, action=move — перенести её в библиотеку отдельной книгой
    (синхронизация с жанром единицы, только эта книга)."""
    from .fb2parser_bridge import get_autosync_service
    svc = get_autosync_service()
    data = request.GET if request.method == "GET" else request.POST
    rel, slot = data.get("file", ""), data.get("slot", "")
    slot = slot if slot.isdigit() else ""
    if request.method == "GET":
        _batch, unit, _f = _reconcile_unit(svc, rel)
        info = svc.reconcile_info(rel, genre=unit.genre if unit else "")
        return render(request, "fb2parser/inbox_reconcile.html", {
            "info": info, "file": rel, "slot": slot,
            "genre": (unit.genre if unit else "") or (info["note"].get("genre") if info else ""),
        })

    action = request.POST.get("action", "")
    if action not in ("delete", "move", "replace"):
        from django.http import HttpResponseBadRequest
        return HttpResponseBadRequest("unknown action")
    state = inbox_job.get()
    if state.get("running"):
        return render(request, "fb2parser/inbox_reconcile.html", {"result": "busy", "file": rel})
    from sopds_web_backend import activity
    if action == "delete":
        ok = svc.reconcile_delete(rel)
        if ok:
            activity.record(request, "inbox_reconciled", decision="delete", book=os.path.basename(rel))
        return render(request, "fb2parser/inbox_reconcile.html",
                      {"result": "deleted" if ok else "gone", "file": rel})
    batch, unit, source = _reconcile_unit(svc, rel)
    genre = unit.genre if unit else ""
    replace = svc.reconcile_replacement(rel) if action == "replace" and unit and genre else None
    if unit is None or not genre or (action == "replace" and not replace) or (
            action == "move" and not svc.reconcile_allow_move(rel)):
        return _render_job("fb2parser/inbox_status.html", {
            "done": True, "status": "error",
            "error": _("This book is no longer waiting for an author check.") if unit is None or genre
            else _("The book has no genre: choose one in the row and synchronize the batch.")}, slot=slot)
    if not inbox_job.try_start(kind="decide", batch=batch.name, current=rel):
        return _render_job("fb2parser/inbox_status.html", {"done": True, "status": "busy"}, slot=slot)
    activity.record(request, "inbox_reconciled", decision=action, book=os.path.basename(rel), genre=genre)
    threading.Thread(target=_run_inbox_thread, args=("decide", batch.name, {unit.uid: genre}, [source], replace),
                     daemon=True).start()
    return _render_inbox_status(inbox_job.get(), slot)


@superuser_required
def inbox_status(request):
    return _render_inbox_status(inbox_job.get(), request.GET.get("slot", ""))
