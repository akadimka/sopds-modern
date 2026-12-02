"""Чистка уже лежащих в библиотеке дублей по тексту (docs/text-duplicates-design.md,
«Чистка»; решения пользователя 2026-12-02): «входит в» — удаляется книга
внутри другой; «тот же текст» — остаётся одна копия по правилам, ничья —
спорная группа до решения пользователя (--keep)."""
import pytest
from django.core.management import call_command

from fb2parser_core import ownership_hooks
from fb2parser_core.library_memory import LibraryMemory
from fb2parser_core.text_duplicates_cleanup import apply_plan, plan_cleanup


def _paras(book, count, start=0):
    return [f"Абзац {i} из книги «{book}», в котором достаточно слов для отпечатка текста."
            for i in range(start, start + count)]


def _write(lib, rel, paras):
    path = lib / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"<p>{p}</p>" for p in paras)
    path.write_text(f'<?xml version="1.0" encoding="utf-8"?><FictionBook><description><title-info>'
                    f'<book-title>Книга</book-title></title-info></description><body>{body}</body></FictionBook>',
                    encoding="utf-8")
    return path


def _plan(tmp_path, lib, keep=()):
    mem = LibraryMemory(tmp_path / "memory.db")
    mem.refresh(lib)
    return plan_cleanup(mem, keep)


def _removed(plan):
    return {r.path: (r.kind, r.keep) for r in plan.removals}


NOVEL = _paras("Три товарища", 800)


def test_same_text_keeps_the_main_author_spelling(tmp_path):
    lib = tmp_path / "lib"
    _write(lib, "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Три товарища.fb2", NOVEL)
    _write(lib, "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Триумфальная арка.fb2",
           _paras("Арка", 800))
    _write(lib, "Фантастика/Мария Ремарк/Мария Ремарк - Три товарища.fb2", NOVEL)
    plan = _plan(tmp_path, lib)
    assert _removed(plan) == {"Фантастика/Мария Ремарк/Мария Ремарк - Три товарища.fb2": (
        "same", "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Три товарища.fb2")}
    assert plan.disputed == []


def test_same_text_rules_fuller_then_series_folder_then_no_store_mark(tmp_path):
    lib = tmp_path / "lib"
    _write(lib, "Триллер/Уорд Катриона/Уорд Катриона - Сандайл.fb2", NOVEL[:780])
    _write(lib, "Триллер/Уорд Катриона/Уорд Катриона - Сандайл [litres].fb2", NOVEL)          # полнее
    _write(lib, "Детектив/Иванов Иван/Луна/Иванов Иван - Луна.fb2", _paras("Луна", 800))      # в папке серии
    _write(lib, "Детектив/Иванов Иван/Иванов Иван - Луна.fb2", _paras("Луна", 800))
    _write(lib, "Детектив/Петров Пётр/Петров Пётр - Солнце [litres].fb2", _paras("Солнце", 800))
    _write(lib, "Детектив/Петров Пётр/Петров Пётр - Солнце.fb2", _paras("Солнце", 800))        # без пометки
    assert _removed(_plan(tmp_path, lib)) == {
        "Триллер/Уорд Катриона/Уорд Катриона - Сандайл.fb2": (
            "same", "Триллер/Уорд Катриона/Уорд Катриона - Сандайл [litres].fb2"),
        "Детектив/Иванов Иван/Иванов Иван - Луна.fb2": ("same", "Детектив/Иванов Иван/Луна/Иванов Иван - Луна.fb2"),
        "Детектив/Петров Пётр/Петров Пётр - Солнце [litres].fb2": (
            "same", "Детектив/Петров Пётр/Петров Пётр - Солнце.fb2"),
    }


def test_tie_is_disputed_until_the_user_names_the_copy_to_keep(tmp_path):
    lib = tmp_path / "lib"
    a = "Детектив/Акунин Борис/Акунин Борис - Провинциальный детективъ.fb2"
    b = "Приключения/Акунин Борис/Акунин Борис - Провинциальный детективъ.fb2"
    _write(lib, a, NOVEL)
    _write(lib, b, NOVEL)
    plan = _plan(tmp_path, lib)
    assert plan.removals == [] and plan.disputed == [sorted([a, b])]
    plan = _plan(tmp_path, lib, keep={b})
    assert _removed(plan) == {a: ("same", b)} and plan.disputed == []


