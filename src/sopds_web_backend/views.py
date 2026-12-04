import logging
import re
import threading
from random import randint
from typing import Any
from urllib.parse import urlencode

from django.contrib.auth import REDIRECT_FIELD_NAME, authenticate, login, logout
from django.contrib.auth.decorators import user_passes_test
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Case, IntegerField, Q, When
from django.http import (
    HttpResponse,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.context_processors import csrf
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views.decorators.http import require_http_methods
from django.views.decorators.vary import vary_on_headers

from fb2parser_web.job_state import JobState
from opds_catalog import visibility
from opds_catalog.models import (
    Author,
    Book,
    Catalog,
    Counter,
    Genre,
    Series,
    bookshelf,
    bseries,
    lang_menu,
)
from opds_catalog.services import (
    authors_services,
    book_services,
    catalog_services,
    genre_services,
    series_services,
)
from opds_catalog.services.catalog_services import DUMMY_CATALOG
from opds_catalog.sopds_config import sopds_cfg as config
from opds_catalog.utils import to_int
from sopds_web_backend.password_rules import current_password_error

logger = logging.getLogger(__name__)

# ── Состояние сканирования SOPDS (общий кэш — виден всем worker-процессам) ───
sopds_scan_job = JobState("sopds:scan", {"running": False, "done": False, "error": None,
                                        "stage": "", "autosync": None})


def _record_scan(scanner, trigger, user_id=None):
    """Итог сканирования библиотеки — в журнал (система; вручную — кто запустил)."""
    from . import activity
    activity.record_operation("scan_finished", user_id, channel="web" if user_id else "system",
                              ok=not scanner.bad_books, trigger=trigger,
                              totals=activity.totals({"added": scanner.books_added, "deleted": scanner.books_deleted,
                                                      "bad": scanner.bad_books}))


def _run_sopds_scan():
    import logging
    import traceback as _tb

    from django import db

    from opds_catalog.sopds_config import sopds_cfg as _cfg
    from opds_catalog.sopdscan import opdsScanner
    db.connections.close_all()
    root = _cfg.SOPDS_ROOT_LIB
    sopds_scan_job.update(running=True, done=False, error=None,
                           root=root, added=0, bad=0, deleted=0,
                           first_error=None, stage="", autosync=None)

    # Capture first error from scanner logger
    _first_err = []
    class _ErrCapture(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR and not _first_err:
                _first_err.append(self.format(record))
    _handler = _ErrCapture()
    _log = logging.getLogger("scanner")
    _log.addHandler(_handler)

    try:
        # Как плановый скан: сначала автосинхронизация папки наблюдения
        # (книги попадут в этот же скан), Telegram — после скана.
        from opds_catalog.autosync_hooks import notify_autosync, run_autosync, summary
        sopds_scan_job.update(stage="autosync")
        autosync = run_autosync()
        sopds_scan_job.update(stage="scan", autosync=summary(autosync))
        scanner = opdsScanner()
        scanner.scan_all()
        Counter.objects.update_known_counters()
        Counter.objects.update("manual_scan", scanner.books_added)
        sopds_scan_job.update(
            running=False, done=True, error=None,
            added=scanner.books_added,
            bad=scanner.bad_books,
            deleted=scanner.books_deleted,
            first_error=_first_err[0] if _first_err else None,
        )
        _record_scan(scanner, "manual", sopds_scan_job.get().get("started_by"))
        if scanner.books_added:
            from opds_catalog.ratings_fetchers import poke_fetchers_for_new_books
            poke_fetchers_for_new_books()
        notify_autosync(autosync)
    except Exception as e:
        sopds_scan_job.update(
            running=False, done=True,
            error=str(e), traceback=_tb.format_exc(),
            first_error=_first_err[0] if _first_err else None,
        )
        from . import activity
        activity.record_operation("scan_finished", sopds_scan_job.get().get("started_by"), channel="web", ok=False,
                                  trigger="manual", error=str(e))
    finally:
        _log.removeHandler(_handler)
        sopds_scan_job.finish()


def sopds_login(function=None, redirect_field_name=REDIRECT_FIELD_NAME, url=None):
    actual_decorator = user_passes_test(
        lambda u: u.is_authenticated,
        login_url=reverse_lazy(url),
        redirect_field_name=redirect_field_name,
    )
    if function:
        return actual_decorator(function)
    return actual_decorator


def sopds_admin(function=None, redirect_field_name=REDIRECT_FIELD_NAME, url="web:login"):
    """Требует роль «Суперпользователь» (is_superuser; «admin» — только имя
    учётной записи, не роль)."""
    actual_decorator = user_passes_test(
        lambda u: u.is_authenticated and u.is_superuser,
        login_url=reverse_lazy(url),
        redirect_field_name=redirect_field_name,
    )
    if function:
        return actual_decorator(function)
    return actual_decorator


def _extract_input_parameters(request) -> dict[str, str]:
    args = {}
    args["searchtype"] = request.GET.get("searchtype", "m")
    args["searchterms"] = request.GET.get("searchterms", "")
    args["searchterms0"] = request.GET.get("searchterms0")
    args["page_num"] = request.GET.get("page")
    # Не "user": это перекрыло бы request.user в шаблонах (context processor
    # auth) — шапка решала бы, что пользователь не вошёл, и показывала «Login».
    args["username"] = request.user.username
    return args


# Create your views here.
@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def SearchBooksView(request):
    """Диспетчер для обработки параемтров запроса книг."""
    SOPDS_AUTH = config.SOPDS_AUTH
    args = {}
    args.update(csrf(request))
    if request.GET:
        args.update(_extract_input_parameters(request))

        # Пользователь, а не args["username"] (это имя для крошек): по нему
        # фильтруется видимость книг.
        books = book_services.search_book(
            args["searchtype"], args["searchterms"], args["searchterms0"], request.user
        )
        book_url = reverse("web:book")
        _books_root = {"label": _("Books"), "url": book_url}

        if args["searchtype"] in ("m", "b"):
            if args["searchtype"] == "b":
                lang_code = to_int(request.GET.get("lang"), 0)
                lang_label = lang_menu.get(lang_code, _("Select"))
                back_url = f"{book_url}?lang={lang_code}" if lang_code else f"{book_url}?lang=0"
                args["breadcrumbs"] = [
                    _books_root,
                    {"label": lang_label, "url": back_url},
                    {"label": args["searchterms"], "url": ""},
                ]
            else:
                args["breadcrumbs"] = [
                    _books_root,
                    {"label": _("Search by title"), "url": ""},
                    {"label": args["searchterms"], "url": ""},
                ]
            args["searchobject"] = "title"

        elif args["searchtype"] == "a":
            aname = authors_services.get_author_name(id=args["searchterms"], user=request.user)
            args["breadcrumbs"] = [_books_root, {"label": _("Search by author"), "url": ""}, {"label": aname, "url": ""}]
            args["searchobject"] = "author"

        # Поиск книг по серии
        elif args["searchtype"] == "s":
            ser = series_services.get_series_name(args["searchterms"], user=request.user)
            args["breadcrumbs"] = [_books_root, {"label": _("Search by series"), "url": ""}, {"label": ser, "url": ""}]
            args["searchobject"] = "series"

        # Поиск книг по жанру
        elif args["searchtype"] == "g":
            genre_url = reverse("web:genre")
            genres_root = {"label": _("Genres"), "url": genre_url}
            try:
                # Название — только жанра с видимыми книгами: иначе по номеру
                # видно имя папки или жанра чужой закрытой библиотеки.
                genre = visibility.visible_genres(request.user).get(id=args["searchterms"])
                section = genre.section
                subsection = genre.subsection
                crumbs = [genres_root, {"label": section, "url": ""}]
                if subsection.strip() and subsection.lower() != section.lower():
                    # Раздел — ссылкой назад к его поджанрам.
                    crumbs[1]["url"] = f"{genre_url}?section={genre.id}"
                    crumbs.append({"label": subsection, "url": ""})
                args["breadcrumbs"] = crumbs
            except Exception:
                args["breadcrumbs"] = [genres_root]

            args["searchobject"] = "genre"

        # Поиск книг на книжной полке
        elif args["searchtype"] == "u":
            # if config.SOPDS_AUTH:
            if SOPDS_AUTH:
                # Книги, к которым доступ отозван, с полки скрываются (запись
                # полки остаётся — вернётся доступ, вернётся и книга).
                books = visibility.restrict_books(
                    Book.objects.filter(bookshelf__user=request.user), request.user
                ).order_by("-bookshelf__readtime")
                args["breadcrumbs"] = [
                    _books_root,
                    {"label": _("Bookshelf"), "url": ""},
                    {"label": args["username"], "url": ""},
                ]
            else:
                books = Book.objects.filter(id=0)
                args["breadcrumbs"] = [_books_root, {"label": _("Bookshelf"), "url": ""}]
            args["searchobject"] = "title"
            args["isbookshelf"] = 1

        # Поиск дубликатов для книги
        elif args["searchtype"] == "d":
            book_id = to_int(args["searchterms"], 0)
            mbook = visibility.get_visible_book_or_404(request.user, book_id)
            books = visibility.restrict_books(
                Book.objects.filter(title=mbook.title, authors__in=mbook.authors.all())
                .exclude(id=book_id)
                .distinct(), request.user
            ).order_by("-docdate")
            args["breadcrumbs"] = [_books_root, {"label": _("Doubles for book"), "url": ""}, {"label": mbook.title, "url": ""}]
            args["searchobject"] = "title"

        # Книги, добавленные в этот день (ссылки «Новостей» на главной)
        elif args["searchtype"] == "n":
            from datetime import date

            from django.utils.formats import date_format
            try:
                day_label = date_format(date.fromisoformat(args["searchterms"]), "j E Y")
            except ValueError:
                day_label = args["searchterms"]
            args["breadcrumbs"] = [{"label": _("News"), "url": reverse("web:news")},
                                   {"label": _("Added on %(day)s") % {"day": day_label}, "url": ""}]
            if args["searchterms0"]:
                args["breadcrumbs"].append({"label": args["searchterms0"], "url": ""})
            args["searchobject"] = "title"

        # Поиск книги по ID
        elif args["searchtype"] == "i":
            book_id = to_int(args["searchterms"], 0)
            books = visibility.visible_books(request.user).filter(id=book_id)
            try:
                args["breadcrumbs"] = [_books_root, {"label": books[0].title, "url": ""}]
            except IndexError:
                args["breadcrumbs"] = [_books_root]
            args["searchobject"] = "title"

        page_num = to_int(args.get("page_num"), 1)
        items, op = book_services.paginated_book_content(
            books,
            page_num,
            search_doubles=(args["searchtype"] != "d"),
            user=request.user,
            auth_enabled=SOPDS_AUTH,
        )

        args["paginator"] = op
        args["searchterms"] = args["searchterms"]
        args["searchtype"] = args["searchtype"]
        args["books"] = items
        args["current"] = "search"
        args["cache_id"] = "%s:%s:%s" % (
            args["searchterms"],
            args["searchtype"],
            op["number"],
        )

    return render(request, "sopds_books.html", args)


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def SearchSeriesView(request):
    # Read searchtype, searchterms, searchterms0, page from form
    args = {}
    args.update(csrf(request))

    if request.GET:
        searchtype = request.GET.get("searchtype", "m")
        searchterms = request.GET.get("searchterms", "")
        page_num = int(request.GET.get("page", "1"))
        page_num = page_num if page_num > 0 else 1

        series = series_services.search_series(searchtype, searchterms, user=request.user)

        # Создаем результирующее множество
        paginator = Paginator(series, config.SOPDS_MAXITEMS)
        try:
            page = paginator.page(page_num)
        except (EmptyPage, PageNotAnInteger):
            page = paginator.page(paginator.num_pages)
        items = []
        for row in page.object_list:
            p = {
                "id": row.id,
                "ser": row.ser,
                "lang_code": row.lang_code,
                "book_count": row.count_book,
            }
            items.append(p)

        args["paginator"] = {
            "num_pages": paginator.num_pages,
            "has_previous": page.has_previous(),
            "has_next": page.has_next(),
            "previous_page_number": page.previous_page_number()
            if page.has_previous()
            else 1,
            "next_page_number": page.next_page_number()
            if page.has_next()
            else paginator.num_pages,
            "number": page.number,
            "page_range": list(paginator.page_range),
        }
        args["searchterms"] = searchterms
        args["searchtype"] = searchtype
        args["series"] = items
        args["searchobject"] = "series"
        args["current"] = "search"
        series_url = reverse("web:series")
        lang_code = to_int(request.GET.get("lang"), 0)
        lang_label = lang_menu.get(lang_code, _("Select"))
        back_url = f"{series_url}?lang={lang_code}" if lang_code else f"{series_url}?lang=0"
        args["breadcrumbs"] = [
            {"label": _("Series"), "url": f"{series_url}?lang=0"},
            {"label": lang_label, "url": back_url},
            {"label": searchterms, "url": ""},
        ]
        args["cache_id"] = "%s:%s:%s" % (searchterms, searchtype, page.number)

    return render(request, "sopds_series.html", args)


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def SearchAuthorsView(request):
    # Read searchtype, searchterms, searchterms0, page from form
    args = {}
    args.update(csrf(request))

    if request.GET:
        searchtype = request.GET.get("searchtype", "m")
        searchterms = request.GET.get("searchterms", "")
        page_num = int(request.GET.get("page", "1"))
        page_num = page_num if page_num > 0 else 1

        authors = authors_services.search_authors_with_counts(searchtype, searchterms, user=request.user)
        paginator = Paginator(authors, config.SOPDS_MAXITEMS)
        try:
            page = paginator.page(page_num)
        except (EmptyPage, PageNotAnInteger):
            page = paginator.page(paginator.num_pages)
        items = []

        for row in page.object_list:
            p = {
                "id": row.id,
                "full_name": row.full_name,
                "lang_code": row.lang_code,
                "book_count": row.book_count,
            }
            items.append(p)

        args["paginator"] = {
            "num_pages": paginator.num_pages,
            "has_previous": page.has_previous(),
            "has_next": page.has_next(),
            "previous_page_number": page.previous_page_number()
            if page.has_previous()
            else 1,
            "next_page_number": page.next_page_number()
            if page.has_next()
            else paginator.num_pages,
            "number": page.number,
            "page_range": list(paginator.page_range),
        }
        args["searchterms"] = searchterms
        args["searchtype"] = searchtype
        args["authors"] = items
        args["searchobject"] = "author"
        args["current"] = "search"
        author_url = reverse("web:author")
        lang_code = to_int(request.GET.get("lang"), 0)
        lang_label = lang_menu.get(lang_code, _("Select"))
        back_url = f"{author_url}?lang={lang_code}" if lang_code else author_url
        args["breadcrumbs"] = [
            {"label": _("Authors"), "url": author_url},
            {"label": lang_label, "url": back_url},
            {"label": searchterms, "url": ""},
        ]
        args["cache_id"] = "%s:%s:%s" % (searchterms, searchtype, page.number)

    return render(request, "sopds_authors.html", args)


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def CatalogsView(request):
    args = {}

    if request.GET:
        cat_id = request.GET.get("cat", None)
        page_num = int(request.GET.get("page", "1"))
    else:
        cat_id = None
        page_num = 1

    # Папка, в которой нет видимых пользователю книг, — как несуществующая
    # (имя папки — имя автора; цепочка родителей видимой папки видима сама).
    cat = (catalog_services.get_by_id(cat_id, user=request.user) if cat_id is not None
           else catalog_services.get_root())
    if cat is DUMMY_CATALOG:
        cat = None

    items, op = catalog_services.paginated_catalog_content(
        cat or DUMMY_CATALOG,
        page_num,
        config.SOPDS_MAXITEMS,
        user=request.user,
        auth_enabled=config.SOPDS_AUTH,
    )

    args["paginator"] = op
    args["items"] = items
    args["cat_id"] = cat_id
    args["current"] = "catalog"

    catalog_url = reverse("web:catalog")
    cat_path = []
    cat_ptr = cat
    if cat_ptr:
        while cat_ptr.parent:
            cat_path.insert(0, cat_ptr)
            cat_ptr = cat_ptr.parent
    # cat_path = [intermediate..., current_cat]; last item = current page (no link, id=-1)
    breadcrumbs_list = []
    for i, c in enumerate(cat_path):
        breadcrumbs_list.append((c.cat_name, -1 if i == len(cat_path) - 1 else c.id))
    args["breadcrumbs_cat"] = breadcrumbs_list
    args["breadcrumbs"] = [{"label": _("Catalogs"), "url": catalog_url if cat_id else ""}]
    args["cache_id"] = "%s:%s:%s" % (args["current"], cat_id, op["number"])

    return render(request, "sopds_catalogs.html", args)


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def BooksView(request):
    args = {}
    book_url = reverse("web:book")

    if "lang" not in request.GET:
        args["breadcrumbs"] = [{"label": _("Books"), "url": ""}]
        args["lang_menu"] = lang_menu
        args["picker_url"] = book_url
        args["current"] = "book"
        return render(request, "sopds_langpicker.html", args)

    lang_code = to_int(request.GET.get("lang"))
    chars = request.GET.get("chars", "")

    length = len(chars) + 1

    items = book_services.find_books_by_template(chars, length, lang_code, user=request.user)

    args["items"] = items
    args["current"] = "book"
    args["lang_code"] = lang_code
    crumbs: list[dict[str, Any]] = [{"label": _("Books"), "url": book_url}]
    if chars:
        crumbs.append({"label": lang_menu[lang_code], "url": f"{book_url}?lang={lang_code}"})
        crumbs.append({"label": chars, "url": ""})
    else:
        crumbs.append({"label": lang_menu[lang_code], "url": ""})
    args["breadcrumbs"] = crumbs
    args["cache_id"] = "%s:%s:%s" % (args["current"], lang_code, chars)

    return render(request, "sopds_selectbook.html", args)


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def AuthorsView(request):
    args = {}
    author_url = reverse("web:author")

    if "lang" not in request.GET:
        args["breadcrumbs"] = [{"label": _("Authors"), "url": ""}]
        args["lang_menu"] = lang_menu
        args["picker_url"] = author_url
        args["current"] = "author"
        return render(request, "sopds_langpicker.html", args)

    lang_code = to_int(request.GET.get("lang"))
    chars = request.GET.get("chars", "")

    length = len(chars) + 1

    items = authors_services.find_authors_by_template(chars, length, lang_code, user=request.user)

    args["items"] = items
    args["current"] = "author"
    args["lang_code"] = lang_code
    crumbs: list[dict[str, Any]] = [{"label": _("Authors"), "url": author_url}]
    if chars:
        crumbs.append({"label": lang_menu[lang_code], "url": f"{author_url}?lang={lang_code}"})
        crumbs.append({"label": chars, "url": ""})
    else:
        crumbs.append({"label": lang_menu[lang_code], "url": ""})
    args["breadcrumbs"] = crumbs
    args["cache_id"] = "%s:%s:%s" % (args["current"], lang_code, chars)

    return render(request, "sopds_selectauthor.html", args)


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def SeriesView(request):
    args = {}

    if request.GET:
        lang_code = int(request.GET.get("lang", "0"))
        chars = request.GET.get("chars", "")
    else:
        lang_code = 0
        chars = ""

    length = len(chars) + 1

    items = series_services.get_series(chars, length, lang_code, user=request.user)

    args["items"] = items
    args["current"] = "series"
    args["lang_code"] = lang_code
    series_url = reverse("web:series")
    crumbs: list[dict[str, Any]] = [{"label": _("Series"), "url": f"{series_url}?lang=0"}]
    if chars:
        crumbs.append({"label": lang_menu[lang_code], "url": f"{series_url}?lang={lang_code}"})
        crumbs.append({"label": chars, "url": ""})
    else:
        crumbs.append({"label": lang_menu[lang_code], "url": ""})
    args["breadcrumbs"] = crumbs
    args["cache_id"] = "%s:%s:%s" % (args["current"], lang_code, chars)

    return render(request, "sopds_selectseries.html", args)


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def GenresView(request):
    args = {}

    if request.GET:
        section_id = to_int(request.GET.get("section"))
    else:
        section_id = 0

    genre_url = reverse("web:genre")
    if section_id == 0:
        items = genre_services.get_genres(user=request.user)
        args["breadcrumbs"] = [{"label": _("Genres"), "url": ""}]
    else:
        section = genre_services.get_genre_section(section_id, user=request.user)
        items = list(genre_services.get_genre_details(section_id, user=request.user))
        # Раздел с одним поджанром, который ничего не уточняет (пустой — жанр по
        # папке библиотеки, — или совпадает с разделом), — сразу список книг,
        # без промежуточной страницы из одной строки.
        if len(items) == 1 and items[0]["subsection"].strip().lower() in ("", section.lower()):
            return redirect(
                reverse("web:searchbooks") + f"?searchtype=g&searchterms={items[0]['id']}"
            )
        args["breadcrumbs"] = [
            {"label": _("Genres"), "url": genre_url},
            {"label": section, "url": ""},
        ]

    args["items"] = items
    args["current"] = "genre"
    args["parent_id"] = section_id
    args["cache_id"] = "%s:%s" % (args["current"], section_id)

    return render(request, "sopds_selectgenres.html", args)


SUGGEST_LIMIT = 30


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
def SearchSuggestView(request):
    """Подсказки для строки поиска через htmx."""
    if request.method == "POST":
        q = request.POST.get("searchterms", "").strip()
        search_type = request.POST.get("type", "title")
    elif request.method == "GET":
        q = request.GET.get("searchterms", "").strip()
        search_type = request.GET.get("type", "title")
    else:
        return HttpResponseNotAllowed(["GET", "POST"])

    logger.info(f"Suggestion request '{q}' type '{search_type}'")

    if len(q) < 2:
        logger.info("suggestion query too short")
        return HttpResponse("")

    # Те же варианты, что найдёт поиск по Enter (вхождение в любом месте, как
    # searchtype=m), а не только начинающиеся с введённого; начинающиеся —
    # первыми. Внизу — «Все результаты (N)» на полный список.
    up = q.upper()
    if search_type == "title":
        # Книги — по словам в названии или в имени файла (как поиск по Enter);
        # начинающиеся с введённого («Автор - …» или название) — первыми.
        from opds_catalog.services.book_services import title_or_filename_match
        qs = visibility.visible_books(request.user).filter(title_or_filename_match(q))
        total = qs.count()
        ordered = qs.annotate(_prefix=Case(When(Q(search_filename__startswith=up) | Q(search_title__startswith=up),
                                                then=0), default=1, output_field=IntegerField())
                              ).order_by("_prefix", "search_filename")
        items, seen = [], set()
        for book in ordered[:SUGGEST_LIMIT * 3]:   # одно имя бывает у нескольких файлов
            if book.display_title not in seen:
                seen.add(book.display_title)
                items.append(book)
            if len(items) == SUGGEST_LIMIT:
                break
        return render(request, "sopds_search_suggestions.html",
                      {"items": items, "search_type": search_type, "total": total, "q": q,
                       "all_url": f"{reverse('web:searchbooks')}?{urlencode({'searchtype': 'm', 'searchterms': q})}"})
    elif search_type == "author":
        field, qs, all_url = ("search_full_name", visibility.visible_authors(request.user, Author.objects.all()),
                              "web:searchauthors")
    elif search_type == "series":
        field, qs, all_url = "search_ser", visibility.visible_series(request.user, Series.objects.all()), "web:searchseries"
    else:
        return render(request, "sopds_search_suggestions.html", {"items": [], "search_type": search_type})
    qs = qs.filter(**{f"{field}__contains": up})
    total = qs.count()
    ordered = qs.annotate(_prefix=Case(When(**{f"{field}__startswith": up}, then=0), default=1,
                                       output_field=IntegerField())).order_by("_prefix", field)
    items, seen = [], set()
    for obj in ordered[:SUGGEST_LIMIT * 3]:
        label = getattr(obj, "full_name", None) or obj.ser
        if label not in seen:
            seen.add(label)
            items.append(obj)
        if len(items) == SUGGEST_LIMIT:
            break
    return render(
        request,
        "sopds_search_suggestions.html",
        {"items": items, "search_type": search_type, "total": total, "q": q,
         "all_url": f"{reverse(all_url)}?{urlencode({'searchtype': 'm', 'searchterms': q})}"},
    )


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
@require_http_methods(["DELETE"])
def BSDelView(request):
    # Только DELETE (hx-delete, CSRF-заголовок ставит htmx-config.js): GET-ссылка
    # позволяла стереть полку чужой страницей (<img src=…>).
    try:
        book = int(request.GET.get("book", ""))
    except ValueError:
        return HttpResponse(status=400)

    bookshelf.objects.filter(user=request.user, book=book).delete()

    if request.headers.get("HX-Request") == "true":
        return HttpResponse(
            status=200,
            headers={
                "HX-Redirect": "%s?searchtype=u&page=1" % reverse("web:searchbooks")
            },
        )

    return redirect("%s?searchtype=u" % reverse("web:searchbooks"))


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@sopds_login(url="web:login")
@require_http_methods(["POST"])
def BSClearView(request):
    bookshelf.objects.filter(user=request.user).delete()
    return redirect("%s?searchtype=u" % reverse("web:searchbooks"))


@sopds_admin(url="web:login")
def sopds_scan_start(request):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if sopds_scan_job.try_start(started_by=request.user.pk):
        from . import activity
        activity.record(request, "scan_started")
        t = threading.Thread(target=_run_sopds_scan, daemon=True)
        t.start()
    return _render_sopds_scan_status(request)


@sopds_admin(url="web:login")
def sopds_scan_status(request):
    return _render_sopds_scan_status(request)


def _render_sopds_scan_status(request):
    state = sopds_scan_job.get()
    return render(request, "sopds_scan_status.html", {"state": state})


# Пути, которые сервер запускает (конвертеры) или куда пишет их вывод.
# Меняет только суперпользователь: иначе любой вошедший (или XSS от его
# имени) указал бы /bin/sh как «конвертер» и выполнял команды на сервере.
_EXEC_FIELDS = ('fb2toepub', 'fb2tomobi', 'fb2toazw3', 'temp_dir')

_AUTOSYNC_MODES = ('off', 'dry_run', 'auto')


def _paths_overlap(a, b):
    import os
    try:
        common = os.path.commonpath([a, b])
    except ValueError:  # разные диски Windows
        return False
    return common in (a, b)


def _apply_autosync_settings(sm, post):
    """Раздел autosync из формы настроек (docs/watch-folder-autosync-design.md).

    Папка наблюдения определяет, откуда автосинхронизация перемещает и
    удаляет файлы, — поэтому меняет её только суперпользователь (вызывающий
    код), и она не может пересекаться с библиотекой.
    """
    import os
    errors = []
    values = sm.get_autosync_settings()
    mode = post.get('autosync_mode', values['mode'])
    if mode in _AUTOSYNC_MODES:
        values['mode'] = mode
    folder = post.get('autosync_watch_folder', '').strip()
    if folder:
        real = os.path.realpath(folder)
        libraries = [os.path.realpath(p) for p in (sm.get_library_path(), sm.settings.get('sopds', {}).get('root_lib'))
                     if p]
        if not os.path.isdir(real):
            errors.append(_('Watch folder not found: %(path)s') % {'path': folder})
            folder = values['watch_folder']
        elif any(_paths_overlap(real, lib) for lib in libraries):
            errors.append(_('The watch folder and the library must not contain each other.'))
            folder = values['watch_folder']
    values['watch_folder'] = folder
    if values['mode'] != 'off' and not values['watch_folder']:
        errors.append(_('Choose the watch folder to enable autosync.'))
        values['mode'] = 'off'
    try:
        values['confidence'] = min(0.99, max(0.5, float(post.get('autosync_confidence', values['confidence']))))
    except ValueError:
        pass
    try:
        values['quiet_minutes'] = min(1440, max(1, int(post.get('autosync_quiet_minutes', values['quiet_minutes']))))
    except ValueError:
        pass

    # Telegram. Токен в страницу не выводится: пустое поле — оставить сохранённый.
    from fb2parser_core.telegram_notify import extract_token
    pasted = post.get('autosync_telegram_token', '').strip()
    if pasted:
        # часто вставляют всё сообщение @BotFather — берём из него сам токен
        token = extract_token(pasted)
        if token:
            values['telegram_token'] = token
        else:
            errors.append(_('This does not look like a bot token (digits, a colon and a long code, e.g. '
                            '123456789:AAH…) — copy it from the @BotFather message.'))
    elif post.get('autosync_telegram_token_clear'):
        values['telegram_token'] = ''
    for key, label in (('telegram_channel', _('Channel for new books')),
                       ('telegram_admin_chat', _('Superuser chat id'))):
        value = post.get(f'autosync_{key}', '').strip()
        if value and not _TELEGRAM_CHAT_RE.match(value):
            errors.append(_('%(field)s: expected @name or a numeric id.') % {'field': label})
            continue
        values[key] = value
    if post.get('autosync_notify_users_form'):
        # получатели оповещений — только из привязавших Telegram (иначе слать некуда)
        from .telegram_users import notify_candidates
        allowed = {link.user_id for link in notify_candidates()}
        picked = set()
        for raw in post.getlist('autosync_notify_users'):
            try:
                picked.add(int(raw))
            except ValueError:
                pass
        values['notify_users'] = sorted(picked & allowed)
    values['telegram_proxy'] = post.get('autosync_telegram_proxy', '').strip()
    from fb2parser_core.telegram_notify import normalize_api_url
    try:
        values['telegram_api_url'] = normalize_api_url(post.get('autosync_telegram_api_url', ''))
    except ValueError:
        errors.append(_('The Bot API address must start with https://.'))
    url = post.get('autosync_public_url', '').strip().rstrip('/')
    if url and not url.startswith(('http://', 'https://')):
        errors.append(_('The site address must start with http:// or https://.'))
    else:
        values['public_url'] = url
    sm.settings['autosync'] = values
    return errors


_TELEGRAM_CHAT_RE = re.compile(r'^(-?\d+|@[A-Za-z]\w{3,})$')


def _security_confirm_error(request):
    """Изменение, которое ослабляет вход суперпользователей или даёт права
    суперпользователя (свой пароль из таблицы пользователей, новый
    суперпользователь, выключить второй фактор, куда уходят коды входа), —
    только с паролем суперпользователя: украденной сессии мало, чтобы
    закрепиться. Пустое поле — без счётчика, неверный пароль — в счётчик
    (`current_password_error`)."""
    password = request.POST.get("confirm_password", "")
    if not password:
        return _("Enter your password to confirm this change.")
    return current_password_error(request, request.user, password, _("Password is incorrect."))


def _telegram_login_fields_changed(sm, post) -> bool:
    """Меняются поля, от которых зависит, куда уходят коды входа
    суперпользователей: токен бота, чат суперпользователя, адрес Bot API."""
    from fb2parser_core.telegram_notify import normalize_api_url
    saved = sm.get_autosync_settings()
    token = post.get('autosync_telegram_token', '').strip()
    if token and token != (saved.get('telegram_token') or ''):
        return True
    if post.get('autosync_telegram_token_clear') and saved.get('telegram_token'):
        return True
    admin_chat = post.get('autosync_telegram_admin_chat')
    if admin_chat is not None and admin_chat.strip() != (saved.get('telegram_admin_chat') or ''):
        return True
    if 'autosync_telegram_api_url' in post:
        def norm(value):
            try:
                return normalize_api_url(value or '')
            except ValueError:
                return (value or '').strip()
        if norm(post.get('autosync_telegram_api_url')) != norm(saved.get('telegram_api_url')):
            return True
    return False


def _apply_login_security(sm, post, user):
    """«Безопасность входа» (только суперпользователь): второй фактор для
    суперпользователей и пароли для читалок. Включить второй фактор можно,
    только если он есть у самого включающего (подключено приложение-
    аутентификатор или есть куда доставить Telegram-код) — иначе он закрыл
    бы вход себе."""
    from .login_codes import channels
    from .totp import device_for
    errors = []
    sm.settings.setdefault('sopds', {})['opds_app_passwords_only'] = post.get('opds_app_passwords_only') == 'on'
    values = sm.settings['autosync']
    want = post.get('admin_login_code') == 'on'
    if want and not values.get('admin_login_code') and device_for(user) is None and not channels(user, values):
        errors.append(_('To turn on the second factor, connect an authenticator app in your profile, or set the '
                        'bot token and link your Telegram (or set the superuser chat id) — otherwise you '
                        'could not sign in.'))
        want = False
    values['admin_login_code'] = want
    return errors


def _telegram_form_settings(request):
    """Токен/чаты/прокси из формы (ещё не сохранённые), иначе — сохранённые."""
    import os

    from fb2parser_core.settings_manager import SettingsManager
    cfg = SettingsManager(os.path.normpath(os.path.join(
        os.path.dirname(__file__), "..", "fb2_data", "settings", "config.json"))).get_autosync_settings()
    from fb2parser_core.telegram_notify import extract_token, normalize_api_url
    typed_token = False
    for key in ('telegram_token', 'telegram_channel', 'telegram_admin_chat', 'telegram_proxy'):
        value = request.POST.get(f'autosync_{key}', '').strip()
        if not value:
            continue
        if key == 'telegram_token':
            cfg[key], typed_token = extract_token(value) or value, True
        elif key in ('telegram_channel', 'telegram_admin_chat') and not _TELEGRAM_CHAT_RE.match(value):
            continue                                    # как при сохранении: @имя или число
        else:
            cfg[key] = value
    # Адрес Bot API — как при сохранении, только https. Несохранённый адрес —
    # только с токеном из формы: иначе сохранённый токен бота (а с ним и коды
    # входа) ушёл бы на любой адрес, вписанный в поле.
    api_url = request.POST.get('autosync_telegram_api_url', '').strip()
    if api_url and typed_token:
        try:
            cfg['telegram_api_url'] = normalize_api_url(api_url)
        except ValueError:
            pass
    return cfg


_TELEGRAM_HINTS = {
    'token': _lazy('Wrong bot token — copy it again from the @BotFather message.'),
    'start': _lazy('The bot cannot write first — open the bot in Telegram and press Start.'),
    'chat': _lazy('Chat not found — check the id; for a private chat press Start in the bot first.'),
    'rights': _lazy('The bot cannot post to the channel — add it as an administrator allowed to post messages.'),
    'network': _lazy('The server cannot reach Telegram — check the network, or set a proxy or your own Bot API address (relay) below.'),
}


def _telegram_error_html(err):
    from fb2parser_core.telegram_notify import error_kind
    hint = _TELEGRAM_HINTS.get(error_kind(err), '')
    return f'❌ {escape(str(hint))} <span style="color:var(--text-muted);">({escape(err.description)})</span>'


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def telegram_chats(request):
    """«Найти chat id»: кто писал боту и где он видел сообщения (getUpdates)."""
    from fb2parser_core.telegram_notify import TelegramError, client_for
    if not request.user.is_superuser:
        return HttpResponse(status=403)
    from fb2parser_core.telegram_notify import ERR_CONFLICT, error_kind
    cfg = _telegram_form_settings(request)
    note = ''
    try:
        chats = client_for(cfg).chats()
    except TelegramError as err:
        if error_kind(err) != ERR_CONFLICT:
            return HttpResponse(_telegram_error_html(err))
        # события забирает запущенный процесс бота — показываем запомненные им чаты
        from fb2parser_core.telegram_bot import known_chats
        from fb2parser_web.fb2parser_bridge import get_autosync_service
        chats = known_chats(get_autosync_service().journal)
        note = escape(str(_('The bot process is running — showing the chats it has seen. You can also send '
                            '/id to the bot.'))) + '<br>'
    if not chats:
        return HttpResponse(escape(str(_('Nobody has written to the bot yet — press Start in the bot (and post '
                                         'anything to the channel), then try again.'))))
    rows = "".join(f'<tr><td><code>{escape(c["id"])}</code></td><td>{escape(c["type"])}</td>'
                   f'<td>{escape(c["title"])}</td></tr>' for c in chats)
    return HttpResponse(f'{note}<table class="unstriped" style="font-size:0.85rem; max-width:40rem;">{rows}</table>')


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def telegram_test(request):
    """«Отправить тестовое сообщение» — в канал и админу."""
    from fb2parser_core.telegram_notify import TelegramError, client_for
    if not request.user.is_superuser:
        return HttpResponse(status=403)
    cfg = _telegram_form_settings(request)
    client = client_for(cfg)
    text = str(_('✅ SOPDS: test message. Autosync notifications will arrive here.'))
    lines = []
    for key, label in (('telegram_channel', _('Channel for new books')),
                       ('telegram_admin_chat', _('Superuser chat id'))):
        if not cfg[key]:
            lines.append(f'{escape(str(label))}: {escape(str(_("not set")))}')
            continue
        try:
            client.send_message(cfg[key], text)
            lines.append(f'{escape(str(label))}: ✅ {escape(str(_("sent")))}')
        except TelegramError as err:
            lines.append(f'{escape(str(label))}: {_telegram_error_html(err)}')
            continue
        if key == 'telegram_channel':
            lines += _telegram_channel_rights_warnings(client, cfg[key])
    return HttpResponse('<br>'.join(lines))


_CHANNEL_RIGHTS = (
    ('can_invite_users', _lazy('the bot lacks the “Add subscribers” right — it cannot let readers in by join '
                               'requests')),
    ('can_restrict_members', _lazy('the bot lacks the right to remove subscribers — it cannot remove readers '
                                   'whose Telegram was unlinked or whose account was blocked')),
)


def _telegram_channel_rights_warnings(client, channel):
    """Каких прав администратора канала не хватает боту для пропуска читателей."""
    from fb2parser_core.telegram_notify import TelegramError
    try:
        bot_id = int(client.token.split(':', 1)[0])
        member = client.call('getChatMember', chat_id=channel, user_id=bot_id) or {}
    except (TelegramError, ValueError, AttributeError):
        return []
    return [f'⚠ {escape(str(text))}' for right, text in _CHANNEL_RIGHTS if not member.get(right)]


def _exec_field_error(user, field, value):
    import os

    from opds_catalog.converters import converter_path_error
    if not user.is_superuser:
        return _("Only a superuser can change converter paths and the temp directory.")
    if field == 'temp_dir':
        if value and not os.path.isdir(value):
            return _("Temp directory not found: %(path)s") % {"path": value}
        return None
    reason = converter_path_error(value)
    if reason == "unknown":
        return _("%(path)s is not a known converter (ebook-convert, fb2c, fb2epub, kindlegen…). Another program can only be set in config.json on the server.") % {"path": value}
    if reason == "missing":
        return _("Converter not found: %(path)s") % {"path": value}
    return None


_SETTINGS_TABS = {
    'general': _lazy('General'),
    'scanner': _lazy('Scanner'),
    'schedule': _lazy('Schedule'),
    'telegram': 'Telegram',
    'news': _lazy('News'),
    'users': _lazy('Users'),
    'journal': _lazy('Journal'),
    'reviews': _lazy('Reviews'),
}


@sopds_admin(url="web:login")
@require_http_methods(["GET", "POST"])
def sopds_settings(request):
    import os

    from fb2parser_core.settings_manager import SettingsManager
    sm = SettingsManager(_site_config_path())

    _BOOL_FIELDS = [
        'alphabet_menu', 'doubles_hide', 'title_as_filename', 'sticky_header', 'maintenance',
        'fb2sax', 'zipscan', 'inpx_enable', 'inpx_skip_unchanged',
        'inpx_test_zip', 'inpx_test_files', 'delete_logical', 'scan_start_directly',
        'samlib_rating', 'authortoday_rating', 'fantlab_rating', 'litmarket_rating',
    ]
    # devices_per_user и «Безопасность входа» — на странице пользователей (users_settings).
    _INT_FIELDS = ['maxitems', 'splititems', 'scan_shed_day', 'scan_shed_dow', 'scan_shed_hour', 'scan_shed_min',
                   'watch_debounce_seconds']
    _STR_FIELDS = ['root_lib', 'book_extensions', 'fb2toepub', 'fb2tomobi', 'fb2toazw3', 'temp_dir', 'scanner_pid', 'scanner_log', 'language', 'samlib_method',
                   'maintenance_message']

    # Вкладка: после сохранения (и при ошибке) страница открывается на той,
    # где сохраняли, а не на «Общих».
    tab = (request.POST if request.method == 'POST' else request.GET).get('tab', '')
    active_tab = tab if tab in _SETTINGS_TABS else 'general'

    errors = []
    if request.method == 'POST':
        before = _settings_snapshot(sm)
        sopds = sm.settings.setdefault('sopds', {})
        for f in _BOOL_FIELDS:
            sopds[f] = request.POST.get(f) == 'on'
        for f in _INT_FIELDS:
            try:
                sopds[f] = int(request.POST.get(f, 0))
            except ValueError:
                pass
        for f in _STR_FIELDS:
            value = request.POST.get(f, '').strip()
            if f in _EXEC_FIELDS and value != (sopds.get(f) or ''):
                error = _exec_field_error(request.user, f, value)
                if error:
                    errors.append(error)
                    continue
            sopds[f] = value
        if request.user.is_superuser:
            confirm_error = (_telegram_login_fields_changed(sm, request.POST)
                             and _security_confirm_error(request))
            if confirm_error:
                errors.append(_("Telegram settings were not saved: %(error)s") % {"error": confirm_error})
            else:
                errors.extend(_apply_autosync_settings(sm, request.POST))
        sm.save()
        _record_settings(request, before, sm, active_tab)

        # Сохранение настроек с включённой галочкой гарантирует, что фоновый сбор
        # рейтингов работает. wake_or_start() покрывает оба режима развёртывания:
        # локально (без systemd) поднимает свой поток, если он не запущен;
        # под systemd (см. is_systemd_managed() в ratings_fetchers.py) будит уже
        # работающий процесс через общий кеш — start_fetcher() там no-op, но
        # fetch_*_ratings.py теперь не завершаются при выключенной настройке
        # (ждут в статусе "disabled"), так что живой процесс есть всегда, если
        # юнит запускался хоть раз. Реагируем на ТЕКУЩЕЕ значение, а не на переход
        # False→True — если галочка уже была True, но процесс почему-то не в
        # рабочем состоянии, сохранение всё равно должно его поднять/разбудить.
        from opds_catalog.ratings_fetchers import stop_fetcher, wake_or_start
        if sopds['samlib_rating']:
            wake_or_start('samlib')
        else:
            stop_fetcher('samlib')
        if sopds['authortoday_rating']:
            wake_or_start('authortoday')
        else:
            stop_fetcher('authortoday')
        if sopds['fantlab_rating']:
            wake_or_start('fantlab')
        else:
            stop_fetcher('fantlab')
        if sopds['litmarket_rating']:
            wake_or_start('litmarket')
        else:
            stop_fetcher('litmarket')

        if not errors:
            return redirect(reverse('web:settings') + f'?saved=1&tab={active_tab}')

    return render(request, 'sopds_settings.html', _settings_context(request, sm, active_tab, errors))


def _settings_snapshot(sm):
    """Действующие настройки (с умолчаниями) — для «было → стало» в журнале."""
    import copy

    from opds_catalog.sopds_config import effective
    return {"sopds": effective(copy.deepcopy(sm.settings.get("sopds", {}))),
            "autosync": copy.deepcopy(sm.get_autosync_settings())}


def _record_settings(request, before, sm, tab):
    """Изменённые настройки — в журнал (секреты — только имя поля);
    «На реконструкции» включён/выключен — отдельным событием."""
    from . import activity
    after = _settings_snapshot(sm)
    diff = activity.settings_changes(before, after)
    if diff["changes"] or diff["hidden_values"]:
        activity.record(request, "settings_changed", tab=tab, **diff)
    if bool(before["sopds"].get("maintenance")) != bool(after["sopds"].get("maintenance")):
        activity.record(request, "maintenance_on" if after["sopds"].get("maintenance") else "maintenance_off")


def _settings_context(request, sm, active_tab, errors=(), users_error=None, news_error=None):
    """Страница настроек со всеми вкладками, включая «Пользователи»."""
    from opds_catalog.sopds_config import effective
    sopds = effective(sm.settings.get('sopds', {}))     # действующие значения, с умолчаниями
    autosync = sm.get_autosync_settings()
    return {
        'breadcrumbs': [_('Settings')],
        'saved': request.GET.get('saved') == '1',
        'errors': list(errors),
        'users_error': users_error,
        'can_edit_exec_fields': request.user.is_superuser,
        'sopds': sopds,
        'active_tab': active_tab,
        'settings_tabs': [(key, label) for key, label in _SETTINGS_TABS.items()],
        'autosync': {k: v for k, v in autosync.items() if k != 'telegram_token'},
        'telegram_token_tail': autosync['telegram_token'][-4:],
        'notify_candidates': _notify_candidates(autosync) if request.user.is_superuser else [],
        'index_build': _index_build_view() if request.user.is_superuser else None,
        **_users_context(),
        **_news_context(request, autosync, news_error),
        **_journal_context(request),
        **_reviews_admin_context(),
    }


def _index_build_view():
    """Построение индекса дублей по тексту — строка в разделе автосинхронизации."""
    try:
        from fb2parser_web.fb2parser_bridge import index_build_view
        return index_build_view()
    except Exception:                      # не мешать странице настроек
        logging.getLogger(__name__).exception("index build status failed")
        return None


def _notify_candidates(autosync):
    """Кому можно слать оповещения автосинхронизации (привязавшие Telegram) и
    кто отмечен; не отмечено ни разу — суперпользователи
    (docs/watch-folder-autosync-design.md, «Получатели оповещений»). Имена — только суперпользователю."""
    from .telegram_users import notify_candidates
    chosen = autosync.get('notify_users')
    chosen = None if chosen is None else {int(i) for i in chosen}
    return [{'id': link.user_id, 'username': link.user.username, 'telegram_name': link.telegram_name,
             'is_superuser': link.user.is_superuser,
             'checked': link.user.is_superuser if chosen is None else link.user_id in chosen}
            for link in notify_candidates()]


def _settings_page(request, active_tab, users_error=None, status=200, news_error=None):
    from fb2parser_core.settings_manager import SettingsManager
    context = _settings_context(request, SettingsManager(_site_config_path()), active_tab,
                                users_error=users_error, news_error=news_error)
    return render(request, 'sopds_settings.html', context, status=status)


# ---------- «Новости» (docs/news-design.md) ----------

def _news_context(request, autosync, news_error=None):
    """Вкладка «Новости»: архив (со скрытыми) и какую можно править."""
    from . import news
    from .models import News
    archive = list(News.objects.select_related("author"))
    editable = next((n.pk for n in archive[:1] if news.can_edit(n)), None)
    return {
        'news_archive': archive,
        'news_editable_id': editable,
        'news_edit_hours': news.EDIT_HOURS,
        'news_error': news_error,
        'news_sent': request.GET.get('news_sent') == '1',
        'news_telegram_ready': bool(autosync.get('telegram_token') and autosync.get('telegram_channel')),
    }


def _news_form(request):
    title = request.POST.get('title', '').strip()[:200]
    text = request.POST.get('text', '').strip()[:3500]
    return title, text


def _news_send_telegram(news_item):
    """Новость — в канал Telegram; None — отправлено, иначе текст ошибки."""
    from fb2parser_core.settings_manager import SettingsManager
    from fb2parser_core.telegram_notify import TelegramError, client_for, explain_error

    from . import news
    cfg = SettingsManager(_site_config_path()).get_autosync_settings()
    if not (cfg.get('telegram_token') and cfg.get('telegram_channel')):
        return _('Telegram channel is not configured (Settings → Telegram).')
    try:
        client_for(cfg).send_message(cfg['telegram_channel'], news.telegram_text(news_item))
    except TelegramError as e:
        return _('Not sent to Telegram: %(reason)s') % {'reason': explain_error(e)}
    news_item.telegram_sent = timezone.now()
    news_item.save(update_fields=['telegram_sent'])
    return None


def _news_done(request, error=None, sent=False):
    if error:
        return _settings_page(request, 'news', news_error=error, status=422)
    return redirect(reverse('web:settings') + '?tab=news' + ('&news_sent=1' if sent else ''))


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def news_create(request):
    from .models import News
    title, text = _news_form(request)
    if not title:
        return _news_done(request, _('The news needs a title.'))
    item = News.objects.create(title=title, text=text, author=request.user, created=timezone.now(),
                               pinned=request.POST.get('pinned') == 'on')
    _record_news(request, "news_published", item)
    if request.POST.get('telegram') != 'on':
        return _news_done(request)
    error = _news_send_telegram(item)
    _record_news(request, "news_sent_telegram", item, error)
    return _news_done(request, error, sent=not error)


def _record_news(request, action, item, error=None):
    from . import activity
    activity.record(request, action, obj=("news", item.pk, item.title), ok=not error, error=error)


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def news_edit(request, news_id):
    from . import news
    from .models import News
    item = get_object_or_404(News, pk=news_id)
    if not news.can_edit(item):
        return _news_done(request, _('Only the latest news can be edited, and only within %(hours)s hours.')
                          % {'hours': news.EDIT_HOURS})
    title, text = _news_form(request)
    if not title:
        return _news_done(request, _('The news needs a title.'))
    item.title, item.text, item.edited = title, text, timezone.now()
    item.save(update_fields=['title', 'text', 'edited'])
    _record_news(request, "news_edited", item)
    return _news_done(request)


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def news_action(request, news_id, action):
    """Скрыть/вернуть, закрепить/открепить, отправить в Telegram."""
    from .models import News
    item = get_object_or_404(News, pk=news_id)
    if action == 'telegram':
        error = _news_send_telegram(item)
        _record_news(request, "news_sent_telegram", item, error)
        return _news_done(request, error, sent=not error)
    field = {'hide': 'hidden', 'pin': 'pinned'}[action]
    setattr(item, field, not getattr(item, field))
    item.save(update_fields=[field])
    _record_news(request, _NEWS_ACTIONS[(field, getattr(item, field))], item)
    return _news_done(request)


_NEWS_ACTIONS = {("hidden", True): "news_hidden", ("hidden", False): "news_shown",
                 ("pinned", True): "news_pinned", ("pinned", False): "news_unpinned"}


@sopds_login(url="web:login")
def news_list(request):
    """«Все новости» — та же лента, что на главной, постранично."""
    from . import news
    page = news.news_page(request.user, visibility.visible_books(request.user), request.GET.get('page'))
    return render(request, 'sopds_news.html', {'breadcrumbs': [_('News')], 'news_page': page})


def service_worker(request):
    """Отдать Service Worker с корневого URL /sw.js (нужен для правильного scope)."""
    import os
    sw_path = os.path.join(os.path.dirname(__file__), 'static', 'js', 'sw.js')
    with open(sw_path, 'r', encoding='utf-8') as f:
        content = f.read()
    return HttpResponse(content, content_type='application/javascript')


@sopds_login(url="web:login")
def read_book(request, book_id):
    """Читалка внутри приложения: адрес под /web/ — в области установленного
    PWA (scope /web/), поэтому книга открывается в окне приложения, а не во
    вкладке браузера (на iPhone — не в Safari со своим входом и своими
    настройками читалки). Без входа — страница входа сайта, а не запрос
    пароля OPDS. Та же страница, что /opds/view/<id>/, с кнопкой «к библиотеке»."""
    from opds_catalog.dl import render_book_html
    return render_book_html(request, book_id, back_url=reverse("web:main"))


@require_http_methods(["GET"])
def download_check(request, book_id):
    """Можно ли взять книгу (docs/download-limits-design.md): кнопки
    «Читать» и «Скачать» на сайте спрашивают перед переходом и при отказе
    показывают окно вместо страницы. Ничего не записывает. Чужая или
    несуществующая книга — «можно»: дальше её адрес ответит 404, как
    без проверки (наличие книги отсюда не узнать)."""
    from . import download_limits
    book = visibility.visible_books(request.user).filter(pk=book_id).first()         if request.user.is_authenticated else None
    refused = download_limits.refusal(request.user, book) if book is not None else None
    if refused is None:
        return JsonResponse({"ok": True})
    download_limits.report(request, request.user, refused)
    return JsonResponse({"ok": False, "message": refused.message()})


def offline_page(request):
    return render(request, 'sopds_offline.html')


@require_http_methods(["GET"])
def online_now(request):
    """«Сейчас на сайте» для шапки — обновляется раз в минуту (htmx)."""
    if not request.user.is_authenticated:
        return HttpResponse(status=204)            # фоновый опрос htmx: страницу входа в шапку не вставлять
    from . import online
    return render(request, "sopds_online.html", {"online_users": online.online_users()})


@sopds_login(url="web:login")
def hello(request):
    from datetime import timedelta

    from django.db.models.functions import TruncDate

    args: dict[str, Any] = {}
    args["breadcrumbs"] = []
    # Всё на главной — по видимым пользователю книгам (docs/multiuser-design.md).
    visible = visibility.visible_books(request.user)
    counters = visibility.user_counters(request.user)
    args["stats"] = {
        "allbooks":   counters["books"],
        "allauthors": counters["authors"],
        "allgenres":  counters["genres"],
    }
    # Служебная статистика загрузки рейтингов («обработано N из M») — о всей
    # библиотеке, только суперпользователю.
    show_rating_stats = visibility.is_library_admin(request.user)

    # Виджет "сейчас читаю" / статистика чтения — только записи, где реально
    # открывали ридер (progress_percent > 0), а не просто скачали файл
    # (Download/ConvertFB2 тоже создают bookshelf-запись, но с percent=0).
    reading_qs = bookshelf.objects.filter(user=request.user, progress_percent__gt=0)
    current_reading = (
        reading_qs.filter(finished=False, book__in=visible)
        .select_related("book")
        .prefetch_related("book__series")
        .order_by("-readtime")
        .first()
    )
    if current_reading:
        first_series = current_reading.book.series.first()
        if first_series:
            bs = bseries.objects.filter(book=current_reading.book, ser=first_series).first()
            current_reading.series_name = first_series.ser
            current_reading.series_no = bs.ser_no if bs else None
            current_reading.series_total = visible.filter(series=first_series).count()
        else:
            current_reading.series_name = None

    books_finished_total = reading_qs.filter(finished=True).count()
    month_start = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    books_finished_month = reading_qs.filter(finished=True, finished_at__gte=month_start).count()

    read_days = set(
        reading_qs.annotate(day=TruncDate("readtime")).values_list("day", flat=True).distinct()
    )
    streak = 0
    cursor = timezone.localdate()
    if cursor not in read_days:
        cursor -= timedelta(days=1)  # сегодня ещё не открывали книгу — не обрываем стрик раньше времени
    while cursor in read_days:
        streak += 1
        cursor -= timedelta(days=1)

    args["reading_stats"] = {
        "current": current_reading,
        "books_finished_total": books_finished_total,
        "books_finished_month": books_finished_month,
        "streak_days": streak,
    }
    # Блок «Жанры» — ТОЛЬКО папки верхнего уровня библиотеки (баг №166,
    # решение пользователя), не теги FB2 и не записи Genre.
    from . import news
    all_genres = news.genres_by_folder(visible)
    args["top_genres"]   = all_genres[:5]
    args["chart_genres"] = all_genres
    args["news_items"] = news.main_page_news(request.user, visible)
    # Баг №104: order_by("?") компилируется в ORDER BY RANDOM() на SQLite —
    # полная сортировка ВСЕЙ таблицы книг на каждый заход на главную
    # страницу сайта. Тот же offset-based приём, что уже используется
    # для той же задачи в sopds_processor (context processor, тоже
    # рендерится на каждой странице) — там ORDER BY RANDOM() уже
    # сознательно не используется.
    random_book = None
    books_count = args["stats"]["allbooks"]
    if books_count:
        book_num = randint(1, books_count)
        try:
            random_book_id = visible.order_by("id").values("id")[book_num - 1 : book_num][0]["id"]
            random_book = Book.objects.select_related(
                "samlib_rating", "authortoday_rating", "fantlab_rating", "litmarket_rating"
            ).get(id=random_book_id)
        except (IndexError, Book.DoesNotExist):
            random_book = None
    if random_book is not None:
        from opds_catalog import reviews
        random_book.reader_rating = reviews.rating_for_book(random_book)
    args["random_book"] = random_book
    args["samlib_rating_enabled"] = config.SOPDS_SAMLIB_RATING
    if config.SOPDS_SAMLIB_RATING:
        args["popular_books"] = list(visible.filter(
            samlib_rating__rating__isnull=False
        ).select_related("samlib_rating").prefetch_related("authors").order_by("-samlib_rating__rating")[:5])
        from opds_catalog.models import SamlibRating
        total_books = Book.objects.count()
        processed   = SamlibRating.objects.count()
        with_rating = SamlibRating.objects.filter(rating__isnull=False).count()
        with_error  = SamlibRating.objects.filter(fetch_error=True).count()
        last_entry  = SamlibRating.objects.order_by("-fetched_at").first()
        args["samlib_stats"] = None if not show_rating_stats else {
            "total":       total_books,
            "processed":   processed,
            "pending":     max(0, total_books - processed),
            "with_rating": with_rating,
            "with_error":  with_error,
            "last_fetch":  last_entry.fetched_at if last_entry else None,
        }
    else:
        args["popular_books"] = []
        args["samlib_stats"] = None

    args["authortoday_rating_enabled"] = config.SOPDS_AUTHORTODAY_RATING
    if config.SOPDS_AUTHORTODAY_RATING:
        args["popular_books_at"] = list(visible.filter(
            authortoday_rating__likes__gt=0
        ).select_related("authortoday_rating").prefetch_related("authors").order_by("-authortoday_rating__likes")[:5])
        from opds_catalog.models import AuthorTodayRating
        total_books_at = Book.objects.count()
        processed_at   = AuthorTodayRating.objects.count()
        with_likes_at  = AuthorTodayRating.objects.filter(likes__gt=0).count()
        with_error_at  = AuthorTodayRating.objects.filter(fetch_error=True).count()
        last_entry_at  = AuthorTodayRating.objects.order_by("-fetched_at").first()
        args["authortoday_stats"] = None if not show_rating_stats else {
            "total":       total_books_at,
            "processed":   processed_at,
            "pending":     max(0, total_books_at - processed_at),
            "with_rating": with_likes_at,
            "with_error":  with_error_at,
            "last_fetch":  last_entry_at.fetched_at if last_entry_at else None,
        }
    else:
        args["popular_books_at"] = []
        args["authortoday_stats"] = None

    args["fantlab_rating_enabled"] = config.SOPDS_FANTLAB_RATING
    if config.SOPDS_FANTLAB_RATING:
        args["popular_books_fl"] = list(visible.filter(
            fantlab_rating__rating__isnull=False
        ).select_related("fantlab_rating").prefetch_related("authors").order_by("-fantlab_rating__rating")[:5])
        from opds_catalog.models import FantlabRating
        total_books_fl = Book.objects.count()
        processed_fl   = FantlabRating.objects.count()
        with_rating_fl = FantlabRating.objects.filter(rating__isnull=False).count()
        with_error_fl  = FantlabRating.objects.filter(fetch_error=True).count()
        last_entry_fl  = FantlabRating.objects.order_by("-fetched_at").first()
        args["fantlab_stats"] = None if not show_rating_stats else {
            "total":       total_books_fl,
            "processed":   processed_fl,
            "pending":     max(0, total_books_fl - processed_fl),
            "with_rating": with_rating_fl,
            "with_error":  with_error_fl,
            "last_fetch":  last_entry_fl.fetched_at if last_entry_fl else None,
        }
    else:
        args["popular_books_fl"] = []
        args["fantlab_stats"] = None

    args["litmarket_rating_enabled"] = config.SOPDS_LITMARKET_RATING
    if config.SOPDS_LITMARKET_RATING:
        args["popular_books_lm"] = list(visible.filter(
            litmarket_rating__likes__gt=0
        ).select_related("litmarket_rating").prefetch_related("authors").order_by("-litmarket_rating__likes")[:5])
        from opds_catalog.models import LitmarketRating
        total_books_lm = Book.objects.count()
        processed_lm   = LitmarketRating.objects.count()
        with_likes_lm  = LitmarketRating.objects.filter(likes__gt=0).count()
        with_error_lm  = LitmarketRating.objects.filter(fetch_error=True).count()
        last_entry_lm  = LitmarketRating.objects.order_by("-fetched_at").first()
        args["litmarket_stats"] = None if not show_rating_stats else {
            "total":       total_books_lm,
            "processed":   processed_lm,
            "pending":     max(0, total_books_lm - processed_lm),
            "with_rating": with_likes_lm,
            "with_error":  with_error_lm,
            "last_fetch":  last_entry_lm.fetched_at if last_entry_lm else None,
        }
    else:
        args["popular_books_lm"] = []
        args["litmarket_stats"] = None

    args["ratings_enabled_count"] = sum([
        bool(config.SOPDS_SAMLIB_RATING),
        bool(config.SOPDS_AUTHORTODAY_RATING),
        bool(config.SOPDS_FANTLAB_RATING),
        bool(config.SOPDS_LITMARKET_RATING),
    ])
    return render(request, "sopds_hello.html", args)


@sopds_admin(url="web:login")
def ratings_progress(request, source):
    """GET — живой прогресс fetch_samlib_ratings/fetch_authortoday_ratings
    (эти команды — отдельные долгоживущие процессы, не через JobState;
    см. opds_catalog.ratings_progress). Только суперпользователю: в ответе —
    название книги, по которой сейчас идёт загрузка, из любой библиотеки
    (docs/multiuser-design.md)."""
    if source not in ("samlib", "authortoday", "fantlab", "litmarket"):
        return JsonResponse({"error": "unknown source"}, status=404)
    from opds_catalog.ratings_progress import get_progress
    data = get_progress(source)
    return JsonResponse(data)


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def ratings_restart_cycle(request, source):
    """POST — стереть все собранные рейтинги источника и разбудить фетчер,
    чтобы он немедленно начал полный проход заново.

    _next_book() в fetch_samlib_ratings/fetch_authortoday_ratings пересобирает
    только книги без рейтинга или с рейтингом старше _STALE_DAYS (7 дней) —
    после правки кода получения рейтинга старые (потенциально неверные)
    записи иначе провисели бы в БД всю неделю. Источники независимы: сброс
    одного не трогает данные другого."""
    if source not in ("samlib", "authortoday", "fantlab", "litmarket"):
        return HttpResponse("unknown source", status=404)
    from opds_catalog.models import (
        AuthorTodayRating,
        FantlabRating,
        LitmarketRating,
        SamlibRating,
    )
    from opds_catalog.ratings_fetchers import wake_or_start

    _MODELS = {
        "samlib": SamlibRating,
        "authortoday": AuthorTodayRating,
        "fantlab": FantlabRating,
        "litmarket": LitmarketRating,
    }
    model = _MODELS[source]
    deleted, _details = model.objects.all().delete()
    wake_or_start(source)

    return HttpResponse(
        f'<span style="color:var(--sp-accent);">✓ '
        f'{_("Cleared")} {deleted} — {_("restarting full cycle…")}</span>'
    )


@sopds_login(url="web:login")
def book_card(request, book_id):
    from django.http import Http404

    book = visibility.visible_books(request.user).select_related(
        "samlib_rating", "authortoday_rating", "fantlab_rating", "litmarket_rating"
    ).prefetch_related("authors", "genres", "series").filter(pk=book_id).first()
    if book is None:   # нет или не видна пользователю — одинаково (docs/multiuser-design.md)
        raise Http404
    ser_no = None
    first_series = book.series.first()
    if first_series:
        bs = bseries.objects.filter(book=book, ser=first_series).first()
        ser_no = bs.ser_no if bs else None
    return render(request, "sopds_book_card.html", {
        "b": book,
        "ser_no": ser_no,
        "samlib_rating_enabled": config.SOPDS_SAMLIB_RATING,
        "authortoday_rating_enabled": config.SOPDS_AUTHORTODAY_RATING,
        "fantlab_rating_enabled": config.SOPDS_FANTLAB_RATING,
        "litmarket_rating_enabled": config.SOPDS_LITMARKET_RATING,
        "book_events": _book_events(request, book),
        **_reviews_context(request, book),
    })


# ── Отзывы читателей (docs/reviews-design.md) ────────────────────────────────

def _reviews_context(request, book, error=None):
    """Блок «Отзывы» карточки книги: оценка, отзывы, форма своего отзыва."""
    from opds_catalog import reviews
    return {
        "reader_rating": reviews.rating_for_book(book),
        "book_reviews": reviews.book_reviews(book, request.user),
        "my_review": reviews.own_review(book, request.user),
        "review_max": reviews.Review.MAX_TEXT,
        "review_error": error,
    }


def _render_reviews(request, book, error=None, status=200):
    return render(request, "sopds_book_reviews.html", {"b": book, **_reviews_context(request, book, error)},
                  status=status)


@sopds_login(url="web:login")
@require_http_methods(["POST"])
def review_save(request, book_id):
    """Свой отзыв на книгу: создать или изменить (оценка 1–5, текст
    необязателен). Чужая книга — 404, как несуществующая."""
    from opds_catalog import reviews

    from . import activity
    book = visibility.get_visible_book_or_404(request.user, book_id)
    rating = reviews.clean_rating(request.POST.get("rating"))
    if rating is None:
        return _render_reviews(request, book, _("Choose a rating from 1 to 5 stars."), status=422)
    reviews.save(book, request.user, rating, request.POST.get("text", ""))
    activity.record(request, "review_saved", obj=activity.book_obj(book), rating=rating)
    return _render_reviews(request, book)


@sopds_login(url="web:login")
@require_http_methods(["POST"])
def review_delete(request, book_id):
    """Удалить свой отзыв (по-настоящему — вместе с текстом)."""
    from opds_catalog.models import Review

    from . import activity
    book = visibility.get_visible_book_or_404(request.user, book_id)
    review = Review.objects.filter(pk=request.POST.get("review_id") or 0, user=request.user).first()
    if review is not None:
        review.delete()
        activity.record(request, "review_deleted", obj=activity.book_obj(book))
    return _render_reviews(request, book)


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def review_moderate(request, review_id, action):
    """Суперпользователь скрывает отзыв или возвращает его (без удаления)."""
    from opds_catalog.models import Review

    from . import activity
    review = get_object_or_404(Review, pk=review_id)
    review.hidden = not review.hidden
    review.save(update_fields=["hidden"])
    activity.record(request, "review_hidden" if review.hidden else "review_shown", user=review.user,
                    actor=request.user, obj=("review", review.pk, _review_label(review)))
    return redirect(reverse("web:users_list") + "?tab=reviews")


def _review_label(review):
    import posixpath

    from opds_catalog.models import book_display_name
    return book_display_name(posixpath.basename(review.rel_path))


def _review_books(review_list):
    """Подпись и id книги для списка отзывов (вкладка «Отзывы», профиль)."""
    from opds_catalog.ownership import _books_at
    for r in review_list:
        r.book_label = _review_label(r)
        book = _books_at(r.rel_path).only("id").first()
        r.book_id = book.pk if book is not None else None
    return review_list


def _reviews_admin_context():
    """Вкладка «Отзывы» (суперпользователь): свежие отзывы с логином автора."""
    from opds_catalog.models import Review
    return {"admin_reviews": _review_books(list(Review.objects.select_related("user")[:100]))}


def _book_events(request, book):
    """«Кто читал и скачивал» в карточке книги — только суперпользователю
    (имена других пользователей — только ему); остальным — None, блока нет."""
    if not request.user.is_superuser:
        return None
    from . import activity
    return activity.book_events(book.pk)


def LoginView(request):
    args = {}
    args["breadcrumbs"] = [_("Login")]
    args.update(csrf(request))
    from . import devices
    notice = request.session.pop(devices.NOTICE_KEY, None)
    if notice:
        args["system_message"] = {"text": notice, "type": "alert"}
    try:
        username = request.POST["username"]
        password = request.POST["password"]
    except KeyError:
        return render(request, "sopds_login.html", args)

    next_url = request.GET.get("next", reverse("web:main"))

    # Валидация next_url для предотвращения open redirect
    allowed_hosts = {request.get_host()}
    if not url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts=allowed_hosts,
        require_https=False,
    ) or next_url.split("?")[0] == reverse("web:logout"):     # выход — только POST: после входа был бы 405
        next_url = reverse("web:main")

    from . import activity
    user = authenticate(request, username=username, password=password)
    if user is not None and user.is_active:
        from .password_rules import check_on_sign_in
        check_on_sign_in(user, password)   # не отвечает требованиям — смена пароля после входа
        if not devices.can_sign_in(request, user):
            # До второго шага: код не отправляется впустую (docs/devices-design.md).
            logger.warning("Login refused: device limit reached for '%s'", username)
            activity.record(request, "login_refused", user=user, ok=False, reason="device_limit")
            args["system_message"] = {"text": devices.limit_message(user), "type": "alert"}
            return handler403(request, args)
        from . import login_codes
        method = login_codes.method_for(user)
        if method is not None and login_codes.account_locked(user):
            logger.warning("Login refused: too many wrong second-factor codes for '%s'", username)
            activity.record(request, "login_refused", user=user, ok=False, reason="code_locked")
            args["system_message"] = {"text": login_codes.locked_message(), "type": "alert"}
            return handler403(request, args)
        if method is not None:
            # Второй шаг: код из приложения-аутентификатора или Telegram (login_codes.py).
            if login_codes.start(request, user, method, user.backend, next_url):
                return redirect(reverse("web:login_code"))
            logger.warning("Login refused: login code for '%s' could not be delivered", username)
            activity.record(request, "login_refused", user=user, ok=False, reason="code_not_delivered")
            args["system_message"] = {
                "text": _("Could not send the sign-in code to Telegram, so superusers cannot sign in right "
                          "now. Check the bot settings; on the server the code can be turned off with "
                          "“manage.py admin_login_code off”."),
                "type": "alert",
            }
            return handler403(request, args)
        if not _full_login(request, user, "password"):
            args["system_message"] = {"text": devices.limit_message(user), "type": "alert"}
            return handler403(request, args)
        return redirect(next_url)
    # Неактивный аккаунт не отличаем от неверного логина/пароля: иначе
    # сообщение «This account is not active» подтверждало бы, что логин и
    # пароль верны (перечисление валидных учёток). Причину входа различаем
    # только в серверном логе и журнале, не в ответе пользователю.
    if user is not None and not user.is_active:
        logger.warning("Login refused: account '%s' is inactive", username)
    record_failed_sign_in(request, username, user)
    args["system_message"] = {
        "text": _("User does not exist or the password is incorrect!"),
        "type": "alert",
    }
    return handler403(request, args)


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@require_http_methods(["POST"])
def LogoutView(request):
    # Без @sopds_login: уже вышедшего он отправлял на вход с next=/web/logout/,
    # а после входа — на GET выхода (405).
    if request.user.is_authenticated:
        from . import activity
        activity.record(request, "logout")
        logout(request)
    return redirect(reverse("web:main"))


def record_failed_sign_in(request, username, user=None, reason=None):
    """Неудачный вход — в журнал: у кого (если имя есть) и почему. Попытка во
    время блокировки django-axes здесь не пишется — её записал сигнал
    блокировки (signals.py). user — известная учётная запись, которой вход
    не дан (reason — почему); иначе ищется по введённому имени."""
    from . import activity
    from .usernames import find_user
    if getattr(request, "axes_locked_out", False):
        return
    if user is not None:
        reason = reason or "inactive"
    else:
        user = find_user(username or "")
        reason = "wrong_password" if user is not None else "unknown_user"
    activity.record(request, "login_failed", user=user, username=username, ok=False, reason=reason,
                    entered=username)


def csrf_failure(request, reason=""):
    """Форма устарела (CSRF-токен сменился: вход, выход, другая вкладка).
    Вход — показать свежую страницу входа с пояснением; остальное —
    понятная страница «обновите» вместо голого 403."""
    message = _("The page was out of date (you signed in or out in another tab). Please try again.")
    if request.resolver_match is None:
        try:
            from django.urls import resolve
            match = resolve(request.path_info)
        except Exception:
            match = None
    else:
        match = request.resolver_match
    if match is not None and (match.namespace, match.url_name) == ("web", "login"):
        args = {"breadcrumbs": [_("Login")], "system_message": {"text": message, "type": "alert"}}
        args.update(csrf(request))
        return render(request, "sopds_login.html", args, status=403)
    return render(request, "sopds_csrf_failure.html", {"message": message}, status=403)


def handler403(request, args):
    response = render(request, "sopds_login.html", args)
    response.status_code = 403
    return response


def _full_login(request, user, method) -> bool:
    """Полный вход на сайт. Метку «только OPDS» (сессия читалки,
    OpdsOnlySessionMiddleware) снимаем — login() того же пользователя
    сохраняет данные сессии. Устройство (браузер) регистрируется; лимит
    устройств исчерпан (успели занять, пока вводили код) — выход, False.
    method — как вошёл (для журнала): password, totp, telegram."""
    from . import activity, devices
    from .opds_passwords import SESSION_KEY as OPDS_ONLY
    login(request, user)
    request.session.pop(OPDS_ONLY, None)
    if devices.register(request, user) is None:
        logout(request)
        activity.record(request, "login_refused", user=user, ok=False, reason="device_limit")
        return False
    activity.record(request, "login", method=method)
    return True


@vary_on_headers("HTTP_ACCEPT_LANGUAGE")
@require_http_methods(["GET", "POST"])
def LoginCodeView(request):
    """Второй шаг входа суперпользователя: код, присланный в Telegram."""
    from . import login_codes
    args = {"breadcrumbs": [_("Login")]}
    if login_codes.pending(request) is None:
        return redirect(reverse("web:login"))
    if request.method == "POST":
        method = (login_codes.pending(request) or {}).get("method", login_codes.METHOD_TELEGRAM)
        user, error, next_url = login_codes.verify(request, request.POST.get("code", ""))
        if user is not None:
            if not _full_login(request, user, method):
                from . import devices
                args["system_message"] = {"text": devices.limit_message(user), "type": "alert"}
                return handler403(request, args)
            return redirect(next_url or reverse("web:main"))
        if error != login_codes.ERR_WRONG:
            texts = {login_codes.ERR_TOO_MANY: _("Too many wrong codes — sign in again."),
                     login_codes.ERR_LOCKED: login_codes.locked_message()}
            args["system_message"] = {
                "text": texts.get(error, _("The code has expired — sign in again.")),
                "type": "alert",
            }
            return handler403(request, args)
        args["system_message"] = {"text": _("Wrong code."), "type": "alert"}
    args["method"] = (login_codes.pending(request) or {}).get("method", login_codes.METHOD_TELEGRAM)
    return render(request, "sopds_login_code.html", args)


# ── Профиль пользователя ─────────────────────────────────────────────────────

@sopds_login(url="web:login")
@require_http_methods(["GET", "POST"])
def user_profile(request):
    from django.contrib.auth import update_session_auth_hash

    from sopds_web_backend.models import OpdsPassword, UserProfile

    from . import activity, login_codes

    user = request.user
    # Не "_": это gettext модуля — затенённый флагом created, он падал
    # TypeError на первом же сообщении об ошибке ниже (500 вместо формы).
    profile, _created = UserProfile.objects.get_or_create(user=user)
    errors = {}
    success = None
    opds_new_password = ""
    tg_kept = False

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "profile":
            user.first_name = request.POST.get("first_name", "").strip()
            user.last_name = request.POST.get("last_name", "").strip()
            user.email = request.POST.get("email", "").strip()
            profile.display_name = request.POST.get("display_name", "").strip()
            profile.bio = request.POST.get("bio", "").strip()
            user.save()
            profile.save()
            success = "profile"

        elif action == "password":
            from django.contrib.auth.password_validation import validate_password
            from django.core.exceptions import ValidationError as DjangoValidationError
            old_pw = request.POST.get("old_password", "")
            new_pw = request.POST.get("new_password", "")
            confirm_pw = request.POST.get("confirm_password", "")
            pw_error = current_password_error(request, user, old_pw, _("Current password is incorrect."))
            if pw_error:
                errors["password"] = pw_error
            elif new_pw != confirm_pw:
                errors["password"] = _("Passwords do not match.")
            else:
                try:
                    validate_password(new_pw, user)
                except DjangoValidationError as e:
                    errors["password"] = " ".join(e.messages)
                else:
                    user.set_password(new_pw)
                    user.save()
                    update_session_auth_hash(request, user)
                    activity.record(request, "password_changed")
                    tg_kept = _after_password_change(request, user)
                    from .password_rules import set_must_change
                    set_must_change(user, False)
                    success = "password"

        elif action == "sign_reviews":
            # Подпись отзывов отображаемым именем — только если оно заполнено
            # (логин наружу не показывается, docs/reviews-design.md).
            want = request.POST.get("sign_reviews") == "on"
            if want and not profile.display_name.strip():
                errors["reviews"] = _("Fill in the display name first — reviews are signed with it.")
            else:
                profile.sign_reviews = want
                profile.save(update_fields=["sign_reviews"])
                success = "reviews"

        elif action == "device_name":
            from .models import UserDevice
            UserDevice.objects.filter(pk=request.POST.get("device_id") or 0, user=user).update(
                name=request.POST.get("name", "").strip()[:100])
            success = "devices"

        elif action == "device_delete":
            from . import devices
            from .models import UserDevice
            device = UserDevice.objects.filter(pk=request.POST.get("device_id") or 0, user=user).first()
            if device is not None:
                current = devices.current_device(request, user)
                deleted_pk = device.pk          # delete() обнуляет pk объекта
                activity.record(request, "device_deleted", device=device)
                device.delete()
                if current is not None and current.pk == deleted_pk:
                    # Удалили это устройство — выход здесь же (docs/devices-design.md).
                    devices.sign_out(request, devices.removed_message())
                    return redirect(reverse("web:login"))
            success = "devices"

        elif action in _PASSWORD_CONFIRMED_ACTIONS and (pw_error := current_password_error(
                request, user, request.POST.get("confirm_password", ""), _("Password is incorrect."))):
            # Долговременный доступ (пароль для читалок, Telegram, 2ФА) — только
            # с паролем: украденной сессии мало, чтобы закрепиться в аккаунте.
            errors[_PASSWORD_CONFIRMED_ACTIONS[action]] = pw_error

        elif action == "tg_notify":
            # Личная сводка новинок в Telegram. Включили — точка отсчёта
            # «сейчас», иначе первым сообщением пришла бы вся библиотека.
            from opds_catalog.autosync_hooks import latest_book_id
            want = request.POST.get("notify_new_books") == "on"
            if want and not profile.notify_new_books:
                profile.new_books_mark = latest_book_id()
            profile.notify_new_books = want
            profile.save(update_fields=["notify_new_books", "new_books_mark"])
            success = "telegram"

        elif action == "tg_code":
            from .telegram_users import new_link_code
            new_link_code(user)
            success = "telegram"

        elif action == "totp_start":
            from . import totp
            try:
                totp.begin(user)
            except ValueError:
                errors["totp"] = _("An authenticator app is already connected — turn it off first.")
            success = "totp"

        elif action in ("totp_confirm", "totp_disable") and login_codes.account_locked(user):
            errors["totp"] = login_codes.locked_message()

        elif action == "totp_confirm":
            from . import totp
            if totp.confirm(user, request.POST.get("code", "")):
                login_codes.clear_failures(user)
                activity.record(request, "totp_enabled")
                success = "totp_on"
            else:
                login_codes.note_failure(user, request)
                errors["totp"] = _("Wrong code — check that the time on the phone is correct and try again.")

        elif action == "totp_cancel":
            from .models import TotpDevice
            TotpDevice.objects.filter(user=user, confirmed=False).delete()
            success = "totp"

        elif action == "totp_disable":
            from . import totp
            if totp.verify(user, request.POST.get("code", "")):
                login_codes.clear_failures(user)
                totp.disable(user)
                activity.record(request, "totp_disabled")
                success = "totp_off"
            else:
                login_codes.note_failure(user, request)
                errors["totp"] = _("Wrong code.")

        elif action == "opds_new":
            from .opds_passwords import generate
            opds_new_password = generate(user)
            activity.record(request, "opds_password_created")
            success = "opds"

        elif action == "opds_revoke":
            from .opds_passwords import revoke
            if revoke(user):
                activity.record(request, "opds_password_revoked")
            success = "opds"

        elif action == "tg_unlink":
            from .models import TelegramLink
            from .telegram_users import unlink
            link = TelegramLink.objects.filter(user=user).first()
            if link is not None and link.linked:
                activity.record(request, "telegram_unlinked", telegram_name=link.telegram_name)
                unlink(link)
            success = "telegram"

        elif action == "delete":
            confirm_pw = request.POST.get("confirm_password", "")
            pw_error = current_password_error(request, user, confirm_pw, _("Password is incorrect."))
            if pw_error:
                errors["delete"] = pw_error
            else:
                activity.record(request, "account_deleted")
                logout(request)
                user.delete()
                return redirect(reverse("web:main"))

    return render(request, "sopds_profile.html", {
        "profile": profile,
        "errors": errors,
        "success": success,
        **_profile_telegram_context(user),
        "opds_record": OpdsPassword.objects.filter(user=user).first(),
        "opds_new_password": opds_new_password,
        "opds_url": request.build_absolute_uri(reverse("opds:main")),
        **_profile_totp_context(user),
        **_profile_devices_context(request, user),
        "own_sign_ins": activity.own_sign_ins(user),
        "my_reviews": _review_books(list(user.reviews.all()[:100])),
        "second_factor": login_codes.method_for(user) is not None,
        "password_rules": _rules_text(user),
        "tg_kept": tg_kept,
        "tg_only_channel": login_codes.telegram_is_only_channel(user),
        "book_limits": _profile_book_limits(user),
    })


def _profile_book_limits(user):
    """Раздел «Лимит книг» профиля: None — у суперпользователя лимитов нет."""
    from . import download_limits
    if not download_limits.applies(user):
        return None
    day, month = download_limits.limits(user)
    return {"day": day, "month": month, "usage": download_limits.usage(user)}


def _rules_text(user):
    from .password_rules import rules_text
    return rules_text(user)


@sopds_login(url="web:login")
@require_http_methods(["GET", "POST"])
def password_change_required(request):
    """Обязательная смена пароля: первый вход, пароль от суперпользователя или
    не по требованиям (password_rules.py). Пока не сменён — остальной сайт
    недоступен (PasswordChangeRequiredMiddleware)."""
    from django.contrib.auth import update_session_auth_hash

    from .password_rules import must_change, rules_text, set_must_change
    user = request.user
    if not must_change(user):
        return redirect(reverse("web:main"))
    error = None
    if request.method == "POST":
        old_pw = request.POST.get("old_password", "")
        new_pw = request.POST.get("new_password", "")
        error = current_password_error(request, user, old_pw, _("Current password is incorrect."))
        if error:
            pass
        elif new_pw != request.POST.get("confirm_password", ""):
            error = _("Passwords do not match.")
        elif new_pw == old_pw:
            error = _("The new password must differ from the current one.")
        else:
            error = _password_error(new_pw, user)
        if error is None:
            user.set_password(new_pw)
            user.save()
            update_session_auth_hash(request, user)
            from . import activity
            activity.record(request, "password_changed", required=True)
            _after_password_change(request, user)
            set_must_change(user, False)
            return redirect(reverse("web:main"))
    return render(request, "sopds_password_change.html",
                  {"breadcrumbs": [_("Change password")], "rules": rules_text(user), "error": error})


# Действия профиля, которые дают долговременный доступ к аккаунту, — с
# подтверждением паролем (действие → раздел для текста ошибки).
_PASSWORD_CONFIRMED_ACTIONS = {"opds_new": "opds", "tg_code": "telegram", "tg_unlink": "telegram",
                               "totp_start": "totp"}


def _after_password_change(request, user):
    """Смена пароля закрывает и другие пути входа: пароль для читалок,
    привязку Telegram и устройства, кроме текущего браузера (сессии браузеров
    завершает сам Django — в них хеш пароля).

    Telegram остаётся, только если он — единственный канал кода входа
    суперпользователя (login_codes.telegram_is_only_channel): отвязка закрыла
    бы вход ему самому. Тогда True — профиль предупреждает об этом."""
    from . import activity, devices, login_codes
    from .models import TelegramLink, UserDevice
    from .opds_passwords import revoke
    from .telegram_users import unlink
    if revoke(user):
        activity.record(request, "opds_password_revoked", user=user, actor=request.user, reason="password_change")
    keep = devices.current_device(request, user) if request.user.pk == user.pk else None
    UserDevice.objects.filter(user=user).exclude(pk=keep.pk if keep is not None else None).delete()
    link = TelegramLink.objects.filter(user=user).first()
    if link is None or not link.linked:
        return False
    if login_codes.telegram_is_only_channel(user):
        return True
    activity.record(request, "telegram_unlinked", user=user, actor=request.user,
                    telegram_name=link.telegram_name, reason="password_change")
    unlink(link)
    return False


def _profile_devices_context(request, user):
    """Раздел «Мои устройства» профиля (docs/devices-design.md)."""
    from . import devices
    from .models import UserDevice
    current = devices.current_device(request, user)
    return {"devices": list(UserDevice.objects.filter(user=user).order_by("-last_seen")),
            "current_device_id": current.pk if current is not None else None,
            "device_limit": devices.device_limit(user)}


def _profile_totp_context(user):
    """Раздел «Приложение-аутентификатор» профиля."""
    from . import totp
    pending = totp.pending_for(user)
    return {
        "totp_device": totp.device_for(user),
        "totp_pending_secret": pending.secret if pending else "",
        "totp_pending_uri": totp.provisioning_uri(pending.secret, user.username) if pending else "",
    }


def _profile_telegram_context(user):
    """Раздел «Telegram» профиля: привязан ли, действующий код и ссылка на бота."""
    from django.utils import timezone

    from .models import TelegramLink
    from .telegram_users import LINK_PREFIX, bot_username, telegram
    client, service = telegram()
    link = TelegramLink.objects.filter(user=user).first()
    ctx = {"telegram_enabled": client is not None, "tg_link": link, "tg_code": "", "tg_url": "", "tg_bot": ""}
    if client is None or link is None or link.linked:
        return ctx
    if link.code and link.code_expires and link.code_expires > timezone.now():
        ctx["tg_code"] = link.code
        try:
            ctx["tg_bot"] = bot_username(client, service)
        except Exception:  # без сети — останется только код
            logging.getLogger(__name__).warning("telegram: имя бота не получено", exc_info=True)
        if ctx["tg_bot"]:
            ctx["tg_url"] = f"https://t.me/{ctx['tg_bot']}?start={LINK_PREFIX}{link.code}"
    return ctx


# ── Управление пользователями (только суперпользователь) ─────────────────────
#
# Роли две: «Пользователь» и «Суперпользователь» (is_superuser + is_staff —
# второй флаг нужен fb2parser и /admin/). «admin» — только имя учётной записи.

ROLE_USER = "user"
ROLE_SUPERUSER = "superuser"


def _set_role(user, role):
    user.is_superuser = user.is_staff = (role == ROLE_SUPERUSER)


def _role_of(user):
    return ROLE_SUPERUSER if user.is_superuser else ROLE_USER


def _password_error(password, user):
    """Текст ошибки AUTH_PASSWORD_VALIDATORS или None."""
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError
    try:
        validate_password(password, user)
    except ValidationError as e:
        return " ".join(e.messages)
    return None


def _users_context():
    """Пользователи для страницы управления: с устройствами и действующим
    лимитом (docs/devices-design.md)."""
    from django.contrib.auth.models import User as DjangoUser

    from . import devices, download_limits
    users = list(DjangoUser.objects.all().order_by("username").select_related("profile")
                 .prefetch_related("devices"))
    for u in users:
        u.device_list = sorted(u.devices.all(), key=lambda d: d.last_seen, reverse=True)
        u.device_limit = devices.device_limit(u)
        profile = getattr(u, "profile", None)
        u.personal_device_limit = profile.max_devices if profile is not None else None
        u.personal_downloads_per_day = profile.downloads_per_day if profile is not None else None
        u.personal_downloads_per_month = profile.downloads_per_month if profile is not None else None
        if not u.is_superuser:
            u.download_usage = download_limits.usage(u)
    default_day, default_month = download_limits.default_limits()
    from fb2parser_core.settings_manager import SettingsManager
    from opds_catalog.sopds_config import sopds_cfg as config

    from .usernames import case_conflicts
    autosync = SettingsManager(_site_config_path()).get_autosync_settings()
    return {"users": users, "default_device_limit": int(config.SOPDS_DEVICES_PER_USER or 0),
            "default_downloads_per_day": default_day, "default_downloads_per_month": default_month,
            "download_rate_books": download_limits.RATE_BOOKS,
            "download_rate_minutes": int(download_limits.RATE_WINDOW.total_seconds() // 60),
            "case_conflicts": case_conflicts(),
            "opds_app_passwords_only": bool(config.SOPDS_OPDS_APP_PASSWORDS_ONLY),
            "admin_login_code": bool(autosync.get("admin_login_code"))}


def _users_list_error(request, error):
    return _settings_page(request, "users", users_error=error, status=422)


@sopds_admin(url="web:login")
@require_http_methods(["GET"])
def users_list(request):
    """Вкладка «Пользователи» страницы настроек (адрес — для ссылок и возврата
    после действий с пользователями)."""
    tab = request.GET.get("tab", "")
    return _settings_page(request, tab if tab in _SETTINGS_TABS else "users")


def _site_config_path():
    import os
    return os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "fb2_data", "settings", "config.json"))


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def users_settings(request):
    """Настройки на странице пользователей: устройств на пользователя по
    умолчанию и «Безопасность входа» (второй фактор для суперпользователей,
    пароли для читалок). Отдельно от общей формы настроек: та их не
    присылает и иначе сбрасывала бы при каждом сохранении."""
    from fb2parser_core.settings_manager import SettingsManager
    sm = SettingsManager(_site_config_path())
    before = _settings_snapshot(sm)
    errors = []
    raw = request.POST.get('devices_per_user', '').strip()
    try:
        sm.settings.setdefault('sopds', {})['devices_per_user'] = max(0, int(raw or 0))
    except ValueError:
        errors.append(_("Device limit must be a whole number (0 — no limit)."))
    for key in ('downloads_per_day', 'downloads_per_month'):
        if key not in request.POST:
            continue
        raw = request.POST.get(key, '').strip()
        try:
            sm.settings.setdefault('sopds', {})[key] = max(0, int(raw or 0))
        except ValueError:
            errors.append(_("Book limit must be a whole number (0 — no limit)."))
    sm.settings['autosync'] = sm.get_autosync_settings()
    weakens = ((sm.settings['autosync'].get('admin_login_code') and request.POST.get('admin_login_code') != 'on')
               or (sm.settings.get('sopds', {}).get('opds_app_passwords_only')
                   and request.POST.get('opds_app_passwords_only') != 'on'))
    confirm_error = weakens and _security_confirm_error(request)
    if confirm_error:
        return _users_list_error(request, confirm_error)
    errors.extend(_apply_login_security(sm, request.POST, request.user))
    sm.save()
    _record_settings(request, before, sm, "users")
    if errors:
        return _users_list_error(request, " ".join(str(e) for e in errors))
    return redirect(reverse("web:users_list") + "?saved=1#user-settings")


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def user_create(request):
    from django.contrib.auth.models import User as DjangoUser

    from .usernames import username_taken
    username = request.POST.get("username", "").strip()
    password = request.POST.get("password", "").strip()
    role = request.POST.get("role", "user")
    error = None
    if not username or not password:
        error = _("Username and password are required.")
    elif username_taken(username):                       # «Anna» при существующей «anna» — тоже занято
        error = _("User with this username already exists.")
    else:
        future = DjangoUser(username=username)
        _set_role(future, role)                          # требования к паролю — по роли
        error = _password_error(password, future)
    if not error and role == ROLE_SUPERUSER:
        error = _security_confirm_error(request)
    if error:
        return _users_list_error(request, error)
    user = DjangoUser.objects.create_user(username=username, password=password)
    _set_role(user, role)
    user.save()
    from .password_rules import set_must_change
    set_must_change(user, True)                          # при первом входе — свой пароль
    from . import activity
    activity.record(request, "user_created", user=user, actor=request.user, role=_role_of(user))
    return redirect(reverse("web:users_list"))


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def user_edit(request, user_id):
    from django.contrib.auth.models import User as DjangoUser
    user = get_object_or_404(DjangoUser, pk=user_id)
    role = request.POST.get("role", ROLE_USER)
    if user.pk == request.user.pk and role != ROLE_SUPERUSER:
        # Снять роль с себя — остаться без доступа к управлению (а то и без
        # единственного суперпользователя).
        return _users_list_error(request, _("You cannot remove the superuser role from yourself."))
    password = request.POST.get("password", "").strip()
    old_role = _role_of(user)
    if ROLE_SUPERUSER in (old_role, role) and (password or role != old_role):
        # Пароль суперпользователя (и свой) и роль суперпользователя — только
        # с паролем: иначе украденная сессия меняла бы владельцу пароль.
        error = _security_confirm_error(request)
        if error:
            return _users_list_error(request, error)
    _set_role(user, role)                                # требования к паролю — по новой роли
    if password:
        error = _password_error(password, user)
        if error:
            return _users_list_error(request, error)
        user.set_password(password)
        user.save()
        from . import activity
        from .password_rules import set_must_change
        if user.pk == request.user.pk:
            from django.contrib.auth import update_session_auth_hash
            update_session_auth_hash(request, user)
            set_must_change(user, False)
            activity.record(request, "password_changed")
        else:
            set_must_change(user, True)                  # пароль задал суперпользователь — сменит при входе
            activity.record(request, "password_set", user=user, actor=request.user)
        _after_password_change(request, user)
    if "max_devices" in request.POST:
        raw = request.POST.get("max_devices", "").strip()
        if raw and not raw.isdigit():
            return _users_list_error(request, _("Device limit must be a whole number (0 — no limit)."))
        from .models import UserProfile
        old_limit = UserProfile.objects.filter(user=user).values_list("max_devices", flat=True).first()
        new_limit = int(raw) if raw else None
        UserProfile.objects.update_or_create(user=user, defaults={"max_devices": new_limit})
        if old_limit != new_limit:
            from . import activity
            activity.record(request, "device_limit_changed", user=user, actor=request.user,
                            limit=f"{_limit_text(old_limit)} → {_limit_text(new_limit)}")
    if "downloads_per_day" in request.POST or "downloads_per_month" in request.POST:
        error = _save_download_limits(request, user)
        if error:
            return _users_list_error(request, error)
    _set_role(user, role)
    user.save()
    if _role_of(user) != old_role:
        from . import activity
        activity.record(request, "role_changed", user=user, actor=request.user,
                        role=f"{old_role} → {_role_of(user)}")
    return redirect(reverse("web:users_list"))


