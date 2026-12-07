"""«Сверка автора» во «Входящих» (2026-12-04, «Маракотова бездна» Дойла).

Синхронизация держит книгу, если в библиотеке та же серия и название с
другим составом авторов, а текст не совпал. Во «Входящих» у такой книги —
сравнение с книгой библиотеки (авторы, размеры, доли общего текста, вывод) и
кнопки: удалить пришедшую или перенести её в библиотеку — только эту книгу.
Если библиотечная целиком входит в пришедшую, сверки нет: пришедшая уходит
сама, вошедшая удаляется (кроме книги, которую кто-то читает).
"""
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from fb2parser_core.autosync_service import (
    MODE_AUTO,
    RECONCILE_DIFFERENT,
    RECONCILE_EDITION,
    RECONCILE_LIBRARY_INSIDE,
    AutosyncService,
)
from fb2parser_core.genres_manager import GenresManager
from fb2parser_core.library_memory import LibraryMemory
from fb2parser_core.synchronization import _CREATE_BOOKS_SQL, SynchronizationService
from fb2parser_web.fb2parser_bridge import _config_path

OLD = time.time() - 3 * 3600

_FB2 = """<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">
<description>
<title-info>
<genre>{genre}</genre>
{authors}
<book-title>Звезды 1</book-title>
<sequence name="Звезды" number="1"/>
</title-info>
</description>
<body><section>{paras}</section></body>
</FictionBook>
"""


def _book(path, authors, paras, genre="sf_action"):
    path.parent.mkdir(parents=True, exist_ok=True)
    xml_authors = "".join(f"<author><first-name>{f}</first-name><last-name>{last}</last-name></author>"
                          for f, last in authors)
    text = "".join(f"<p>{word} абзац номер {i}: корабль летит к далёким звёздам сквозь тьму.</p>"
                   for word, rng in paras for i in rng)
    path.write_text(_FB2.format(genre=genre, authors=xml_authors, paras=text), encoding="utf-8")
    os.utime(path, (OLD, OLD))
    return path


IVANOV = [("Иван", "Иванов")]
WITH_PETROV = [("Иван", "Иванов"), ("Пётр", "Петров")]


def _setup(tmp_path, monkeypatch, incoming_paras, confidence=0.8):
    """Библиотека: «Звезды 1» Иванова (абзацы «Первый» 0..399); во входящих —
    «Звезды 1» Иванова и Петрова с заданным текстом."""
    lib = tmp_path / "lib"
    library_book = _book(lib / "Фантастика" / "Иванов Иван" / "Звезды" / "Иванов Иван - Звезды 1.fb2",
                         IVANOV, [("Первый", range(400))], genre="Фантастика")
    for n in (2, 3):     # серия известна библиотеке — жанр решается сам
        _book(lib / "Фантастика" / "Иванов Иван" / "Звезды" / f"Иванов Иван - Звезды {n}.fb2",
              IVANOV, [(f"Том{n}", range(5))], genre="Фантастика")
    watch = tmp_path / "watch"
    incoming = _book(watch / "Порция" / "Иванов, Петров - Звезды 1.fb2", WITH_PETROV, incoming_paras)

    # книга библиотеки известна синхронизации (как после её прошлого прогона)
    with sqlite3.connect(tmp_path / "sync_cache.db") as conn:
        conn.execute(_CREATE_BOOKS_SQL)
        conn.execute("INSERT INTO books (author, series, series_number, title, file_path) VALUES (?, ?, ?, ?, ?)",
                     ("Иванов Иван", "Звезды", "1", "Звезды 1",
                      "Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды 1.fb2"))

    gm = GenresManager(str(tmp_path / "genres.xml"))
    gm.load()
    gm.add_node("Фантастика")

    def make_sync():
        sync = SynchronizationService(_config_path())
        sync.library_path = lib
        sync.db_path = tmp_path / "sync_cache.db"
        return sync

    svc = AutosyncService(_config_path(), LibraryMemory(tmp_path / "mem.db"), gm,
                          lock_path=str(tmp_path / "sync.lock"), sync_factory=make_sync,
                          compile_fn=lambda *a, **k: {"ok": 0, "fail": 0})
    monkeypatch.setattr(svc.settings, "get_library_path", lambda: str(lib))
    svc.cfg.update(mode=MODE_AUTO, watch_folder=str(watch), quiet_minutes=30, confidence=confidence,
                   telegram_token="", telegram_channel="", telegram_admin_chat="", telegram_proxy="",
                   public_url="")
    skip = tmp_path / "skip.json"
    monkeypatch.setattr("fb2parser_core.synchronization._RECONCILIATION_SKIP_PATH", skip)
    svc.run()
    return svc, lib, watch, library_book, incoming


