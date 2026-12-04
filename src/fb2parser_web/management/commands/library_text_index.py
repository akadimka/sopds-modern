"""Построить или обновить индекс библиотеки (память автосинхронизации и
отпечатки текста для дублей по тексту, docs/text-duplicates-design.md).

    python manage.py library_text_index

Обычно запускать вручную не нужно: если индекс неполон, его в фоне строит
этот же процесс, запущенный службой при старте (на машине с папкой
наблюдения) или синхронизацией (`--background`, fb2parser_bridge.
start_index_build). Первый раз (или после смены способа подсчёта отпечатка)
читается вся библиотека — на основном сервере в один процесс это было около
6 часов, теперь время делится на число ядер (до 8).

Построитель один (замок): второй запуск сообщает, что индекс уже строится,
и выходит. Индекс пишется порциями: прерванное построение продолжится с того
же места. В конце проверяются книги, перенесённые без проверки по тексту,
пока индекс строился, — найденное показывают «Входящие» (решение — за
человеком, library_text_duplicates).
"""
import os
import time

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Построить или обновить индекс библиотеки для проверки дублей по тексту."

    def add_arguments(self, parser):
        parser.add_argument("--background", action="store_true",
                            help="запущен службой или синхронизацией (в журнале — «система»)")

    def handle(self, *args, **options):
        from fb2parser_core.settings_manager import SettingsManager
        from fb2parser_core.sync_lock import SyncBusy
        from fb2parser_web.fb2parser_bridge import _config_path, get_library_memory
        from sopds_web_backend import activity

        library = SettingsManager(_config_path()).get_library_path()
        if not library or not os.path.isdir(library):
            raise CommandError(f"Библиотека не найдена: {library!r}")
        channel = "system" if options["background"] else "cli"
        started = time.time()
        said = [0.0]

        def say(text):
            self.stdout.write(text)
            self.stdout.flush()            # под systemd и в файле журнала — сразу, не по заполнении буфера

        def progress(done, total):
            if done == total or time.time() - said[0] >= 60:
                said[0] = time.time()
                say(f"  {done}/{total} за {int(time.time() - started)} с")

        try:
            stats = get_library_memory().build_index(library, progress=progress)
        except SyncBusy as busy:
            say(f"Индекс уже строится ({busy.owner}) — второй раз не запускаю.")
            return
        except Exception as exc:
            activity.record_operation("library_index_built", channel=channel, ok=False, error=str(exc))
            raise
        found = stats.pop("found")
        minutes = int((time.time() - started) // 60)
        say(f"Книг в библиотеке: {stats['total']}, перечитано: {stats['updated']}, "
            f"убрано из индекса: {stats['removed']} — за {int(time.time() - started)} с")
        if found:
            say(f"Среди книг, перенесённых без проверки по тексту, — дубли: {len(found)} "
                f"(список — во «Входящих»; разобрать — library_text_duplicates)")
        if stats["updated"] or stats["removed"] or found:
            activity.record_operation(
                "library_index_built", channel=channel, minutes=minutes,
                totals=activity.totals({"books": stats["total"], "read": stats["updated"],
                                        "removed": stats["removed"], "duplicates": len(found)}))