def _save_download_limits(request, user):
    """Личные лимиты книг из строки таблицы пользователей
    (docs/download-limits-design.md): пусто — по умолчанию, 0 — без ограничений."""
    from .models import UserProfile
    values = {}
    for key in ("downloads_per_day", "downloads_per_month"):
        raw = request.POST.get(key, "").strip()
        if raw and not raw.isdigit():
            return _("Book limit must be a whole number (0 — no limit).")
        values[key] = int(raw) if raw else None
    profile, _created = UserProfile.objects.get_or_create(user=user)
    old = (profile.downloads_per_day, profile.downloads_per_month)
    new = (values["downloads_per_day"], values["downloads_per_month"])
    if old != new:
        profile.downloads_per_day, profile.downloads_per_month = new
        profile.save(update_fields=["downloads_per_day", "downloads_per_month"])
        from . import activity
        activity.record(request, "download_limit_changed", user=user, actor=request.user,
                        download_limits=f"{_limit_text(old[0])} / {_limit_text(old[1])} → "
                                        f"{_limit_text(new[0])} / {_limit_text(new[1])}")
    return None


def _limit_text(limit):
    """Личный лимит устройств для журнала: пусто — «по умолчанию»."""
    return "default" if limit is None else str(limit)


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def user_device_delete(request, user_id, device_id):
    """Суперпользователь удаляет устройство пользователя — освободить место
    (потерян телефон, а войти, чтобы удалить самому, нельзя: лимит)."""
    from . import activity
    from .models import UserDevice
    device = UserDevice.objects.select_related("user").filter(pk=device_id, user_id=user_id).first()
    if device is not None:
        activity.record(request, "device_deleted", user=device.user, actor=request.user, device=device)
        device.delete()
    return redirect(reverse("web:users_list") + f"#user-{user_id}")


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def user_telegram_unlink(request, user_id):
    """Админ отвязывает Telegram пользователя (и удаляет его из канала)."""
    from django.contrib.auth.models import User as DjangoUser

    from .models import TelegramLink
    from .telegram_users import unlink
    user = get_object_or_404(DjangoUser, pk=user_id)
    link = TelegramLink.objects.filter(user=user).first()
    if link is not None and link.linked:
        from . import activity
        activity.record(request, "telegram_unlinked", user=user, actor=request.user,
                        telegram_name=link.telegram_name)
        unlink(link)
    return redirect(reverse("web:users_list"))


