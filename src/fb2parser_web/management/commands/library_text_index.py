"""Построить или обновить индекс библиотеки (память автосинхронизации и
отпечатки текста для дублей по тексту, docs/text-duplicates-design.md).

    python manage.py library_text_index

Синхронизация и автосинхронизация обновляют индекс сами, читая только
новые и изменившиеся книги. Первый раз (или после смены способа подсчёта
отпечатка) читается вся библиотека — на основном сервере в один процесс это
было около 6 часов, теперь время делится на число ядер (до 8); команда
позволяет сделать это заранее, а не во время синхронизации. Индекс пишется
порциями: прерванную команду можно запустить снова — она продолжит с того
же места.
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

        said = [0.0]

        def progress(done, total):
            # Не чаще раза в минуту и с flush: под systemd вывод иначе не виден
            # до конца построения (буфер stdout).
            if done == total or time.time() - said[0] >= 60:
                said[0] = time.time()
                self.stdout.write(f"  {done}/{total} за {int(time.time() - started)} с")
                self.stdout.flush()

        stats = get_library_memory().refresh(library, progress=progress)
        self.stdout.write(f"Книг в библиотеке: {stats['total']}, перечитано: {stats['updated']}, "
                          f"убрано из индекса: {stats['removed']} — за {int(time.time() - started)} с")
        self.stdout.flush()