def _reconcile_unit(svc):
    units = [u for b in svc.inbox() for u in b.units if u.reconcile]
    assert len(units) == 1, [(u.files, u.blocker) for b in svc.inbox() for u in b.units]
    return units[0]


def test_different_books_get_comparison_and_move_as_separate(tmp_path, monkeypatch):
    svc, lib, watch, library_book, incoming = _setup(tmp_path, monkeypatch, [("Второй", range(400))])
    unit = _reconcile_unit(svc)
    rel = unit.files[0]
    assert unit.reconcile[0]["existing_author"] == "Иванов Иван"

    info = svc.reconcile_info(rel)
    assert info["verdict"] == RECONCILE_DIFFERENT
    assert info["library"]["path"] == "Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды 1.fb2"
    assert info["incoming"]["paras"] == 400 and info["library"]["paras"] == 400
    assert info["incoming_in_library"] == 0 and info["library_in_incoming"] == 0
    assert svc.reconcile_info("../lib/Фантастика/x.fb2") is None    # только внутри папки наблюдения

    assert svc.reconcile_allow_move(rel)
    result = svc.decide(unit.batch, {unit.uid: unit.genre or "Фантастика"}, only=[rel])
    assert result.status == "done", result.error
    assert not incoming.exists() and library_book.exists()
    assert len(result.moved) == 1


def test_fuller_incoming_book_replaces_the_library_one_by_itself(tmp_path, monkeypatch):
    """Пришёл сборник «Титан Империи 1-8», в библиотеке — т. 1 с неполным
    составом авторов (2026-12-04): не сверка, а пополнение — сам."""
    svc, lib, watch, library_book, incoming = _setup(
        tmp_path, monkeypatch, [("Первый", range(400)), ("Продолжение", range(400))])

    assert not incoming.exists()
    assert not library_book.exists(), "библиотечная книга входит в пришедшую — синхронизация её убирает"
    assert not [u for b in svc.inbox() for u in b.units]
    run = svc.journal.last_run()
    assert '"reconciliation_notes": []' in run["summary"] and '"removed": true' in run["summary"]


def test_fuller_incoming_waits_when_the_library_book_is_being_read(tmp_path, monkeypatch):
    """Вошедшую книгу кто-то читает — синхронизация её не удалит, решает
    человек: «Заменить» не предлагается, только перенос отдельной книгой."""
    from fb2parser_core import ownership_hooks
    monkeypatch.setattr(ownership_hooks, "in_use", lambda path: True)
    svc, lib, watch, library_book, incoming = _setup(
        tmp_path, monkeypatch, [("Первый", range(400)), ("Продолжение", range(400))])
    rel = _reconcile_unit(svc).files[0]

    info = svc.reconcile_info(rel)
    assert info["verdict"] == RECONCILE_LIBRARY_INSIDE and info["library"]["in_use"] is True
    assert info["library_in_incoming"] == 100 and info["incoming_in_library"] < 90
    assert incoming.exists() and library_book.exists()


def test_delete_removes_only_a_book_on_the_author_check(tmp_path, monkeypatch):
    svc, lib, watch, library_book, incoming = _setup(tmp_path, monkeypatch, [("Второй", range(400))])
    rel = _reconcile_unit(svc).files[0]
    other = _book(watch / "Порция" / "Другая.fb2", IVANOV, [("Иное", range(3))])

    assert not svc.reconcile_delete(str(other.relative_to(watch)))     # не на сверке — не трогаем
    assert svc.reconcile_delete(rel)
    assert not incoming.exists() and other.exists() and library_book.exists()
    assert svc.reconcile_info(rel) is None


