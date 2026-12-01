"""Регрессионные тесты для консенсус-логики автора/серии
(`series_processor.SeriesProcessor`, `regen_csv.RegenCSVService`
пост-чеки, `passes.pass4_consensus.Pass4Consensus`) — обнаружены на
реальной библиотеке пользователя (см. docs/quality-roadmap.md, пункт 5),
fb2-файлы недоступны локально, поэтому проверяется на синтетических
BookRecord вместо tests/data/regen_library.
"""
from fb2parser_core.logger import Logger
from fb2parser_core.passes.pass1_read_files import BookRecord
from fb2parser_core.passes.pass4_consensus import Pass4Consensus
from fb2parser_core.regen_csv import RegenCSVService
from fb2parser_core.series_processor import SeriesProcessor
from fb2parser_core.settings_manager import SettingsManager
from fb2parser_web.fb2parser_bridge import _config_path


def _rec(path, meta_author, proposed_author, author_source, **kw):
    kw.setdefault("metadata_series", "")
    kw.setdefault("proposed_series", "")
    kw.setdefault("series_source", "")
    return BookRecord(
        file_path=path, file_title="T", metadata_authors=meta_author,
        proposed_author=proposed_author, author_source=author_source, **kw,
    )


class TestAuthorConsensusAnthologyGuard:
    """«Скандинавская линия «НордБук»» — 45-файловая антология с 33
    разными настоящими авторами. Единственный файл с filename-уровня
    сигналом ("Сьон - Скугга-Бальдур.fb2") тривиально проходил проверку
    "консенсус-автор ≥50% high-priority записей" (100% от ОДНОГО голоса)
    и навязывался всем остальным файлам с другими реальными авторами.
    """

    FOLDER = "Серия - «Скандинавская линия»\\Скандинавская линия «НордБук»"

    def _anthology_records(self):
        return [
            _rec(f"{self.FOLDER}\\Сьон - Скугга-Бальдур.fb2",
                 "Сьон Сигурдссон", "Сигурдссон Сьон", "filename+meta_expanded"),
            _rec(f"{self.FOLDER}\\Альвтеген - Ключ.fb2",
                 "Альбин Альвтеген; Карин Альвтеген", "Альбин Альвтеген", "metadata"),
            _rec(f"{self.FOLDER}\\Биргиссон - Х.fb2",
                 "Бергсвейн Биргиссон", "Бергсвейн Биргиссон", "metadata"),
            _rec(f"{self.FOLDER}\\Буман - Y.fb2",
                 "Терез Буман", "Терез Буман", "metadata"),
            _rec(f"{self.FOLDER}\\Гардель - Z.fb2",
                 "Юнас Гардель", "Юнас Гардель", ""),
        ]

    def test_single_high_priority_vote_does_not_override_anthology(self):
        sp = SeriesProcessor(_config_path())
        records = self._anthology_records()
        sp.apply_author_consensus(records)
        for r in records[1:]:
            assert r.proposed_author != "Сигурдссон Сьон", (
                f"{r.file_path} was wrongly overridden by a single-vote consensus"
            )


class TestAuthorConsensusLegitimateCase:
    """Консенсус должен по-прежнему подтверждать автора, когда в папке
    есть ≥2 файлов с надёжным (folder_dataset/filename) источником —
    минимум-2-голоса не должен ломать нормальный случай.
    """

    def test_two_high_priority_votes_still_apply_consensus(self):
        sp = SeriesProcessor(_config_path())
        folder = "Иванов Петр\\Серия Х"
        records = [
            _rec(f"{folder}\\1. Книга.fb2", "Петр Иванов", "Иванов Петр", "folder_dataset"),
            _rec(f"{folder}\\2. Книга.fb2", "Петр Иванов", "Иванов Петр", "folder_dataset"),
            _rec(f"{folder}\\3. Книга.fb2", "Иванов", "Иванов", "metadata"),
        ]
        sp.apply_author_consensus(records)
        assert records[2].proposed_author == "Иванов Петр"
        assert records[2].author_source == "consensus"


