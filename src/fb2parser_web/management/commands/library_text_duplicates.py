"""Чистка уже лежащих в библиотеке дублей по тексту
(docs/text-duplicates-design.md, «Чистка»). Только на сервере-сборщике.

    python manage.py library_text_duplicates --out dups.txt
    python manage.py library_text_duplicates --keep keep.txt --out dups.txt
    python manage.py library_text_duplicates --keep keep.txt --apply

Без --apply — только отчёт. Удаляются: книга, текст которой почти целиком
внутри другой книги библиотеки («входит в»), и лишние копии одной книги
(«тот же текст», какая остаётся — по правилам). Спорные группы (ничья по
правилам) не трогаются, пока в файле --keep (путь на строку) не названа
копия, которую оставить. Перед работой обновляется индекс библиотеки
(первый раз — вся библиотека, часы); пока он строится в фоне
(library_text_index), команда не запускается.
"""
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

KIND_TEXT = {"same": "тот же текст", "inside": "входит в"}


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


class Command(BaseCommand):
    help = "Чистка дублей по тексту в библиотеке (без --apply — отчёт)."

    def add_arguments(self, parser):
        parser.add_argument("--keep", help="спорные группы: какую копию оставить (путь на строку)")
        parser.add_argument("--out", help="записать отчёт в файл (иначе — на экран)")
        parser.add_argument("--apply", action="store_true", help="удалить (без него — только отчёт)")

    def handle(self, *args, **options):
        from fb2parser_core.library_cleanup import _db_delete
        from fb2parser_core.sync_lock import SyncBusy, sync_lock
        from fb2parser_core.synchronization import SynchronizationService
        from fb2parser_core.text_duplicates_cleanup import (
            apply_plan,
            plan_cleanup,
            read_keep_list,
        )
        from fb2parser_web.fb2parser_bridge import (
            _config_path,
            _sync_lock_path,
            get_library_memory,
        )

        service = SynchronizationService(_config_path())
        library = Path(service.library_path)
        if not library.is_dir():
            raise CommandError(f"Нет папки библиотеки: {library}")
        keep = read_keep_list(Path(options["keep"])) if options["keep"] else set()
        apply = options["apply"]
        out = open(options["out"], "w", encoding="utf-8") if options["out"] else None

        def log(line=""):
            (out.write(line + "\n") if out else self.stdout.write(line))

        try:
            with sync_lock(_sync_lock_path(), "library_text_duplicates", library=library):
                memory = get_library_memory()
                building = memory.build_state()
                if building:
                    raise CommandError(f"Индекс библиотеки строится в фоне ({building['done']}/{building['total']}) "
                                       f"— дождитесь конца (страница «Входящие»)")
                idx = memory.refresh(library, progress=lambda done, total: done % 2000 == 0 and self.stdout.write(
                    f"  индекс: {done}/{total}"))
                plan = plan_cleanup(memory, keep)
                summary = self._report(library, plan, idx, apply, log)
                if apply and plan.removals:
                    db = service.db_path
                    conn = None
                    if db.exists():
                        import sqlite3
                        conn = sqlite3.connect(str(db))
                    try:
                        stats = apply_plan(library, plan,
                                           db_delete=(lambda p: _db_delete(conn, library, p)) if conn else None,
                                           log=log)
                        if conn is not None:
                            conn.commit()
                    finally:
                        if conn is not None:
                            conn.close()
                    memory.refresh(library)
                    if stats["no_access"]:
                        raise CommandError(f"Нет прав на запись у {stats['no_access']} файлов — ничего не удалено")
                    summary = (f"Удалено: {stats['removed']} ({stats['bytes'] / 2**20:.0f} МБ), "
                               f"не найдено: {stats['missing']}, ошибок: {stats['errors']}; "
                               f"спорных групп: {len(plan.disputed)}")
        except SyncBusy as exc:
            raise CommandError(f"Идёт синхронизация ({exc.owner}) — повторите позже") from None
        finally:
            if out:
                out.close()
        if apply:
            from sopds_web_backend import activity
            activity.record_operation("library_cleanup", channel="cli", operation="text_duplicates",
                                      change=summary)
        self.stdout.write(self.style.SUCCESS(summary))

    @staticmethod
    def _report(library, plan, idx, apply, log):
        log(f"Библиотека: {library}  ({'ВЫПОЛНЕНИЕ' if apply else 'только отчёт'}); "
            f"в индексе {idx['total']} книг")
        by_kind = {"same": [], "inside": []}
        for r in plan.removals:
            by_kind[r.kind].append(r)
        for kind, rows in by_kind.items():
            size = sum(_size(library / r.path) for r in rows)
            log(f"\n=== {KIND_TEXT[kind]}: удалить {len(rows)} файлов, {size / 2**20:.0f} МБ")
            for r in rows:
                log(f"− {r.path}\n      остаётся: {r.keep}  ({r.share:.0%} текста)")
        log(f"\n=== спорные (ничья по правилам — назовите в --keep, какую оставить): {len(plan.disputed)}")
        for group in plan.disputed:
            log("?")
            for p in group:
                log(f"      {_size(library / p) // 1024:7} КБ  {p}")
        total = sum(_size(library / r.path) for r in plan.removals)
        verb = "удаляется" if apply else "удалилось бы"
        return (f"Дублей по тексту {verb}: {len(plan.removals)} ({total / 2**20:.0f} МБ) — тот же текст: "
                f"{len(by_kind['same'])}, входит в: {len(by_kind['inside'])}; спорных групп: {len(plan.disputed)}")
