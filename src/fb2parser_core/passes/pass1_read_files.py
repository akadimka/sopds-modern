"""
PASS 1: Read FB2 files and determine initial authors from folder hierarchy.
"""

import concurrent.futures
import logging
import multiprocessing
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import tqdm

from ..extraction_constants import FILE_EXTENSION_FOLDER_NAMES
from ..fb2_utils import fb2_rglob

_log = logging.getLogger(__name__)


# Общие для всех задач воркера данные пасса — передаются процессу один раз
# (_init_worker), а не с каждым файлом: упаковка карты папок и настроек на
# каждую из десятков тысяч задач занимала главный процесс дольше, чем весь
# разбор файлов воркерами (Test2, 24,5 тыс. файлов: 130 с из 220 у regen).
_WORKER: Dict = {}


def _init_worker(work_dir_str: str, author_folder_cache: Dict, folder_parse_limit: int,
                 settings_dict: Dict, use_cache: bool, use_sax_parser: bool) -> None:
    _WORKER.clear()
    _WORKER.update(args=(work_dir_str, author_folder_cache, folder_parse_limit,
                         settings_dict, use_cache, use_sax_parser), tools={})


def _worker_task(fb2_file_path_strs: List[str]) -> List[Optional[Tuple]]:
    """Порция файлов: задача на каждый файл стоила главному процессу больше,
    чем сама обработка (десятки тысяч задач и ответов)."""
    tools = _WORKER['tools']
    use_cache = _WORKER['args'][4]
    if use_cache and 'cache' not in tools:
        from fb2parser_core.metadata_cache import MetadataCache
        tools['cache'] = MetadataCache()
    cache = tools.get('cache') if use_cache else None
    if cache is None:
        return [process_file_worker(path, *_WORKER['args'], _tools=tools) for path in fb2_file_path_strs]
    with cache.batch():   # записи кэша порции — одной транзакцией
        return [process_file_worker(path, *_WORKER['args'], _tools=tools) for path in fb2_file_path_strs]


# Файлов в задаче воркеру: порции маленькие, чтобы прогресс и «Стоп» шли
# так же часто, как раньше (каждые ~25 файлов).
_TASK_FILES = 16