class TestSeriesConsensusFolderPathLeak:
    """extracted_series_candidate по докстрингу в pass1_read_files.py —
    "серия из имени файла", путей папок в ней быть не должно. Но найдена
    реальная запись, где туда попал путь с именем автора-папки
    ("Данильченко-Олег\\Имперский вояж" вместо чистого "Имперский
    вояж") — из-за чего этот "грязный" текст мог навязываться другим
    файлам той же серии через apply_series_consensus(), физически
    разрывая одну серию на несколько при компиляции (тот же класс
    бага, что чинили для Эльтеррус/"Отзвуки серебряного ветра").

    NB: этот тест подтверждает, что при описанном входе результат
    консенсуса чист ("Имперский вояж"), но НЕ воспроизводит byte-в-byte
    исходный триггер бага на реальных файлах — см. docs/quality-roadmap.md,
    пункт 5, баг №3, для деталей и незавершённой части разбора.
    """

    def test_folder_path_stripped_before_consensus_propagation(self):
        sp = SeriesProcessor(_config_path())
        records = [
            _rec("СЕРИЯ.LitRPG\\...\\Данильченко-Олег\\Имперский вояж\\1. Из варяг в небо.fb2",
                 "Данильченко Олег", "Данильченко Олег", "folder_dataset",
                 proposed_series="Имперский вояж", series_source="folder_dataset",
                 extracted_series_candidate="Данильченко-Олег\\Имперский вояж"),
            _rec("Боевая фантастика. Коллекция\\Данильченко. Цикл «Имперский вояж».fb2",
                 "Данильченко Олег", "Данильченко Олег", "metadata"),
        ]
        sp.apply_series_consensus(records)
        assert records[1].proposed_series == "Имперский вояж"
        assert "\\" not in records[1].proposed_series


class TestSubfolderHierarchyAuthorFolderWithMidwordParens:
    """`_postcheck_build_subfolder_hierarchy()` (regen_csv.py) ошибочно
    принимал саму папку автора за "серию верхнего уровня", когда в её
    имени скобки стоят НЕ в конце ("Горъ (Гозалишвили) Василий" — реальная
    фамилия автора вставлена между псевдонимом и именем), а не как целиком
    завершающий суффикс "Псевдоним (Реал)". Guard "дедушка совпадает с
    proposed_author" сравнивал имя папки только после обрезки СКОБОК С
    КОНЦА строки — для середины строки скобки не обрезались, из-за чего
    сравнение не совпадало, guard не срабатывал, и в proposed_series
    протекал весь путь "Автор\\Серия" целиком вместо чистого имени серии.

    Реальный случай: "Русский фантастический боевик\\Горъ (Гозалишвили)
    Василий\\Демон\\1. Демон.fb2" — 5 файлов серии "Демон" получали
    proposed_series="Горъ (Гозалишвили) Василий\\Демон" вместо "Демон".
    """

    def _service(self, records):
        from pathlib import Path
        service = RegenCSVService(_config_path())
        service.work_dir = Path(r"C:\Library")
        service.author_folder_cache = {}  # намеренно пусто — как в реальном случае
        service.records = records
        return service

    def test_author_folder_with_midword_parens_not_treated_as_series(self):
        records = [
            _rec(f"Горъ (Гозалишвили) Василий\\Демон\\{n}. Т{n}.fb2",
                 "Василий Горъ", "Горъ Василий", "folder_dataset",
                 proposed_series="Демон", series_source="folder_dataset")
            for n in range(1, 6)
        ]
        service = self._service(records)
        service._postcheck_build_subfolder_hierarchy()
        for r in records:
            assert r.proposed_series == "Демон", (
                f"'{r.file_path}': proposed_series стало {r.proposed_series!r} — "
                "имя папки автора протекло в серию"
            )
            assert "\\" not in r.proposed_series