# ── Журнал действий (docs/activity-log-design.md) ───────────────────────────

def _journal_context(request, summary=True):
    """Вкладка «Журнал»: фильтры из адреса, страница строк, сводка за
    сегодня, сроки хранения."""
    from urllib.parse import urlencode

    from django.contrib.auth.models import User as DjangoUser

    from . import activity
    filters = activity.filters_from(request.GET)
    rows, more, last_day = activity.page_of(filters, request.GET.get("after_day", ""))
    query = urlencode({k: ("1" if v is True else v) for k, v in filters.items() if k != "page" and v})
    context = {
        "journal_rows": rows,
        "journal_more": more,
        "journal_next": f"{query}&page={filters['page'] + 1}&after_day={last_day}",
        "journal_filters": filters,
    }
    if summary:
        context.update({
            "journal_summary": activity.summary_today(),
            "journal_users": DjangoUser.objects.order_by("username").only("id", "username"),
            "journal_periods": list(activity.PERIODS.items()),
            "journal_categories": [(k, icon, label) for k, (icon, label) in activity.CATEGORIES.items()],
            "journal_channels": [(k, icon, label) for k, (icon, label) in activity.CHANNELS.items()],
            "journal_keep": activity.keep_days(),
            "journal_saved": request.GET.get("journal_saved") == "1",
        })
    return context


