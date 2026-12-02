"""Построить или обновить индекс библиотеки (память автосинхронизации и
отпечатки текста для дублей по тексту, docs/text-duplicates-design.md).

    python manage.py library_text_index

Синхронизация и автосинхронизация обновляют индекс сами, читая только
новые и изменившиеся книги. Первый раз (или после смены способа подсчёта
отпечатка) читается вся библиотека — на ~23 тыс. книг это около 40 минут;
команда позволяет сделать это заранее, а не во время синхронизации.
"""
import os
import time

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Построить или обновить индекс библиотеки для проверки дублей по тексту."

    def handle(self, *args, **options):
        from fb2parser_core.settings_manager import SettingsManager
        from fb2parser_web.fb2parser_bridge import _config_path, get_library_memory

        library = SettingsManager(_config_path()).get_library_path()
        if not library or not os.path.isdir(library):
            raise CommandError(f"Библиотека не найдена: {library!r}")
        started = time.time()

        def progress(done, total):
            if done % 1000 == 0 or done == total:
                self.stdout.write(f"  {done}/{total} за {int(time.time() - started)} с")

        stats = get_library_memory().refresh(library, progress=progress)
        self.stdout.write(f"Книг в библиотеке: {stats['total']}, перечитано: {stats['updated']}, "
                          f"убрано из индекса: {stats['removed']} — за {int(time.time() - started)} с")