class TestSubfolderHierarchySkipsDecorativeContainerFolder:
    """`_postcheck_build_subfolder_hierarchy()` (regen_csv.py) подмешивало
    ДЕДУШКИНУ папку-контейнер вида "Серия - «Название»" (см.
    `series_folder_prefixes_to_strip` в app_settings.json) в proposed_series,
    хотя такая папка — чисто декоративная организационная обёртка, а не
    настоящая "серия верхнего уровня".

    Реальный случай (замечен пользователем в CSV): контейнер "Серия -
    «Вселенная S-T-I-K-S»" содержит несколько ПЛОСКИХ подсерий-папок —
    "1. Похождения Карата", "2. Приключения Элли", "3. Наемник Айвэн" и
    т.д., а также "Дополнения" (без номера). Для пронумерованных подсерий
    guard (parent_name_norm == ps_norm) никогда не совпадает — их имя папки
    содержит номер ("1. Похождения Карата"), а proposed_series уже
    очищено от номера ("Похождения Карата") — поэтому дедушка для них НЕ
    подмешивается, и результат корректный: чистое "Похождения Карата".
    "Дополнения" совпадает буква-в-букву (номера нет), guard срабатывает,
    и дедушка ("Серия - «Вселенная S-T-I-K-S»") протекает в
    proposed_series — единственно из-за случайного совпадения по
    отсутствию номера, а не из-за реальной иерархии серий.

    Фикс: дедушкина папка, чьё имя начинается с одного из
    `series_folder_prefixes_to_strip`, — заведомо декоративный контейнер,
    а не годная "серия верхнего уровня"; такой дедушка пропускается
    целиком (постчек не срабатывает вообще), а не только чистится текст
    префикса постфактум.
    """

    def _service(self, records):
        from pathlib import Path
        service = RegenCSVService(_config_path())
        service.work_dir = Path(r"C:\Library")
        service.author_folder_cache = {}
        service.records = records
        return service

    def test_decorative_container_grandparent_not_mixed_into_series(self):
        records = [
            _rec(
                f"Серия - «Вселенная S-T-I-K-S»\\Дополнения\\{n}. Файл.fb2",
                "Автор Тест", "Автор Тест", "folder_dataset",
                proposed_series="Дополнения", series_source="folder_dataset",
            )
            for n in range(1, 3)
        ]
        service = self._service(records)
        service._postcheck_build_subfolder_hierarchy()
        for r in records:
            assert r.proposed_series == "Дополнения", (
                f"'{r.file_path}': proposed_series стало {r.proposed_series!r} — "
                "декоративный контейнер-обёртка протёк в серию"
            )
            assert "\\" not in r.proposed_series