def process_file_worker(fb2_file_path_str: str, work_dir_str: str,
                       author_folder_cache: Dict, folder_parse_limit: int,
                       settings_dict: Dict, use_cache: bool = True, use_sax_parser: bool = True,
                       _tools: Optional[Dict] = None) -> Optional[Tuple]:
    """
    Module-level worker function for multiprocessing.
    Must be serializable and import all needed dependencies.

    _tools — словарь воркера, где живут экстрактор и кэш метаданных между
    файлами (без него — новые на каждый файл; экстрактор состояния между
    файлами не хранит, кэш при создании проверяет версию парсера).
    """
    try:
        import os as _os

        # Ensure fb2parser_core is importable in subprocess
        import sys as _sys
        from pathlib import Path
        _pkg = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        if _pkg not in _sys.path:
            _sys.path.insert(0, _pkg)
        from fb2parser_core.fb2_author_extractor import FB2AuthorExtractor
        from fb2parser_core.fb2_sax_extractor import FB2SAXExtractor
        from fb2parser_core.metadata_cache import MetadataCache

        fb2_file = Path(fb2_file_path_str)
        work_dir = Path(work_dir_str)

        tools = _tools if _tools is not None else {}
        extractor = tools.get('extractor')
        if extractor is None:
            if use_sax_parser:
                extractor = FB2SAXExtractor()
            else:
                extractor = FB2AuthorExtractor()
            if hasattr(extractor, 'settings') and settings_dict:
                extractor.settings.settings = settings_dict
            tools['extractor'] = extractor

        # Try cache first
        if use_cache and 'cache' not in tools:
            tools['cache'] = MetadataCache()
        cache = tools.get('cache') if use_cache else None
        meta = None
        content_hash = ''
        if cache:
            meta, content_hash = cache.get_cached_metadata(fb2_file)

        if not meta:
            # Parse file
            meta = extractor._extract_all_metadata_at_once(fb2_file)
            # Cache the metadata (returns SHA-256 of first 256KB for dedup)
            if cache:
                content_hash = cache.cache_metadata(fb2_file, meta)

        # .fb2.zip: из архива — только название и жанр (без них книга шла в
        # «Без жанра» с «[no title]» в имени). Автор и серия — по-прежнему по
        # папкам и имени файла: библиотека почти вся в .fb2.zip, и с авторами
        # и сериями из архивов её разбор портился («Урсула Ле Гуин» → «Ле
        # Урсула», издательская «Спецназ ГРУ» у одиночных книг двух авторов —
        # проверка на 915 книгах сервера 2026-11-02, docs/series-duplicates.md).
        if fb2_file.name.lower().endswith('.zip'):
            meta = {**meta, 'authors': '', 'series': '', 'series_number': ''}

        # folder_author_map: {str(parent_folder): (author, source)} — precomputed per unique folder
        folder_key = str(fb2_file.parent)
        if folder_key in author_folder_cache:
            author, author_source = author_folder_cache[folder_key]
        else:
            author, author_source = "", ""

        # Fallback: if folder cache missed, try bottom-up walk matching folder names
        # against this file's metadata_authors (handles hyphen-named folders, reversed
        # word order, folders inside genre-prefix subtrees skipped by Precache).
        meta_series_from_folder = ""
        if not author and meta.get('authors') and meta['authors'] != '[unknown]':
            author_fb, series_fb = _find_author_series_by_metadata(
                fb2_file, work_dir, meta['authors'],
                folder_parse_limit
            )
            if author_fb:
                # Apply author_surname_conversions so folder-name variants like
                # "Стругацкие Аркадий и Борис" map to "Стругацкий Аркадий, Стругацкий Борис"
                _convs = settings_dict.get('author_surname_conversions', {}) if settings_dict else {}
                author_fb = _convs.get(author_fb, author_fb)
                author = author_fb
                author_source = 'folder_dataset'
                meta_series_from_folder = series_fb

        # Create record
        _meta_series_number = meta.get('series_number', '')
        record = BookRecord(
            file_path=str(fb2_file.relative_to(work_dir)),
            file_title=meta['title'] or "[no title]",
            metadata_authors=meta['authors'] or "[unknown]",
            proposed_author=author or "",
            author_source=author_source or "",
            metadata_series=meta['series'] or "",
            series_number=_meta_series_number,
            series_number_source='metadata' if _meta_series_number else "",
            proposed_series=meta_series_from_folder,
            series_source='folder_dataset' if meta_series_from_folder else "",
            metadata_genre=meta['genre'] if meta.get('genre') and meta['genre'] != 'None' else "",
            needs_filename_fallback=(author == ""),
            content_hash=content_hash,
        )

        return record.to_tuple()

    except Exception as e:
        _log.warning(f"[WORKER ERROR] {fb2_file_path_str}: {e}")
        return None


def _split_series_head(folder_name: str) -> str:
    """Формат "Серия. Хвост" (например "За гранью. Мистические триллеры
    Альбины Нури") — хвост после точки часто описание/жанр/имя автора,
    а не часть названия серии. Берём часть до первой ". ", если она
    похожа на название (не голые инициалы, не число).

    Дублирует ту же эвристику, что и RegenCSVService._extract_series_from_folder_name
    в regen_csv.py — этот путь извлечения серии (по метаданным автора,
    Pass 1) не проходит через тот код.
    """
    if '. ' not in folder_name:
        return folder_name
    head, _, tail = folder_name.partition('. ')
    head = head.strip()
    if (head and tail.strip() and not head.isdigit()
            and not re.fullmatch(r'[А-ЯA-ZЁ]\.?\s*[А-ЯA-ZЁ]?\.?', head)):
        return head
    return folder_name


def _real_parent(fb2_file: Path) -> Path:
    """Папка файла без служебных папок форматов («FB2», «fb2.zip»…)."""
    parent = fb2_file.parent
    while parent.name.lower() in FILE_EXTENSION_FOLDER_NAMES and parent.parent != parent:
        parent = parent.parent
    return parent


