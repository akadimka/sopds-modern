"""Индекс дублей по тексту строится в фоне, синхронизация его не ждёт
(docs/text-duplicates-design.md, «Открытое», п. 3; 2026-12-04).

Первое построение на основном сервере шло ~6 часов внутри синхронизации
порции во «Входящих», а команда library_text_index параллельно читала ту же
библиотеку второй раз. Теперь:
- построитель один (замок LibraryMemory.build_index), его запускает служба при
  старте или синхронизация (fb2parser_bridge.start_index_build);
- синхронизация дочитывает индекс сама, только если читать немного
  (SYNC_INDEX_LIMIT_BYTES); иначе — без проверки по тексту, с пометкой в
  итогах, а перенесённые книги проверяются после построения (ничего не
  удаляя — решение за человеком).
"""
import json
import time

import pytest

from fb2parser_core import library_memory
from fb2parser_core.library_memory import LibraryMemory
from fb2parser_core.sync_lock import SyncBusy, sync_lock
from tests.integration.fb2parser_core.test_ownership_in_operations import (  # noqa: F401
    lib,
    users,
)
from tests.integration.fb2parser_core.test_sync_text_duplicates import (
    NOVEL,
    _book,
    _svc,
)

pytestmark = pytest.mark.django_db


def test_sync_skips_text_check_while_index_is_missing_and_checks_books_after(tmp_path, lib, users, monkeypatch):
    kept = _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Луна.fb2", NOVEL, "Луна")
    scan = tmp_path / "in"
    dup = _book(scan / "Петров Пётр" / "Ночное светило [litres].fb2", NOVEL[:-5] + ["Реклама магазина."],
                "Ночное светило", author=("Пётр", "Петров"))
    monkeypatch.setattr(library_memory, "SYNC_INDEX_LIMIT_BYTES", 0)    # «читать слишком много»
    svc = _svc(tmp_path, lib, scan)
    started = []
    svc.memory.start_build = lambda: started.append(True)

    stats = svc.synchronize(allowed_folders={str(scan / "Петров Пётр")})

    assert started == [True]                                # построение запущено в фоне
    assert stats["text_check_skipped"] == {"done": 0, "total": 1, "since": None}
    assert stats["text_duplicate_notes"] == [] and stats["library_inside_notes"] == []
    assert not dup.exists()                                 # перенесён как обычно — не удалён как дубль
    [moved] = [m["path"] for m in stats["moved_books"]]
    moved = moved.replace("\\", "/")
    assert (lib / moved).exists()
    assert svc.memory.unchecked_count() == 1

    result = svc.memory.build_index(lib)                          # фоновая команда library_text_index
    assert result["found"] == [{"path": moved, "kind": "same",
                                "other": kept.relative_to(lib).as_posix(), "share": result["found"][0]["share"]}]
    assert result["found"][0]["share"] >= 90
    assert svc.memory.unchecked_count() == 0
    status = svc.memory.build_status()
    assert status["finished"] and status["found"] == result["found"]
    assert (lib / moved).exists() and kept.exists()          # ничего не удалено


def test_while_index_is_being_built_nothing_else_reads_the_library(tmp_path, lib, users):
    _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Луна.fb2", NOVEL, "Луна")
    memory = LibraryMemory(tmp_path / "memory.db")
    started = []
    memory.start_build = lambda: started.append(True)
    with sync_lock(memory.build_lock_path, "library_text_index"):
        memory._write_build_status({"done": 5, "total": 9})
        stats, building = memory.refresh_for_sync(lib)
        assert stats is None and building["done"] == 5 and building["total"] == 9
        assert memory.refresh(lib, limit_bytes=0)["pending"] == 1     # ничего не прочитано
        with pytest.raises(SyncBusy):
            memory.build_index(lib)                                       # второй построитель
    assert started == []
    assert memory.build_state() is None
    stats, building = memory.refresh_for_sync(lib)                  # замок снят, читать немного — сразу
    assert building is None and stats["updated"] == 1


def test_small_refresh_still_happens_in_sync(tmp_path, lib, users):
    _book(lib / "Фантастика" / "Иванов Иван" / "Иванов Иван - Луна.fb2", NOVEL, "Луна")
    memory = LibraryMemory(tmp_path / "memory.db")
    memory.start_build = lambda: pytest.fail("небольшое обновление не должно запускать построение")
    stats, building = memory.refresh_for_sync(lib)
    assert building is None and stats == {"total": 1, "updated": 1, "removed": 0, "pending": 0}


def _bridge_settings(tmp_path, monkeypatch, watch=True):
    from fb2parser_web import fb2parser_bridge as bridge
    library = tmp_path / "lib"
    library.mkdir(exist_ok=True)
    (tmp_path / "watch").mkdir(exist_ok=True)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"library_path": str(library),
                                  "autosync": {"watch_folder": str(tmp_path / "watch") if watch else ""}}),
                      encoding="utf-8")
    monkeypatch.setattr(bridge, "_config_path", lambda: str(config))
    monkeypatch.setattr(bridge, "_memory_path", lambda: str(tmp_path / "memory.db"))
    monkeypatch.setattr(bridge, "_index_spawned_at", 0.0)
    return bridge, library


def test_service_start_builds_index_only_where_the_library_is_synchronized(tmp_path, monkeypatch):
    bridge, library = _bridge_settings(tmp_path, monkeypatch, watch=False)
    _book(library / "Фантастика" / "Иванов Иван" / "Луна.fb2", NOVEL, "Луна")
    monkeypatch.setattr(library_memory, "SYNC_INDEX_LIMIT_BYTES", 0)
    spawned = []
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd))
    assert bridge.ensure_index_build() is False             # зеркало: папки наблюдения нет
    bridge, _ = _bridge_settings(tmp_path, monkeypatch, watch=True)
    assert bridge.ensure_index_build() is True
    [cmd] = spawned
    assert cmd[-2:] == ["library_text_index", "--background"]
    assert bridge.start_index_build() is False              # только что запущен — второй раз нет
    assert len(spawned) == 1


def test_inbox_shows_index_build_progress(tmp_path, monkeypatch):
    bridge, _library = _bridge_settings(tmp_path, monkeypatch)
    memory = bridge.get_library_memory()
    memory.add_unchecked(["Фантастика/Иванов Иван/Луна.fb2"])
    with sync_lock(memory.build_lock_path, "library_text_index"):
        memory._write_build_status({"done": 9000, "total": 23362, "started": time.time()})
        view = bridge.index_build_view()
    assert view["building"]["done"] == 9000 and view["percent"] == 38 and view["unchecked"] == 1
    memory._write_build_status({"finished": time.time(), "found": [{"path": "a", "kind": "same",
                                                                     "other": "b", "share": 99}]})
    view = bridge.index_build_view()
    assert view["building"] is None and view["found"][0]["other"] == "b"