class TestSubfolderHierarchySkipsBlacklistedGrandparentFolder:
    """`_postcheck_build_subfolder_hierarchy()` (regen_csv.py) подмешивало
    дедушкину папку в proposed_series, даже если она указана в
    `series_folder_blacklist` — организационный ярлык вроде "Законченные
    циклы"/"Незаконченные циклы", а не настоящий уровень иерархии серии.

    Реальный случай (замечен пользователем в CSV): "Евгений Щепетнов\\
    Компиляции циклов\\Законченные циклы\\Цикл «Слава». Книги 1-5\\файл.fb2"
    — пользователь добавил "Законченные циклы"/"Незаконченные циклы" в
    series_folder_blacklist, ожидая что эти папки будут исключены из серии
    целиком. `_compute_folder_series()` в generate_csv() действительно не
    берёт их при построении иерархии (см. `_drop_blacklisted` там), давая
    чистое proposed_series="Цикл «Слава». Книги 1-5". Но этот ОТДЕЛЬНЫЙ
    постчек не знал о blacklist вовсе: видел, что прямая родительская папка
    файла ("Цикл «Слава». Книги 1-5") совпадает с текущей серией, и
    добавлял дедушку ("Законченные циклы") обратно как префикс иерархии.
    """

    def _service(self, records, blacklist):
        from pathlib import Path
        service = RegenCSVService(_config_path())
        service.work_dir = Path(r"C:\Library")
        service.author_folder_cache = {}
        service.settings.get_series_folder_blacklist = lambda: blacklist
        service.records = records
        return service

    def test_blacklisted_grandparent_not_mixed_into_series(self):
        records = [
            _rec(
                "Законченные циклы\\Цикл «Слава». Книги 1-5\\Цикл «Слава». Книги 1-5.fb2",
                "Евгений Владимирович Щепетнов", "Щепетнов Евгений", "folder_dataset",
                proposed_series="Цикл «Слава». Книги 1-5", series_source="folder_dataset",
            ),
            _rec(
                "Незаконченные циклы\\Цикл «Грифон». Книги 1-2\\Цикл «Грифон». Книги 1-2.fb2",
                "Евгений Владимирович Щепетнов", "Щепетнов Евгений", "folder_dataset",
                proposed_series="Цикл «Грифон». Книги 1-2", series_source="folder_dataset",
            ),
        ]
        service = self._service(records, ["Законченные циклы", "Незаконченные циклы"])
        service._postcheck_build_subfolder_hierarchy()
        assert records[0].proposed_series == "Цикл «Слава». Книги 1-5"
        assert records[1].proposed_series == "Цикл «Грифон». Книги 1-2"
        for r in records:
            assert "\\" not in r.proposed_series
            assert r.series_source == "folder_dataset"

    def test_non_blacklisted_grandparent_still_builds_hierarchy(self):
        # Sanity: без записи в blacklist поведение не сломано целиком —
        # настоящая серия верхнего уровня по-прежнему подхватывается.
        records = [
            _rec(
                "Девятимечье\\Е. Фиолетовый Мир\\1.fb2",
                "Автор Тест", "Автор Тест", "folder_dataset",
                proposed_series="Е. Фиолетовый Мир", series_source="folder_dataset",
            ),
        ]
        service = self._service(records, ["Законченные циклы"])
        service._postcheck_build_subfolder_hierarchy()
        assert records[0].proposed_series == "Девятимечье\\Е. Фиолетовый Мир"