def _find_author_series_by_metadata(
    fb2_file: Path, work_dir: Path,
    metadata_authors: str, folder_parse_limit: int
) -> Tuple[str, str]:
    """Bottom-up walk: find author folder by matching folder name against metadata_authors.

    Returns (author_name, series_name) where:
      - author_name: normalized author from the matched folder
      - series_name: name of the folder one level closer to the file (= the series)

    Handles hyphen-as-separator (e.g. "Евгеничев-Дмитрий" vs "Дмитрий Евгеничев")
    and reversed word order by comparing sorted word sets.
    """
    if not metadata_authors or metadata_authors == '[unknown]':
        return '', ''

    def _norm_words(s: str):
        return sorted(
            w.strip('.,;').lower().replace('ё', 'е')
            for w in s.replace('-', ' ').split()
            if len(w) > 1
        )

    # Take first author only (before semicolons/commas used for multiple authors)
    first_author = metadata_authors.split(';')[0].split(',')[0].strip()
    if not first_author:
        return '', ''
    meta_words = _norm_words(first_author)
    if not meta_words:
        return '', ''

    current = fb2_file.parent
    child: Optional[Path] = None
    levels = 0

    while current != work_dir and levels < folder_parse_limit:
        if current.name.lower() in FILE_EXTENSION_FOLDER_NAMES:
            child = current
            current = current.parent
            continue
        folder_words = _norm_words(current.name)
        if folder_words == meta_words:
            series_name = ''
            # Баг №157: файл глубже папки серии («Свободные агенты/Версия 2.0/…»)
            # — уровни серии считает _compute_folder_series (regen_csv) со всеми
            # правилами (варианты, подсерии); здесь была бы только верхняя папка.
            if child is not None and _real_parent(fb2_file) == child:
                series_name = _split_series_head(child.name)
                # «Старатели. Новая история» рядом с папкой «Старатели» —
                # отдельная серия-вариант, а не «серия + описание».
                if series_name != child.name and (current / series_name).is_dir():
                    series_name = child.name
            # Normalize folder name: replace hyphen-as-separator so "Фамилия-Имя" → "Фамилия Имя"
            folder_normalized = current.name.replace('-', ' ').strip() if '-' in current.name else current.name
            return folder_normalized, series_name
        child = current
        current = current.parent
        levels += 1

    return '', ''


def _get_author_for_file_worker(fb2_file: Path, work_dir: Path,
                              author_folder_cache: Dict, folder_parse_limit: int) -> Tuple[str, str]:
    """Walk up folder hierarchy to find author from cache.

    Used both for precomputing folder_author_map (one call per unique folder)
    and as fallback if called directly with the serialized cache.
    """
    current_dir = fb2_file.parent
    parse_levels = 0
    last_hit = ""

    while parse_levels < folder_parse_limit:
        if current_dir == work_dir:
            # Also check if work_dir itself is cached as an author folder
            cache_key = str(current_dir)
            if cache_key in author_folder_cache:
                author_name, confidence = author_folder_cache[cache_key]
                last_hit = author_name
            break

        # Skip extension folders
        if current_dir.name.lower() in FILE_EXTENSION_FOLDER_NAMES:
            try:
                parent_dir = current_dir.parent
                if parent_dir == current_dir:
                    break
                current_dir = parent_dir
            except Exception:
                break
            continue

        cache_key = str(current_dir)
        if cache_key in author_folder_cache:
            author_name, confidence = author_folder_cache[cache_key]
            last_hit = author_name

        try:
            parent_dir = current_dir.parent
            if parent_dir == current_dir:
                break
            current_dir = parent_dir
            parse_levels += 1
        except Exception:
            break

    return (last_hit, "folder_dataset") if last_hit else ("", "")