@pytest.mark.django_db
def test_inbox_page_shows_compare_button_and_views_act(tmp_path, monkeypatch, client, settings):
    from django.contrib.auth.models import User
    from django.urls import reverse

    import fb2parser_web.fb2parser_bridge as bridge
    import fb2parser_web.views as views
    from sopds_web_backend.models import ActivityEvent

    settings.STORAGES = {**settings.STORAGES,
                         "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}}
    svc, lib, watch, library_book, incoming = _setup(tmp_path, monkeypatch, [("Второй", range(400))])
    monkeypatch.setattr(bridge, "get_autosync_service", lambda: svc)
    views.inbox_job.reset()
    client.force_login(User.objects.create_superuser("staff", password="Kx7#vQ2!mLp9"))
    rel = _reconcile_unit(svc).files[0]

    page = client.get(reverse("fb2parser:inbox")).content.decode("utf-8")
    assert reverse("fb2parser:inbox_reconcile") in page and "Иванов Иван - Звезды 1.fb2" in page

    panel = client.get(reverse("fb2parser:inbox_reconcile"), {"file": rel, "slot": "1"}).content.decode("utf-8")
    assert "0%" in panel and 'hx-confirm="' in panel and '"action": "move"' in panel
    assert 'hx-target="#inbox-status-1"' in panel
    assert "Иванов Иван - Звезды 1.fb2" in panel                    # с какой книгой конфликт — названо до действия

    class _SyncThread:
        def __init__(self, target, args=(), daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(views, "threading", SimpleNamespace(Thread=_SyncThread))
    client.post(reverse("fb2parser:inbox_reconcile"), {"action": "move", "file": rel, "slot": "1"})
    assert not incoming.exists() and library_book.exists()           # разные книги — обе в библиотеке
    assert views.inbox_job.get()["moved"] == 1
    event = ActivityEvent.objects.get(action="inbox_reconciled")
    assert event.details["decision"] == "move" and event.details["book"] == os.path.basename(rel)


@pytest.mark.django_db
def test_delete_view_and_ordinary_user_is_refused(tmp_path, monkeypatch, client, settings):
    from django.contrib.auth.models import User
    from django.urls import reverse

    import fb2parser_web.fb2parser_bridge as bridge
    import fb2parser_web.views as views

    svc, lib, watch, library_book, incoming = _setup(tmp_path, monkeypatch, [("Второй", range(400))])
    monkeypatch.setattr(bridge, "get_autosync_service", lambda: svc)
    views.inbox_job.reset()
    rel = _reconcile_unit(svc).files[0]

    client.force_login(User.objects.create_user("reader", password="Kx7#vQ2!mLp9"))
    assert client.post(reverse("fb2parser:inbox_reconcile"), {"action": "delete", "file": rel}).status_code in (302, 403)
    assert incoming.exists()

    client.force_login(User.objects.create_superuser("staff", password="Kx7#vQ2!mLp9"))
    panel = client.get(reverse("fb2parser:inbox_reconcile"), {"file": rel, "slot": "1"}).content.decode("utf-8")
    assert '"action": "move"' in panel and "Иванов Иван - Звезды 1.fb2" in panel
    done = client.post(reverse("fb2parser:inbox_reconcile"), {"action": "delete", "file": rel}).content.decode("utf-8")
    assert "🗑️" in done and not incoming.exists() and library_book.exists()


def test_book_kept_after_a_decision_shows_the_author_check(tmp_path, monkeypatch):
    """Книга ждала жанра; человек выбрал жанр, а синхронизация оставила её на
    сверке автора. Раньше строка «Входящих» продолжала говорить «голоса
    разделились» — без объяснения и кнопок (2026-12-04, «Эксклюзивная классика»)."""
    svc, lib, watch, library_book, incoming = _setup(tmp_path, monkeypatch, [("Второй", range(400))],
                                                     confidence=1.01)
    unit = svc.inbox()[0].units[0]
    assert unit.blocker != "sync_kept" and not unit.reconcile         # ждёт жанра

    result = svc.decide(unit.batch, {unit.uid: "Фантастика"})
    assert result.status == "done" and result.kept == 1 and incoming.exists()

    after = _reconcile_unit(svc)
    assert after.blocker == "sync_kept" and after.genre == "Фантастика"
    assert after.reconcile[0]["existing_file_path"].endswith("Иванов Иван - Звезды 1.fb2")


def test_partly_matching_text_is_another_edition(tmp_path, monkeypatch):
    svc, lib, watch, library_book, incoming = _setup(
        tmp_path, monkeypatch, [("Первый", range(300)), ("Иной", range(100))])
    info = svc.reconcile_info(_reconcile_unit(svc).files[0])
    assert info["verdict"] == RECONCILE_EDITION
    assert 50 <= info["incoming_in_library"] < 90 and 50 <= info["library_in_incoming"] < 90
    assert info["library_fuller"] is True


def test_author_check_survives_a_later_automatic_run(tmp_path, monkeypatch):
    """После решения следующий автозапуск снова оценивает книгу («не на что
    опереться») и до синхронизации не доводит — сверка и кнопки всё равно
    видны (2026-12-07, «Одиночество в Сети» Вишневского)."""
    svc, lib, watch, library_book, incoming = _setup(tmp_path, monkeypatch, [("Второй", range(400))],
                                                     confidence=1.01)
    unit = svc.inbox()[0].units[0]
    svc.decide(unit.batch, {unit.uid: "Фантастика"})
    os.utime(incoming, (OLD, OLD))                     # жанр записан — файл «затих»

    svc.run()

    after = [u for b in svc.inbox() for u in b.units]
    assert len(after) == 1 and after[0].blocker != "sync_kept"
    assert after[0].reconcile and after[0].reconcile[0]["existing_author"] == "Иванов Иван"

    library_book.unlink()                              # книги библиотеки больше нет — и сверки нет
    assert not [u for b in svc.inbox() for u in b.units if u.reconcile]


def test_replace_puts_the_incoming_book_in_place_of_the_library_one(tmp_path, monkeypatch):
    """«Заменить библиотечную пришедшей» — при любом выводе сравнения: пришедшая
    переносится, книга библиотеки удаляется, владельцы и отзывы — новой
    (2026-12-07, решение пользователя)."""
    from fb2parser_core import ownership_hooks
    merged = []
    monkeypatch.setattr(ownership_hooks, "merge", lambda sources, target, keep_sources=False:
                        merged.append(([str(s) for s in sources], str(target))))
    svc, lib, watch, library_book, incoming = _setup(tmp_path, monkeypatch, [("Второй", range(400))])
    unit = _reconcile_unit(svc)
    rel = unit.files[0]
    assert svc.reconcile_info(rel)["verdict"] == RECONCILE_DIFFERENT     # и для разных текстов

    replace = svc.reconcile_replacement(rel)
    assert replace == {rel: "Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды 1.fb2"}
    result = svc.decide(unit.batch, {unit.uid: unit.genre}, only=[rel], replace=replace)

    assert result.status == "done", result.error
    assert not incoming.exists() and not library_book.exists()
    new = lib / result.moved[0]["library_path"]
    assert new.exists()
    assert merged == [([str(library_book)], str(new))]
    with sqlite3.connect(tmp_path / "sync_cache.db") as conn:
        assert not conn.execute("SELECT 1 FROM books WHERE file_path LIKE '%Иванов Иван - Звезды 1.fb2'").fetchall()
    notes = svc.journal.last_run()["summary"]
    assert '"replaced_library_notes"' in notes and '"removed": true' in notes


@pytest.mark.django_db
def test_replace_view_and_panel(tmp_path, monkeypatch, client, settings):
    from django.contrib.auth.models import User
    from django.urls import reverse

    import fb2parser_web.fb2parser_bridge as bridge
    import fb2parser_web.views as views
    from sopds_web_backend.models import ActivityEvent

    svc, lib, watch, library_book, incoming = _setup(tmp_path, monkeypatch, [("Второй", range(400))])
    monkeypatch.setattr(bridge, "get_autosync_service", lambda: svc)
    views.inbox_job.reset()
    client.force_login(User.objects.create_superuser("staff", password="Kx7#vQ2!mLp9"))
    rel = _reconcile_unit(svc).files[0]

    panel = client.get(reverse("fb2parser:inbox_reconcile"), {"file": rel, "slot": "1"}).content.decode("utf-8")
    assert '"action": "replace"' in panel and '"action": "move"' in panel
    assert "different texts" in panel                       # в окне подтверждения — предупреждение

    class _SyncThread:
        def __init__(self, target, args=(), daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(views, "threading", SimpleNamespace(Thread=_SyncThread))
    client.post(reverse("fb2parser:inbox_reconcile"), {"action": "replace", "file": rel, "slot": "1"})
    assert not incoming.exists() and not library_book.exists()
    assert views.inbox_job.get()["moved"] == 1
    assert ActivityEvent.objects.get(action="inbox_reconciled").details["decision"] == "replace"