class TestLinkBaseArcBookIntoNamedSeries:
    """`_postcheck_link_base_arc_book_into_named_series()` (regen_csv.py) —
    реальный случай (замечен пользователем в CSV): "hawk1. Фарт.fb2" (arc 1,
    БЕЗ номера в имени файла) оставался вообще без серии, хотя "hawk1.
    Фарт 2. По следам друзей..." (arc 2, тот же автор и папка) уже
    подтверждён как часть серии "Фарт" через `filename_named_arc`. Файлы
    без номера в имени не совпадают ни с одним паттерном извлечения
    arc-номера — серия оставалась пустой, разрывая связь между книгами
    одного цикла.
    """

    @staticmethod
    def _rec2(path, meta_author, proposed_author, author_source, file_title, **kw):
        kw.setdefault("metadata_series", "")
        kw.setdefault("proposed_series", "")
        kw.setdefault("series_source", "")
        return BookRecord(
            file_path=path, file_title=file_title, metadata_authors=meta_author,
            proposed_author=proposed_author, author_source=author_source, **kw,
        )

    def _service(self, records):
        service = RegenCSVService(_config_path())
        service.records = records
        return service

    def _arc2_records(self):
        return [
            self._rec2(
                "Фанфики\\hawk1. Фарт 2. По следам друзей. Часть 1.fb2",
                "[unknown]", "Hawk1", "filename",
                "Фарт. По следам друзей. Часть I.",
                proposed_series="Фарт 2\\По следам друзей",
                series_source="filename_named_arc", series_number="2.1",
            ),
            self._rec2(
                "Фанфики\\hawk1. Фарт 2. По следам друзей. Часть 2.fb2",
                "[unknown]", "Hawk1", "filename",
                "По следам друзей. Часть II (СИ)",
                proposed_series="Фарт 2\\По следам друзей",
                series_source="filename_named_arc", series_number="2.2",
            ),
        ]

    def test_unnumbered_base_book_linked_as_arc_one(self):
        base = self._rec2(
            "Фанфики\\hawk1. Фарт.fb2", "hawk1", "Hawk1", "metadata", "Фарт",
        )
        records = self._arc2_records() + [base]
        self._service(records)._postcheck_link_base_arc_book_into_named_series()

        assert base.proposed_series == "Фарт"
        assert base.series_number == "1"
        assert base.series_source == "filename_base_arc_consensus"

    def test_conflicting_number_one_not_overwritten(self):
        # Номер "1" в серии "Фарт" уже кем-то занят — не трогаем безномерную книгу,
        # чтобы не создать дублирующую нумерацию.
        base = self._rec2(
            "Фанфики\\hawk1. Фарт.fb2", "hawk1", "Hawk1", "metadata", "Фарт",
        )
        already_numbered = self._rec2(
            "Фанфики\\hawk1. Фарт 1. Другое.fb2", "[unknown]", "Hawk1", "filename",
            "Другое",
            proposed_series="Фарт 1\\Другое", series_source="filename_named_arc",
            series_number="1",
        )
        records = self._arc2_records() + [base, already_numbered]
        self._service(records)._postcheck_link_base_arc_book_into_named_series()

        assert base.proposed_series == ""

    def test_different_author_or_folder_not_linked(self):
        # Тот же file_title "Фарт", но другой автор — не должно совпасть.
        other_author_base = self._rec2(
            "Фанфики\\other. Фарт.fb2", "other", "Other Author", "metadata", "Фарт",
        )
        records = self._arc2_records() + [other_author_base]
        self._service(records)._postcheck_link_base_arc_book_into_named_series()

        assert other_author_base.proposed_series == ""


class TestSeriesSuffixCorrectionFolderPathLeak:
    """Подтверждено на реальных файлах ("Поселягин Владимир\\Криминал",
    live-проверка на машине с доступом к сетевой папке с библиотекой;
    см. docs/quality-roadmap.md, пункт 5, баг №3): изначальный фикс
    apply_series_consensus() (TestSeriesConsensusFolderPathLeak выше) не
    останавливал утечку — на реальной библиотеке она шла через ДРУГОЙ,
    независимый механизм: "SERIES SUFFIX CORRECTION" в
    Pass4Consensus.execute() (pass4_consensus.py).

    На момент, когда этот блок выполняется, proposed_series
    folder_dataset-записи из вложенной "Автор\\Серия" структуры
    ("...\\Поселягин-Владимир\\Криминал\\1. Дон.fb2") ещё содержит сырой
    "Поселягин-Владимир\\Криминал" — POST-CHECK в regen_csv.py, который
    его отрезает, выполняется ПОЗЖЕ, после Pass 4. SUFFIX CORRECTION
    считает этот сырой длинный вариант "полной" версией серии автора и
    "исправляет" соседний чистый filename-файл ("Поселягин Владимир -
    Криминал 1. Дон.fb2", proposed_series="Криминал") до грязного
    "Поселягин-Владимир\\Криминал", т.к. короткое "криминал" оказывается
    суффиксом длинного (endswith-проверка).

    Live-подтверждение (293 реальных файла автора + вся папка
    "Серия - «Боевая фантастика»(ЛенИздат)" as-is, 727 файлов/232
    автора — без фильтрации по автору, иначе multi-author guard в
    pass2_series_filename.py не даёт репрезентативной картины): без
    фикса — 11 протёкших записей (Криминал, Гаврош, Зург, Освобожденный,
    Ремонтник, Собиратель, Сопротивленец), с фиксом — 0.
    """

    def test_raw_folder_dataset_series_not_used_as_suffix_correction_source(self):
        folder_dataset_path = (
            "СЕРИЯ.LitRPG\\Hеофициальная серия книг (разные издательства)"
            "\\Поселягин-Владимир\\Криминал\\1. Дон.fb2"
        )
        clean_filename_path = (
            "Серия - «Боевая фантастика»(ЛенИздат)"
            "\\Поселягин Владимир - Криминал 1. Дон.fb2"
        )
        records = [
            # Сырое, ещё не вычищенное POST-CHECK'ом состояние folder_dataset-записи.
            _rec(folder_dataset_path, "Владимир Геннадьевич Поселягин", "Поселягин Владимир",
                 "folder_dataset", proposed_series="Поселягин-Владимир\\Криминал",
                 series_source="folder_dataset"),
            # Чистая filename-запись той же серии в другой папке.
            _rec(clean_filename_path, "Владимир Геннадьевич Поселягин", "Поселягин Владимир",
                 "filename", proposed_series="Криминал", series_source="filename"),
        ]
        Pass4Consensus(Logger(), settings=SettingsManager(_config_path())).execute(records)
        clean_rec = next(r for r in records if r.file_path == clean_filename_path)
        assert clean_rec.proposed_series == "Криминал"
        assert "\\" not in clean_rec.proposed_series