@dataclass
class BookRecord:
    """Book record with progressive filling through PASS stages."""
    file_path: str              # Path to FB2 file (relative to work_dir)
    file_title: str             # Book title from title-info
    metadata_authors: str       # Original authors from FB2 XML (immutable)
    proposed_author: str        # Proposed author (evolves through PASS)
    author_source: str          # Source: "folder_dataset", "filename", "metadata", "consensus", ""
    metadata_series: str        # Original series from FB2 XML (immutable)
    proposed_series: str        # Final series after all PASS
    series_source: str          # Source of series
    metadata_genre: str = ""    # Genres from <genre> tags (comma-separated)
    series_number: str = ""       # Sequence number within series (from <sequence number=.../>)
    series_number_source: str = ""  # Source of series_number: "metadata", "filename_prefix", "consensus_...", etc.
    extracted_series_candidate: str = ""  # Series found in filename (even if blocked by BL)
    needs_filename_fallback: bool = False  # True if folder parse found nothing, need filename PASS 2
    delete_flag: bool = False     # True if this is an older duplicate superseded by a newer variant
    content_hash: str = ""        # SHA-256 первых 256 КБ содержимого (для поиска дубликатов)
    # Баг №109/п.1: организационная папка-обёртка (напр. "Мир Вальдиры"),
    # под которой физически лежит несколько НЕЗАВИСИМЫХ серий автора — не
    # входит в proposed_series (иначе их независимая нумерация ложно
    # сливается в общее пространство позиций компилятора), но сохраняется
    # отдельно для синхронизации в библиотеку (synchronization.py), чтобы
    # файлы не выпадали из привычной папки-группировки на диске.
    series_display_root: str = ""
    # Баг №109 (продолжение): стабильное имя АВТОРСКОЙ папки для всей
    # folder_dataset-группы — не зависит от того, у КАКОГО конкретно
    # файла метаданные подтверждают соавторство. `proposed_author`
    # расширяется до полного списка соавторов ("Иванов, Петров") только
    # для файлов, чьи СОБСТВЕННЫЕ метаданные это подтверждают (см. PASS4
    # "Widened N folder_dataset authors...") — у файлов с неполными
    # метаданными (напр. издатель не указал второго автора) он остаётся
    # узким. Раньше это расхождение внутри ОДНОЙ и той же серии раскидывало
    # её файлы по ДВУМ разным папкам автора в библиотеке. author_folder_root
    # хранит выигравший консенсус для ВСЕХ записей группы одинаково —
    # используется только для физического пути (synchronization.py), не
    # для имени файла/патчинга тегов <author> в самом FB2 (там продолжает
    # использоваться proposed_author, как и раньше).
    author_folder_root: str = ""

    # Размышление о хрупкости эвристического каскада, часть 2 (docs/
    # quality-roadmap.md, баг №109): человекочитаемая трассировка решений
    # rescue/fallback-механизмов — "почему серия НЕ была/была
    # восстановлена из голой metadata_series" — раньше приходилось
    # восстанавливать вручную через git stash + разовые scratch-скрипты
    # (см. историю расследований "Начинается вьюга"/"Демон"/"Хранитель 2
    # (Защитник тьмы)" в quality-roadmap.md). Заполняется через
    # evidence.log_decision(record, ...) — необязательно, не участвует в
    # to_tuple()/CSV (как и series_display_root/author_folder_root выше)
    # и не сравнивается ни в одном тесте на равенство записей.
    decision_log: List[str] = field(default_factory=list)

    def to_tuple(self):
        """Convert record to tuple for GUI table display."""
        return (
            self.file_path,
            self.metadata_authors,
            self.proposed_author,
            self.author_source,
            self.metadata_series,
            self.proposed_series,
            self.series_source,
            self.file_title,
            self.metadata_genre,
            self.series_number,
            self.content_hash,
            self.series_number_source,
        )

    @classmethod
    def from_tuple(cls, data):
        """Reconstruct from tuple for multiprocessing."""
        return cls(
            file_path=data[0],
            file_title=data[7],  # file_title is at index 7
            metadata_authors=data[1],
            proposed_author=data[2],
            author_source=data[3],
            metadata_series=data[4],
            proposed_series=data[5],
            series_source=data[6],
            metadata_genre=data[8],
            series_number=data[9],
            extracted_series_candidate="",  # defaults
            needs_filename_fallback=(data[2] == ""),  # based on proposed_author
            content_hash=data[10] if len(data) > 10 else "",
            series_number_source=data[11] if len(data) > 11 else "",
        )