@sopds_admin(url="web:login")
@require_http_methods(["GET"])
def journal(request):
    """Журнал действий: страница настроек на вкладке «Журнал»; запрос htmx
    (фильтры, «Показать ещё») — только строки."""
    if request.GET.get("format") == "csv":
        return _journal_csv(request)
    if request.headers.get("HX-Request"):
        return render(request, "sopds_journal_rows.html", _journal_context(request, summary=False))
    tab = request.GET.get("tab", "journal")              # переключение вкладок меняет ?tab= в адресе
    return _settings_page(request, tab if tab in _SETTINGS_TABS else "journal")


def _journal_csv(request):
    """Выгрузка журнала по фильтрам адреса — CSV (UTF-8 с BOM: Excel
    открывает кириллицу без вопросов)."""
    import csv
    import itertools

    from django.http import StreamingHttpResponse

    from . import activity

    class _Echo:
        def write(self, value):
            return value

    writer = csv.writer(_Echo())
    rows = itertools.islice(activity.csv_rows(activity.filters_from(request.GET)), activity.CSV_LIMIT + 1)
    stream = itertools.chain(["\ufeff"], (writer.writerow(row) for row in rows))
    response = StreamingHttpResponse(stream, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="journal-{timezone.localdate():%Y-%m-%d}.csv"'
    return response


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def journal_retention(request):
    """Сроки хранения журнала, дней (0 — бессрочно)."""
    from fb2parser_core.settings_manager import SettingsManager
    sm = SettingsManager(_site_config_path())
    before = _settings_snapshot(sm)
    values = {}
    for key in ("activity_keep_security_days", "activity_keep_reading_days"):
        raw = request.POST.get(key, "").strip()
        if not raw.isdigit():
            error = _("Retention must be a whole number of days (0 — keep forever).")
            return render(request, "sopds_settings.html", _settings_context(request, sm, "journal", [error]),
                          status=422)
        values[key] = int(raw)
    sm.settings.setdefault("sopds", {}).update(values)
    sm.save()
    _record_settings(request, before, sm, "journal")
    return redirect(reverse("web:journal") + "?journal_saved=1")


@sopds_admin(url="web:login")
@require_http_methods(["POST"])
def user_delete(request, user_id):
    from django.contrib.auth.models import User as DjangoUser
    user = get_object_or_404(DjangoUser, pk=user_id)
    if user.pk != request.user.pk:
        from . import activity
        activity.record(request, "user_deleted", user=user, actor=request.user)
        user.delete()
    return redirect(reverse("web:users_list"))