class TestSeriesFolderPrefixTrailingQuote:
    """«Серия - «Колычев. Лучшая криминальная драма»» — обрезка префикса
    "Серия - «" оставляла висячую закрывающую » в конце названия серии
    (единственный такой случай во всей 49519-файловой библиотеке —
    подтверждено конкретным grep перед фиксом).
    """

    def test_trailing_closing_quote_stripped(self):
        service = RegenCSVService(_config_path())
        service.records = [
            _rec("Серия - «Колычев. Лучшая криминальная драма»\\Колычев - А ты бы ей отказал.fb2",
                 "Владимир Колычев", "Колычев Владимир", "filename+meta_expanded",
                 proposed_series="Серия - «Колычев. Лучшая криминальная драма»",
                 series_source="folder_hierarchy"),
        ]
        service._postcheck_series_folder_blacklist()
        assert service.records[0].proposed_series == "Колычев. Лучшая криминальная драма"

    def test_nested_quote_pair_keeps_inner_pair_intact(self):
        """"Серия - «Приключения «Икс»»" — обрезаем только внешнюю
        (от префикса) закрывающую кавычку, внутренняя самостоятельная
        пара «Икс» остаётся нетронутой.
        """
        service = RegenCSVService(_config_path())
        service.records = [
            _rec("Серия - «Приключения «Икс»»\\Файл.fb2",
                 "Автор Тест", "Автор Тест", "filename+meta_expanded",
                 proposed_series="Серия - «Приключения «Икс»»",
                 series_source="folder_hierarchy"),
        ]
        service._postcheck_series_folder_blacklist()
        assert service.records[0].proposed_series == "Приключения «Икс»"