class Pass1ReadFiles:
    """PASS 1: Read FB2 files and extract initial metadata."""
    
    def __init__(self, work_dir: Path, author_folder_cache: Dict[Path, Tuple[str, str]],
                 extractor, logger, folder_parse_limit: int,
                 filter_paths=None, progress_callback=None):
        """Initialize PASS 1.

        Args:
            work_dir: Working directory with FB2 files
            author_folder_cache: Cached author folders from PRECACHE
            extractor: FB2AuthorExtractor instance
            logger: Logger instance
            folder_parse_limit: Maximum depth for folder parsing
            filter_paths: Optional list/set of absolute Path objects — только файлы
                          внутри этих папок обрабатываются. None = все файлы.
            progress_callback: Опциональный callback(current, total, status) —
                          вызывается периодически во время обработки файлов (не
                          только раз в начале пасса). Это единственный пасс, где
                          нужна такая частая отдача: на полном скане библиотеки
                          (десятки тысяч файлов) именно этот цикл — самый долгий,
                          а вызывающий код (см. fb2parser_web.views._progress)
                          проверяет здесь же запрос на остановку — без частых
                          вызовов Stop не сработал бы до конца пасса.
        """
        self.work_dir = work_dir
        self.author_folder_cache = author_folder_cache
        self.extractor = extractor
        self.logger = logger
        self.folder_parse_limit = folder_parse_limit
        self.filter_paths = {Path(p).resolve() for p in filter_paths} if filter_paths else None
        self.progress_callback = progress_callback
    
    def execute(self) -> List[BookRecord]:
        """Execute PASS 1: Read FB2 files and create BookRecords.

        Reads files in parallel (I/O-bound) using ThreadPoolExecutor.
        Each file is read exactly once via _extract_all_metadata_at_once().

        Returns:
            List of BookRecord objects
        """
        _log.info("[PASS 1] Reading FB2 files...")

        if self.filter_paths:
            # Гоняем rglob() ТОЛЬКО по выбранным папкам, а не по всей work_dir с
            # последующей фильтрацией результата — раньше именно так и было, и
            # на сетевой шаре (SMB) с сотнями папок в work_dir полный обход ради
            # выборки нескольких подпапок оборачивался минутами сетевых round
            # trip'ов на перечисление каталогов, даже когда реально нужных файлов
            # были единицы. Precache уже так делает для своего обхода — здесь то
            # же самое для перечисления файлов.
            seen: set = set()
            fb2_files = []
            for fp in sorted(self.filter_paths):
                for f in fb2_rglob(fp):
                    key = str(f.resolve())
                    if key not in seen:
                        seen.add(key)
                        fb2_files.append(f)
            fb2_files.sort(key=lambda p: str(p).lower())
        else:
            fb2_files = fb2_rglob(self.work_dir)
        total = len(fb2_files)
        if total == 0:
            self.logger.log("[PASS 1] No FB2 files found")
            return []

        _log.info(f"[PASS 1] Found {total} files, processing in parallel...")

        # Serialize cache for hierarchy lookup
        author_folder_cache_serialized = {}
        for path, (author, conf) in self.author_folder_cache.items():
            author_folder_cache_serialized[str(path)] = (author, conf)

        # Precompute author per unique parent folder once — воркеры делают один dict-lookup
        # вместо обхода иерархии для каждого файла.
        unique_folders = {fb2_file.parent for fb2_file in fb2_files}
        folder_author_map: dict = {}  # {str(folder): (author, source)}
        for folder in unique_folders:
            author, source = _get_author_for_file_worker(
                folder / '_dummy',   # файл не используется, нужен только parent
                self.work_dir,
                author_folder_cache_serialized,
                self.folder_parse_limit,
            )
            if author:
                folder_author_map[str(folder)] = (author, source)
        _log.info(f"[PASS 1] Precomputed authors for {len(folder_author_map)} folders "
              f"({len(unique_folders)} unique)")

        settings_dict = getattr(self.extractor.settings, 'settings', {}) if hasattr(self.extractor, 'settings') else {}
        use_cache = settings_dict.get('performance', {}).get('enable_caching', True)
        use_sax_parser = settings_dict.get('performance', {}).get('use_sax_parser', True)

        # Use ProcessPoolExecutor for CPU-bound XML parsing
        max_workers = min(multiprocessing.cpu_count() or 4, max(1, total // 20))
        _log.info(f"[PASS 1] Using {max_workers} processes for CPU-bound XML parsing...")
        if use_cache:
            _log.info("[PASS 1] Metadata caching enabled")
            # Каждый воркер создаёт свой MetadataCache() (по одному на файл —
            # см. process_file_worker), и его __init__ проверяет, не изменились
            # ли исходники парсера (_check_parser_version) — если да, чистит
            # всю таблицу file_metadata. Без прогрева ЭТУ проверку впервые
            # выполняет уже forked-воркер: если несколько воркеров запускаются
            # почти одновременно после правки любого из отслеживаемых файлов
            # (см. metadata_cache._PARSER_SOURCE_FILES — pass1_read_files.py сам
            # в этом списке), они могут наперегонки попытаться выполнить DELETE
            # FROM file_metadata — SQLite WAL допускает только одного писателя
            # одновременно, так что проигравшие ждут снятия блокировки (до
            # timeout=30 в metadata_cache._connect). Прогреваем проверку версии
            # один раз здесь, в главном процессе, ДО форка воркеров — к моменту,
            # когда они полезут в кэш, версия в БД уже актуальна, и гонки не
            # будет. (Не подтверждено как причина конкретного зависшего прогона,
            # который натолкнул на этот код, — там реальной причиной оказалась
            # сторонняя служба twonky.service, забиравшая целое ядро CPU на
            # 2-ядерном сервере; но сама гонка по кэшу — независимая, реальная
            # проблема, которую всё равно стоит убрать.)
            try:
                from ..metadata_cache import MetadataCache
                MetadataCache()
            except Exception:
                pass
        _log.info(f"[PASS 1] Using {'SAX' if use_sax_parser else 'ElementTree'} parser")

        with ProcessPoolExecutor(
            max_workers=max_workers,
            initializer=_init_worker,
            initargs=(str(self.work_dir),
                      folder_author_map,   # плоская карта: str(parent) → (author, source)
                      self.folder_parse_limit, settings_dict, use_cache, use_sax_parser),
        ) as executor:
            # Submit all tasks — в задаче только пути порции, остальное воркер
            # получил при старте
            future_to_file = {}
            for start in range(0, total, _TASK_FILES):
                chunk = fb2_files[start:start + _TASK_FILES]
                future = executor.submit(_worker_task, [str(f) for f in chunk])
                future_to_file[future] = chunk

            # Process results with progress bar
            records = []
            # progress_callback — после каждой порции (~16 файлов): и для
            # отдачи прогресса, и чтобы запрос на остановку (см. docstring
            # __init__) заметился быстро, а не только после всего пасса.
            i = 0
            with tqdm.tqdm(total=total, desc="Processing FB2 files", unit="file",
                           file=sys.stdout, dynamic_ncols=True) as pbar:
                for future in concurrent.futures.as_completed(future_to_file):
                    chunk = future_to_file[future]
                    try:
                        for result_tuple in future.result():
                            if result_tuple:
                                records.append(BookRecord.from_tuple(result_tuple))
                    except Exception as e:
                        self.logger.log(f"[PASS 1] Error processing {chunk[0]} (+{len(chunk) - 1}): {e}")

                    i += len(chunk)
                    pbar.update(len(chunk))

                    if self.progress_callback:
                        try:
                            # 10-20% диапазон Pass 1 в общей шкале regen_csv.regenerate()
                            self.progress_callback(
                                10 + int(i / total * 9), 100,
                                f"Pass 1: Чтение FB2 файлов ({i}/{total})",
                            )
                        except Exception:
                            # Запрошена остановка (см. norm_stop_flag/sync_stop_flag) —
                            # отменяем необработанные futures вместо того, чтобы ждать,
                            # пока обработаются все оставшиеся файлы.
                            for f in future_to_file:
                                f.cancel()
                            executor.shutdown(wait=False, cancel_futures=True)
                            raise

        # concurrent.futures.as_completed() отдаёт futures в порядке ЗАВЕРШЕНИЯ
        # воркеров, а не в порядке отправки задач — это зависит от планировщика
        # ОС и от прогона к прогону меняется. Последующие пассы (особенно
        # консенсус в Pass4) при выборе между равнозначными вариантами иногда
        # опираются на порядок records (например, "первое встреченное значение
        # побеждает"), из-за чего один и тот же код на одной и той же
        # библиотеке иногда давал разные (хоть и одинаково допустимые)
        # результаты — порядок слов в имени автора, дробные номера подсерий
        # и т.п. Сортируем по пути файла — детерминированный, не зависящий от
        # платформы порядок, восстанавливающий воспроизводимость.
        records.sort(key=lambda r: str(r.file_path))

        self.logger.log(f"[PASS 1] Read {len(records)} files")
        return records