def test_volumes_inside_compilation_and_omnibus_are_removed(tmp_path):
    lib = tmp_path / "lib"
    v1, v2 = _paras("Звезды 1", 600), _paras("Звезды 2", 600)
    comp = "Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды (Дилогия).fb2"
    _write(lib, comp, v1 + v2)
    _write(lib, "Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды 1.fb2", v1)
    _write(lib, "Фантастика/Иванов Иван/Иванов Иван - Звезды 2.fb2", v2)
    _write(lib, "Фантастика/Иванов Иван/Иванов Иван - Другое.fb2", _paras("Другое", 600))
    assert _removed(_plan(tmp_path, lib)) == {
        "Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды 1.fb2": ("inside", comp),
        "Фантастика/Иванов Иван/Иванов Иван - Звезды 2.fb2": ("inside", comp),
    }


def test_copies_of_a_volume_inside_a_compilation_point_to_the_compilation(tmp_path):
    lib = tmp_path / "lib"
    v1, v2 = _paras("Звезды 1", 600), _paras("Звезды 2", 600)
    comp = "Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды (Дилогия).fb2"
    _write(lib, comp, v1 + v2)
    _write(lib, "Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды 1.fb2", v1)
    _write(lib, "Фантастика/Иванов Иван/Иванов Иван - Звезды 1 [litres].fb2", v1)
    removed = _removed(_plan(tmp_path, lib))
    assert set(removed) == {"Фантастика/Иванов Иван/Звезды/Иванов Иван - Звезды 1.fb2",
                            "Фантастика/Иванов Иван/Иванов Иван - Звезды 1 [litres].fb2"}
    assert {keep for _kind, keep in removed.values()} == {comp}


def test_apply_deletes_files_moves_owners_and_removes_empty_folders(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    keep = _write(lib, "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Три товарища.fb2", NOVEL)
    _write(lib, "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Триумфальная арка.fb2", _paras("Арка", 800))
    gone = _write(lib, "Фантастика/Мария Ремарк/Мария Ремарк - Три товарища.fb2", NOVEL)
    merged, dropped = [], []
    monkeypatch.setattr(ownership_hooks, "merge", lambda src, dst, keep_sources=False: merged.append((src, dst)))
    stats = apply_plan(lib, _plan(tmp_path, lib), db_delete=dropped.append, log=lambda m: None)
    assert stats["removed"] == 1 and stats["bytes"] > 0 and not gone.exists() and keep.exists()
    assert merged == [([gone], keep)] and dropped == [gone]
    assert not (lib / "Фантастика" / "Мария Ремарк").exists() and (lib / "Фантастика").is_dir()


def test_apply_does_nothing_without_write_access(tmp_path, monkeypatch):
    from fb2parser_core import text_duplicates_cleanup as tdc

    lib = tmp_path / "lib"
    _write(lib, "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Три товарища.fb2", NOVEL)
    _write(lib, "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Триумфальная арка.fb2", _paras("Арка", 800))
    gone = _write(lib, "Фантастика/Мария Ремарк/Мария Ремарк - Три товарища.fb2", NOVEL)
    plan = _plan(tmp_path, lib)
    monkeypatch.setattr(tdc.os, "access", lambda path, mode: "Мария Ремарк" not in str(path))
    stats = apply_plan(lib, plan, log=lambda m: None)
    assert stats["no_access"] == 1 and stats["removed"] == 0 and gone.exists()


@pytest.mark.django_db
def test_command_reports_then_applies(tmp_path, monkeypatch):
    from fb2parser_core.synchronization import SynchronizationService
    from fb2parser_web import fb2parser_bridge as bridge
    from sopds_web_backend.models import ActivityEvent

    lib = tmp_path / "lib"
    _write(lib, "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Три товарища.fb2", NOVEL)
    _write(lib, "Классическая проза/Ремарк Эрих Мария/Ремарк Эрих Мария - Триумфальная арка.fb2", _paras("Арка", 800))
    gone = _write(lib, "Фантастика/Мария Ремарк/Мария Ремарк - Три товарища.fb2", NOVEL)
    monkeypatch.setattr(bridge, "_memory_path", lambda: str(tmp_path / "memory.db"))
    monkeypatch.setattr(bridge, "_sync_lock_path", lambda: str(tmp_path / "sync.lock"))
    monkeypatch.setattr(SynchronizationService, "__init__", _fake_init(lib, tmp_path))

    report = tmp_path / "report.txt"
    call_command("library_text_duplicates", out=str(report))
    text = report.read_text(encoding="utf-8")
    assert "=== тот же текст: удалить 1 файлов" in text and "− Фантастика/Мария Ремарк/" in text
    assert gone.exists() and not ActivityEvent.objects.exists()

    call_command("library_text_duplicates", apply=True, out=str(report))
    assert not gone.exists()
    event = ActivityEvent.objects.get()
    assert event.action == "library_cleanup" and "text_duplicates" in str(event.details)


def _fake_init(lib, tmp_path):
    def init(self, config_path="config.json"):
        self.library_path = lib
        self.db_path = tmp_path / "sync.db"
    return init