class TestAuthorSurnamePrefixStrippedFromSeries:
    """Баг №119: «Серия - «Колычев. Лучшая криминальная драма»» — после
    снятия кавычек/префикса папки (_postcheck_series_folder_blacklist)
    остаётся "Колычев. Лучшая криминальная драма" — фамилия автора всё
    ещё приклеена спереди. _postcheck_strip_author_prefix_from_series()
    уже умел резать префикс вида "И. Фамилия " (инициал+фамилия), но не
    голую "Фамилия." без инициала — этот, второй, формат добавлен фиксом.
    """

    # Название серии в этих тестах намеренно НЕ "Лучшая криминальная
    # драма" (реальное имя серии из бага №119/№120) — оно теперь в
    # реальном series_folder_blacklist (баг №120: пользователь добавил
    # его туда сам), и тест не должен зависеть от содержимого реального
    # app_settings.json за пределами того, что он явно проверяет.

    def test_bare_surname_dot_prefix_stripped(self):
        service = RegenCSVService(_config_path())
        service.records = [
            _rec("Серия - «Колычев. Хроники северного края»\\Колычев - А ты бы ей отказал.fb2",
                 "Владимир Колычев", "Колычев Владимир", "filename+meta_expanded",
                 proposed_series="Колычев. Хроники северного края",
                 series_source="folder_hierarchy"),
        ]
        service._postcheck_strip_author_prefix_from_series()
        assert service.records[0].proposed_series == "Хроники северного края"

    def test_full_pipeline_from_raw_folder_name(self):
        """Обе post-check функции подряд, как в реальном конвейере
        (execute()) — от сырого "Серия - «Колычев. ...»" до чистого
        названия серии без фамилии автора."""
        service = RegenCSVService(_config_path())
        service.records = [
            _rec("Серия - «Колычев. Хроники северного края»\\Колычев - А ты бы ей отказал.fb2",
                 "Владимир Колычев", "Колычев Владимир", "filename+meta_expanded",
                 proposed_series="Серия - «Колычев. Хроники северного края»",
                 series_source="folder_hierarchy"),
        ]
        service._postcheck_series_folder_blacklist()
        service._postcheck_strip_author_prefix_from_series()
        assert service.records[0].proposed_series == "Хроники северного края"

    def test_unrelated_leading_word_with_dot_not_stripped(self):
        """Слово с точкой в начале серии, НЕ совпадающее с автором записи
        — не режем (та же защита, что и у существующего "И. Фамилия"
        паттерна: сравниваем с proposed_author, а не режем вслепую)."""
        service = RegenCSVService(_config_path())
        service.records = [
            _rec("Файл.fb2", "Иван Петров", "Петров Иван", "filename",
                 proposed_series="Спец. операция",
                 series_source="folder_hierarchy"),
        ]
        service._postcheck_strip_author_prefix_from_series()
        assert service.records[0].proposed_series == "Спец. операция"


class TestSeriesBlacklistRecheckedAfterAuthorPrefixStrip:
    """Баг №120: series_folder_blacklist проверяется в
    _postcheck_series_folder_blacklist(), который выполняется РАНЬШЕ
    _postcheck_strip_author_prefix_from_series() в конвейере — на
    момент первой проверки серия ещё несёт авторский префикс
    ("Колычев. Лучшая криминальная драма"), поэтому точное совпадение с
    blacklist-значением ("Лучшая криминальная драма") не срабатывает.
    Только после срезки префикса серия принимает ровно blacklist-
    значение — организационный ярлык, который пользователь специально
    занёс в blacklist, просачивался в CSV необрезанным. Настраиваем
    blacklist локально (не полагаемся на реальный app_settings.json),
    чтобы тест был детерминирован независимо от того, что там сейчас.
    """

    def test_value_blacklisted_only_after_stripping_gets_cleared(self):
        service = RegenCSVService(_config_path())
        service.settings.settings['series_folder_blacklist'] = ["Лучшая криминальная драма"]
        service.records = [
            _rec("Серия - «Колычев. Лучшая криминальная драма»\\Колычев - А ты бы ей отказал.fb2",
                 "Владимир Колычев", "Колычев Владимир", "filename+meta_expanded",
                 proposed_series="Серия - «Колычев. Лучшая криминальная драма»",
                 series_source="folder_hierarchy"),
        ]
        service._postcheck_series_folder_blacklist()
        # На этом шаге ещё НЕ очищено — blacklist пока не совпадает буквально.
        assert service.records[0].proposed_series == "Колычев. Лучшая криминальная драма"

        service._postcheck_strip_author_prefix_from_series()
        assert service.records[0].proposed_series == ""
        assert service.records[0].series_source == ""
