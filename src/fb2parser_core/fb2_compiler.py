"""
FB2 Compilation Service

Объединяет несколько FB2-файлов одного автора и одной серии в один файл.
Работает исключительно с данными из BookRecord (результат pipeline generate_csv).

Порядок сортировки книг (многоуровневый):
  1. series_number — явный номер тома (целое число)
  2. Число в начале имени файла: "1. Название", "02 Название"
  3. date в <title-info> FB2 (год написания)
  4. date в <publish-info> FB2 (год издания)
  → Если порядок не определён → группа помечается как неопределённая

Выходной файл: UTF-8, структура:
  <description> с метаданными из первого файла группы (автор, жанр)
  <sequence name="Серия" number="1-7"/>
  Один <body> на каждую книгу с <title><p>N. Название</p></title>
"""

import html as _html
import os
import re
import unicodedata
import zlib
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

from . import ownership_hooks
from .evidence import UMBRELLA_ARC_SN_SOURCE, umbrella_cycle_number
from .fb2_utils import (
    declared_encoding_lies,
    long_path,
    read_fb2_bytes,
    replace_control_chars,
    write_fb2_bytes,
)
from .filename_stem import plain_stem
from .keyword_match import contains_any_keyword
from .path_safety import is_within
from .roman_numerals import roman_to_int
from .series_normalizer import _nfc_lower_yo as _norm_key

try:
    from .passes.pass1_read_files import BookRecord
except ImportError:
    BookRecord = None


# «Вторая трилогия», «2-я трилогия», «II трилогия» — N-й омнибус цикла.
_ORDINAL_STEMS = (('перв', 1), ('втор', 2), ('трет', 3), ('четв', 4), ('пят', 5),
                  ('шест', 6), ('седьм', 7), ('восьм', 8), ('девят', 9), ('десят', 10))
_ORDINAL_BEFORE_RE = re.compile(
    r'(?:(?<![а-яё])(перв|втор|трет|четв|пят|шест|седьм|восьм|девят|десят)[а-яё]*'
    r'|(?<!\d)(\d{1,2})\s*-\s*[яй]|(?<![a-z])([ivx]{1,4}))$'
)


def _ordinal_omnibus_range(text_before_word: str, size: int) -> Optional[Tuple[int, int]]:
    """Диапазон томов N-го омнибуса, если перед служебным словом («трилогия»)
    стоит порядковое слово: «Вторая трилогия» → (4, 6). Иначе None — тогда
    служебное слово означает тома 1..size, как раньше. Без этого «Первая» и
    «Вторая трилогия» обе получали 1-3, и одна удалялась как дубликат."""
    m = _ORDINAL_BEFORE_RE.search(text_before_word.lower().rstrip())
    if not m:
        return None
    if m.group(1):
        n = dict(_ORDINAL_STEMS)[m.group(1)]
    elif m.group(2):
        n = int(m.group(2))
    else:
        n = roman_to_int(m.group(3).upper()) or 0
    if n < 1:
        return None
    return (n - 1) * size + 1, n * size


def _omnibus_quality(path) -> Tuple[int, int]:
    """Качество версии сборника при равной полноте по томам (решение
    пользователя 2026-10-27, docs/series-duplicates.md): больше глав с
    заголовками, затем бо́льшая обложка. Пример — Гаркушин «Миры Содружества»:
    в одной версии вторая книга без разметки глав и с маленькой обложкой."""
    try:
        raw = read_fb2_bytes(path)
    except OSError:
        return 0, 0
    chapters = len(re.findall(rb'<section[^>]*>\s*<title>', raw))
    cover = 0
    ref = re.search(rb'<coverpage>.*?href="#([^"]+)"', raw, re.S)
    if ref:
        data = re.search(rb'<binary[^>]*\bid="' + re.escape(ref.group(1)) + rb'"[^>]*>(.*?)</binary>', raw, re.S)
        cover = len(data.group(1)) if data else 0
    return chapters, cover


class _Shingles(set):
    """Хэши фрагментов текста; sampled — прорежены (большой текст)."""
    sampled = False


def _best_precompiled(entries):
    """Самая полная по томам (шире диапазон); при равенстве — лучше размечена."""
    widest = max(hi - lo for _book, lo, hi in entries)
    tied = [e for e in entries if e[2] - e[1] == widest]
    if len(tied) == 1:
        return tied[0]
    return max(tied, key=lambda e: _omnibus_quality(e[0].abs_path))


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class CompilationBook:
    """Одна книга внутри группы компиляции."""
    record: object          # BookRecord
    abs_path: Path          # Абсолютный путь к файлу
    sort_key: Tuple         # (sort_level 0-3, value) — для сортировки
    sort_source: str        # "series_number" | "filename" | "title_date" | "publish_date"
    order_ambiguous: bool   # True если порядок не определён
    volume_label: str = ''  # Отображаемый номер тома: "1", "1-3", "Свиток 1" и т.п.


@dataclass
class CompilationGroup:
    """Группа файлов для компиляции."""
    author: str
    series: str
    books: List[CompilationBook]
    order_determined: bool  # False если хотя бы у одной книги ambiguous
    volume_range: str       # "1-7" или ""
    duplicate_paths: List[Path] = None  # Файлы-дубликаты для автоматического удаления
    kept_paths: List[Path] = None       # Файлы, которые остаются (для cleanup_only групп)
    excluded_paths: List[Path] = None        # Исключены вручную — не компилируются и не удаляются
    auto_excluded_paths: List[Path] = None  # Исключены автоматически из-за пробела в томах
    alphabetical_order: bool = False    # True — порядок не определён, отсортировано по названию
    cleanup_only: bool = False          # True — новая компиляция не нужна, только удалить дубликаты
    part_count: int = 0                 # > 0 если книги имеют паттерн N.M (том.часть): общее число частей
    series_complete: bool = True        # False если за пределами run'а есть другие тома серии
    original_books: List[CompilationBook] = None  # Полный список книг группы на момент сканирования
                                                    # (до ручных исключений) — нужен чтобы "вернуть
                                                    # в компиляцию" могло восстановить книгу.
    # Баг №109 (продолжение): организационная папка-обёртка (напр. "Мир
    # Вальдиры") из BookRecord.series_display_root — НЕ входит в `series`
    # (та же причина, что и у самого поля: не путать общее пространство
    # нумерации независимых подсерий), но нужна для отображения группы и
    # имени итогового файла, чтобы не терять контекст "чья это подсерия"
    # (см. docs/quality-roadmap.md). Заполняется в `_emit()` из книг группы.
    display_root: str = ""

    def __post_init__(self):
        if self.duplicate_paths is None:
            self.duplicate_paths = []
        if self.kept_paths is None:
            self.kept_paths = []
        if self.excluded_paths is None:
            self.excluded_paths = []
        if self.auto_excluded_paths is None:
            self.auto_excluded_paths = []
        if self.original_books is None:
            self.original_books = list(self.books)


@dataclass
class CompilationResult:
    """Результат компиляции одной группы."""
    group: CompilationGroup
    output_path: Path
    books_compiled: int
    source_paths: List[Path]
    success: bool
    error: str = ""


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class FB2CompilerService:
    """Сервис компиляции: анализирует записи и создаёт объединённые FB2."""

    # Regex для извлечения числа из начала stem:
    # "1. Название", "02 - Название", "3 Название", "1 Возмездие неизбежно"
    # Последний вариант: цифра + пробел + заглавная буква (без спецсимвола)
    _STEM_NUM_RE = re.compile(
        r'^(\d{1,4})\s*[.\-–—_)]\s*'           # "1. " / "02 - " / "3_"
        r'|^(\d{1,4})\s+(?=[А-ЯЁA-Z\(])'       # "1 Название" (пробел + заглавная)
        r'|\s+(\d{1,4})\s*[.\-–—_)]\s*'         # внутри: " 3. " / " 06.Название"
        r'|\s+(\d{1,4})$',                       # в конце: "Серия 1"
        re.UNICODE
    )

    # Сервисные слова для N томов (2..N)
    _SERIES_WORDS = [
        None,          # 0 — не используется
        None,          # 1 — одиночная книга
        'Дилогия',    # 2
        'Трилогия',   # 3
        'Тетралогия', # 4
        'Пенталогия', # 5
        'Гексалогия', # 6
        'Гепталогия', # 7
        'Окталогия', # 8
        'Ноналогия', # 9
        'Декалогия', # 10
    ]

    # Слова-маркеры «это целая серия целиком, в одном файле» без числа
    # томов (в отличие от _SERIES_WORDS выше, где слово само задаёт
    # число). Отдельный, узкий список для _precompiled_range() — НЕ
    # config's collection_keywords, тот используется в regen_csv для
    # другого смысла ("сборник РАЗНЫХ произведений").
    _WHOLE_SERIES_MARKERS = ('цикл', 'сага')

    # Regex для очистки сервисных слов/диапазонов из имени серии
    _SERIES_CLEAN_RE = re.compile(
        r'\s*\([^)]*\)\s*$'               # trailing (…)
        r'|\s*[тт]\.\s+\d+[-–]\d+\s*$'   # trailing т. 1-4
        r'|\s*\d+[-–]\d+\s*$',             # trailing 1-4
        re.IGNORECASE | re.UNICODE,
    )

    @classmethod
    def _safe_series_filename(cls, clean_series: str) -> str:
        """Серия для имени файла сборника. Первая «\\» — внутренний
        разделитель серии и подсерии (`_series_to_display`); остальные, как и
        «/», — из метаданных книги и в имени файла поднимали бы путь выше
        папки назначения (на Windows «\\» — разделитель каталогов)."""
        return re.sub(r'[\\/:*?"<>|]', '_', replace_control_chars(cls._series_to_display(clean_series)))

    @staticmethod
    def _series_to_display(series: str) -> str:
        """Конвертировать внутренний формат серии в отображаемую строку.

        'Отрок_Сотник\\1. Отрок'  → 'Отрок_Сотник 1. Отрок'
        'Хроники\\Первый цикл'    → 'Хроники. Первый цикл'
        'Серия'                   → 'Серия'
        """
        if '\\' not in series:
            return series
        root, sub = series.split('\\', 1)
        sub = sub.strip()
        m = re.match(r'^(\d+)\s*[\.\)]\s*(.+)$', sub)
        if m:
            return f'{root} {m.group(1)}. {m.group(2).strip()}'
        return f'{root}. {sub}'

    @staticmethod
    def _group_series_for_naming(group) -> str:
        """Серия группы для отображения/именования итогового файла.

        Баг №109 (продолжение): `group.series` намеренно НЕ содержит
        организационный корень ("Мир Вальдиры") — только он безопасен
        для нумерации/дедупликации. Но для человека, глядящего на превью
        или на итоговое имя файла, "Кроу" без контекста "чья это
        подсерия" — потерянная информация (реальный случай, замечено
        пользователем). Подставляем display_root ТОЛЬКО в текст, что
        идёт в `_clean_series_name`/`_series_to_display` дальше — ни на
        группировку, ни на поиск precompiled-диапазонов это не влияет.
        """
        display_root = getattr(group, 'display_root', '') or ''
        series = f"{display_root}\\{group.series}" if display_root else group.series
        if '\\' in series:
            root, sub = series.split('\\', 1)
            cycle_n = FB2CompilerService._umbrella_cycle_number(group, root.strip())
            if cycle_n is not None and not re.match(r'^\d+\.\s', sub.strip()):
                # Баг №145/№148: номер подцикла «зонтика» — порядок чтения
                # вселенной («Сумеречные охотники 1. Адские механизмы
                # (Трилогия)», «… 2. Орудия Смерти (…)»); в группировке номера
                # нет — только в имени и <sequence> сборника.
                series = f'{root}\\{cycle_n}. {sub}'
        return series

    @staticmethod
    def _umbrella_cycle_number(group, root: str) -> Optional[int]:
        """Номер подцикла «зонтика» для сборника этого подцикла, общий для всех
        его книг (баг №145; None — не подцикл «зонтика» или номера расходятся):
        - в исходной папке — «Корень N.» в именах файлов (тома с номером
          `filename_umbrella_arc`);
        - в библиотеке, где синхронизация переименовала файлы, — из метаданных:
          <sequence name="Корень" number="N"> (пишет синхронизация, баг №148)
          или <sequence name="Корень\\N. Подцикл"> (так подписан сборник)."""
        if not group.books or not root:
            return None
        if all(getattr(b.record, 'series_number_source', '') == UMBRELLA_ARC_SN_SOURCE for b in group.books):
            return umbrella_cycle_number((plain_stem(b.abs_path) for b in group.books), root)
        esc = re.escape(_html.escape(root.replace('ё', 'е')))
        seq_re = re.compile(
            r'<(?:\w+:)?sequence\b[^>]*name\s*=\s*"' + esc
            + r'(?:"[^>]*number\s*=\s*"(\d{1,3})"|\\(\d{1,3})\.\s)', re.IGNORECASE)
        numbers = set()
        for b in group.books:
            m = seq_re.search(FB2CompilerService._title_info_text(b.abs_path).replace('ё', 'е'))
            if m is None:
                return None
            numbers.add(int(m.group(1) or m.group(2)))
        return numbers.pop() if len(numbers) == 1 else None

    @staticmethod
    def _title_info_text(path: Path) -> str:
        """<title-info> файла в правильной кодировке ('' — не прочитался)."""
        try:
            raw = read_fb2_bytes(path)[:65536]
        except (OSError, ValueError):
            return ''
        m = re.search(rb'encoding\s*=\s*["\']([^"\']+)["\']', raw[:200])
        for enc in ((m.group(1).decode('ascii', 'replace'),) if m else ()) + ('utf-8', 'cp1251'):
            try:
                text = raw.decode(enc)
                break
            except (UnicodeDecodeError, LookupError):
                continue
        else:
            text = raw.decode('utf-8', 'replace')
        ti = re.search(r'<(?:\w+:)?title-info>.*?</(?:\w+:)?title-info>', text, re.S)
        return ti.group(0) if ti else ''

    @classmethod
    def _clean_series_name(cls, series: str) -> str:
        """Убрать сервисные слова и диапазоны из имени серии.

        «Солдат удачи (Тетралогия)»       → «Солдат удачи»
        «Солдат удачи. Тетралогия 1-4»   → «Солдат удачи. Тетралогия» (точечные
        субсерии не трогаем — они часть иерархии).
        """
        cleaned = cls._SERIES_CLEAN_RE.sub('', series).strip()
        # Убрать хвостовое сервисное слово после последней точки, если оно совпадает
        for kw in cls._SERIES_WORDS[2:]:
            if kw and cleaned.rstrip().lower().endswith('.' + kw.lower()):
                cleaned = cleaned[:-(len(kw) + 1)].strip()
                break
            if kw and re.search(
                rf'[.(\s]{re.escape(kw)}$', cleaned, re.IGNORECASE
            ):
                cleaned = re.sub(
                    rf'[.\s]*{re.escape(kw)}\s*$', '', cleaned,
                    flags=re.IGNORECASE
                ).strip()
                break
        return cleaned or series

    @classmethod
    def _run_stats(cls, books: list) -> tuple:
        """Вычислить статистику run'а для именования компиляции.

        Returns (top_lo, top_hi, n_volumes, has_subseries):
            top_lo      — минимальная верхнеуровневая позиция (sort_key[1])
            top_hi      — максимальная эффективная верхнеуровневая позиция
                          (раскрывает volume_label "N-M" для level-0 книг без secondary)
            n_volumes   — суммарное число логических томов
                          (раскрывает ВСЕ volume_label, включая sub-level)
            has_subseries — есть ли книги с sort_key[2] != 0
        """
        level0 = [b for b in books if b.sort_key[0] == 0]
        if not level0:
            return 1, 1, len(books), False, None

        _RNG = re.compile(r'^(\d+)\s*[-–—]\s*(\d+)$')

        # Для подсерий без числа в корне позиция хранится в sort_key[2] (parent_num=0).
        # Пример: "Отрок_Сотник\1. Отрок" → sort_key=(0,0,sub_ordinal,0).
        all_sub_plane = all(b.sort_key[1] == 0 for b in level0) and any(b.sort_key[2] != 0 for b in level0)
        if all_sub_plane:
            sub_positions = [b.sort_key[2] for b in level0 if b.sort_key[2] != 0]
            top_lo = min(sub_positions)
            top_hi = max(sub_positions)
            has_subseries = False
        else:
            top_lo = min(b.sort_key[1] for b in level0)

            top_hi_vals = []
            for b in level0:
                vl = (b.volume_label or '').strip()
                # Баг №116: «Том V-VI»/«Том VII-VIII» (файл, объединяющий
                # несколько томов) при sort_source='series_number_inner_tom'
                # тоже может иметь честный диапазон в volume_label ("7-8") —
                # matчим ЕГО первым. Старый дробный формат бага №62 ("12.1",
                # через ТОЧКУ) этим regex (дефис/тире) не матчится в принципе,
                # так что для него поведение не меняется — падает в тот же
                # sort_key[1]-фолбэк, что и раньше.
                m = _RNG.match(vl)
                top_hi_vals.append(int(m.group(2)) if m else b.sort_key[1])
            top_hi = max(top_hi_vals)

        # has_subseries: либо у кого-то sort_key[2]!=0, либо ОДНА и та же
        # top-позиция (sort_key[1]) встречается с РАЗНОЙ под-идентичностью
        # (sort_key[2], sort_key[3]) у разных файлов (разные подсерии/части
        # одной дуги — sort_key[2] для "5.1"/"5.2"/..., sort_key[3] для
        # "inline"-частей вида "Часть 1"/"Часть 2" при одинаковом sort_key[2]).
        # Важно требовать именно РАЗНУЮ под-идентичность, а не просто
        # "несколько файлов на одной позиции" — иначе банальный дубль/опечатка
        # номера тома (два разных файла с одинаковым sort_key=(0,9,0,0) —
        # реальный случай: "09. Последний бог.fb2" и "09.Проклятие
        # королей.fb2") ошибочно распознаётся как "N дуг" вместо честного
        # "1 позиция, дубль", раздувая словесную форму суффикса ("Тетралогия"
        # вместо плоского "в N книгах").
        _pos_subkeys: dict = {}
        for b in level0:
            _pos_subkeys.setdefault(b.sort_key[1], set()).add((b.sort_key[2], b.sort_key[3]))
        # Баг №62: sort_key[2] != 0 у sort_source='series_number_inner_tom' не
        # означает настоящую подсерию/дугу — это разметка "у этой позиции
        # найден только ЧАСТИЧНЫЙ внутренний том" (см. _determine_sort_key,
        # _normalize_complete_inner_tom_runs). Не должно включать
        # "Дилогия"/"Трилогия"-словесную форму суффикса вместо обычного
        # плоского "т. N-M" — граница диапазона и так честно показывает
        # дробную позицию через volume_range/_compute_volume_range.
        has_subseries = (
            any(b.sort_key[2] != 0 and b.sort_source != 'series_number_inner_tom' for b in level0)
            or any(len(v) > 1 for v in _pos_subkeys.values())
        )

        # dot_part: «Том N Книга M» — secondary = номер книги внутри тома.
        # n_volumes = число различных томов (sort_key[1]), не число файлов.
        all_dot_part = all(getattr(b, 'sort_source', '') == 'dot_part' for b in level0)
        if all_dot_part:
            n_volumes = len({b.sort_key[1] for b in level0})
        else:
            # Диапазоны считаем через объединение множеств (чтобы не задваивать пересечения).
            # Одиночные книги с известной позицией (sort_key[1]) добавляем В ТО ЖЕ
            # множество под этой позицией — иначе два разных файла на одной и той же
            # позиции (дубль/опечатка нумерации, см. комментарий про has_subseries
            # выше) считались бы как 2 разных тома вместо одного, раздувая "в N
            # книгах" сверх реального числа позиций (реальная компиляция
            # дедуплицирует такие коллизии через covered_hi — см. compile_group() —
            # этот подсчёт должен давать тот же результат). Книги без определённой
            # позиции (sort_key[1]==0) по-прежнему считаем каждую отдельно.
            _range_covered: set = set()
            _next_unique = -1
            for b in level0:
                vl = (b.volume_label or '').strip()
                m = _RNG.match(vl)
                if m:
                    _range_covered.update(range(int(m.group(1)), int(m.group(2)) + 1))
                elif b.sort_key[1]:
                    # Ключ — полная под-идентичность (top, sub, inline), а НЕ
                    # только верхняя позиция: иначе легитимные разные
                    # под-книги одной дуги (sort_key[2] разный — "5.1"/"5.2"/
                    # "5.3"/"5.4", или sort_key[3] разный — "Часть 1"/"Часть 2"
                    # при одинаковом sort_key[2]) схлопывались бы в одну, раз
                    # у них общий sort_key[1]. Совпадает — только когда ВСЕ
                    # три координаты совпадают, что и есть настоящий
                    # дубль/опечатка (см. комментарий у has_subseries выше).
                    _range_covered.add((b.sort_key[1], b.sort_key[2], b.sort_key[3]))
                else:
                    _range_covered.add(_next_unique)
                    _next_unique -= 1
            n_volumes = len(_range_covered)

        # Для групп с подсериями (has_subseries=True) определяем число верхних дуг —
        # различных значений sort_key[1]. Именно они определяют слово «Пенталогия» и т.п.,
        # тогда как n_volumes остаётся общим числом книг (для «в N книгах»).
        n_top_arcs = len({b.sort_key[1] for b in level0 if b.sort_key[1] != 0}) if has_subseries else None

        return top_lo, top_hi, n_volumes, has_subseries, n_top_arcs

    @classmethod
    def _series_suffix(cls, n_volumes: int, lo: int, hi: int = None, part_count: int = 0,
                       series_complete: bool = True, use_parts: bool = False,
                       lo_label: str = None, hi_label: str = None) -> str:
        """Вернуть суффикс для имени файла компиляции.

        n_volumes       — число логических томов в run'е
        lo              — первая позиция run'а
        hi              — последняя позиция run'а (если None — вычисляется как lo+n_volumes-1)
        part_count      — для dot_part: число физических частей; если > n_volumes,
                          добавляем «в N книгах» к служебному слову
        lo_label/hi_label — необязательные строковые метки границ вместо
                          голых lo/hi (баг №62: "12.1" вместо "12" для
                          незавершённого внутреннего тома на границе
                          диапазона) — используются ТОЛЬКО в отображении
                          "т. N-M", не влияют на n_volumes/арифметику.
        series_complete — True если серия считается завершённой на этом run'е
                          (нет других томов/блоков за его пределами). Если False —
                          используем «т. N-M» вместо «Дилогия/Трилогия/…», т.к.
                          наличие пропущенных/будущих томов означает незаконченность
                          (напр. тома 1,2,3 + отдельно том 6 — «т. 1-3», не «Трилогия»).

        Правила:
          • lo ∈ {0, 1} И series_complete → служебное слово (Дилогия, Трилогия…)
            или «в N книгах» если слова нет.
          • NOT series_complete (независимо от lo) → «т. N» / «т. N-M» — та же
            нотация, что и для частичного run'а: единообразно показывает диапазон
            вместо намёка на завершённость.
          • lo > 1 И series_complete (частичный run) → «т. N» или «т. N-M».
        """
        if hi is None:
            hi = lo + n_volumes - 1
        n_books = part_count if part_count > 0 else n_volumes
        # lo==hi==0 при n_volumes>1 — это НЕ настоящий диапазон позиций
        # 0..0, а признак того, что НИ У ОДНОЙ книги нет реальной позиции
        # в серии (_run_stats считает каждую такую книгу отдельным
        # "виртуальным" томом через уникальный отрицательный id — см. её
        # комментарий). Реальный случай (docs/quality-roadmap.md, баг
        # №45): папка "Рассказы" (Белаш Александр) — 7 самостоятельных
        # рассказов без номеров тома вообще — получала суффикс
        # "Гепталогия", хотя рассказы никак не связаны последовательностью
        # (в отличие от настоящей 7-томной серии, начинающейся с 1). Для
        # НАСТОЯЩЕГО диапазона lo=hi=0 означало бы единственный "том 0"
        # (n_volumes==1) — здесь n_volumes>1 однозначно выдаёт подделку.
        _fake_zero_range = (lo == 0 and hi == 0 and n_volumes > 1)
        if _fake_zero_range:
            # Нет ни слова "N-логия" (нет реальной последовательности), ни
            # диапазона "т. N-M" (нет реальных номеров вовсе) — только
            # честный счёт книг.
            return 'в 1 книге' if n_books == 1 else f'в {n_books} книгах'
        if lo in (0, 1) and series_complete:
            # Баг №109 (продолжение, по решению пользователя): если run
            # начинается с "0" (приквел/пролог — см. Правило 7 в
            # pass2_series_filename.py, где "Пролог" без номера тоже
            # получает sn="0") и дальше идёт настоящая последовательность
            # 1..hi, слово N-логии считаем ТОЛЬКО по главному циклу (hi
            # томов), не включая приквел в счёт. Реальный случай (Пехов
            # Алексей / "Хроники Сиалы"): "0. Змейка" (приквел) + уже
            # готовый омнибус трилогии "1-3" — правильно "Трилогия", а не
            # вводящая в заблуждение "Тетралогия" (никакого настоящего
            # четвёртого тома в цикле нет). Содержимое позиции 0 всё
            # равно попадает в скомпилированный файл — меняется только
            # подпись.
            _word_volumes = hi if (lo == 0 and hi > 0) else n_volumes
            if 2 <= _word_volumes < len(cls._SERIES_WORDS) and cls._SERIES_WORDS[_word_volumes]:
                word = cls._SERIES_WORDS[_word_volumes]
                if n_books > n_volumes:
                    return f'{word} в {n_books} книгах'
                return word
            if n_books == 1:
                return 'в 1 книге'
            return f'в {n_books} книгах'
        # Частичный run ИЛИ незавершённая серия — указываем диапазон томов/частей
        _lbl = 'ч.' if use_parts else 'т.'
        _lo_disp = lo_label or str(lo)
        _hi_disp = hi_label or str(hi)
        if lo == hi:
            _base = f'{_lbl} {_lo_disp}'
        else:
            _base = f'{_lbl} {_lo_disp}-{_hi_disp}'
        # Если известно суммарное число книг (arc-point предкомпиляции) — добавляем счёт
        n_books_total = part_count if part_count > 0 else n_volumes
        if n_books_total > n_volumes:
            return f'{_base} в {n_books_total} книгах'
        return _base

    @staticmethod
    def _suppress_redundant_suffix(safe_series: str, suffix: str) -> str:
        """Убрать из суффикса «в N книгах/томах» если серия уже содержит то же число."""
        import re as _re
        _SERIES_COUNT = _re.compile(
            r'\bв\s+(\d+)\s+(?:томах|книгах)\b|\b(\d+)\s+томов\b|\b(\d+)\s+книг(?:и)?\b',
            _re.IGNORECASE,
        )
        m = _SERIES_COUNT.search(safe_series)
        if not m:
            return suffix
        count = int(next(g for g in m.groups() if g is not None))
        m_suf = _re.search(r'\bв\s+(\d+)\s+(?:томах|книгах)\b', suffix, _re.IGNORECASE)
        if m_suf and int(m_suf.group(1)) == count:
            stripped = suffix[:m_suf.start()].rstrip(' ,;–-')
            return stripped
        return suffix

    def __init__(self, logger=None):
        self.logger = logger
        # Слова-маркеры "это компиляция всей серии в одном файле" (сборник,
        # антология, компиляция…) — та же настройка, что и в Pass2SeriesFilename
        # (app_settings.json), не отдельный список: см. _determine_sort_key,
        # где эти слова не дают Источникам Б/В/Г ошибочно принять позицию файла
        # в папке за номер тома внутри серии.
        try:
            from .settings_manager import SettingsManager
            _config_path = str(Path(__file__).resolve().parent.parent / 'fb2_data' / 'settings' / 'config.json')
            self.collection_keywords = SettingsManager(_config_path).get_list('collection_keywords') or []
        except Exception:
            self.collection_keywords = []

    def _log(self, msg: str):
        if self.logger:
            self.logger.log(msg)

    def _resolve_compile_genre(self, meta_genre: str, genre_override: str,
                                first_book_path: Optional[Path]) -> str:
        """Определить жанр итогового скомпилированного файла.

        Порядок приоритета:
        1. genre_override — явно передан вызывающим кодом, который уже
           точно знает жанр (см. auto_compile_library()).
        2. <genre> метаданных первой исходной книги, если непусто.
        3. Имя РЕАЛЬНОЙ genre-папки библиотеки — ищем среди сегментов пути
           первой книги совпадение (без учёта регистра) с именем папки
           верхнего уровня, ФАКТИЧЕСКИ существующей в library_path.
           Присвоение жанра папке (genre_assign.py) лишь пишет `<genre>` в
           метаданные файлов и не трогает genres.xml вообще — жанр может
           быть произвольной строкой, которую пользователь только что
           ввёл, ещё не зарегистрированной там. Ground truth — сама
           файловая система библиотеки, не статический справочник.
        4. То же самое, но по именам узлов genres.xml — на случай, если
           library_path недоступен (не настроен/не существует), считаем
           это менее надёжным резервом ради обратной совместимости.
           Нужно как safety-net для вызывающего кода, который НЕ прокидывает
           genre_override явно (например ручной инструмент компиляции —
           normalize/compiler в веб-UI, compiler_run()) — реальный случай:
           3 файла ("Квантовые джунгли", "Игра не для всех", "Зург")
           получили genre="other", хотя лежали внутри "Фантастика", потому
           что были скомпилированы через ЭТОТ путь, а не через
           auto_compile_library() (см. docs/quality-roadmap.md, баг №18/19).
        5. "other" — совсем ничего не найдено (как и раньше).
        """
        if genre_override:
            return genre_override
        if meta_genre:
            return meta_genre
        if first_book_path is not None:
            try:
                lib_names = {n.lower() for n in self._library_folder_names()}
                for part in first_book_path.parts:
                    if part.lower() in lib_names:
                        return part
            except Exception:
                pass
            try:
                names = {n.name.lower() for n in self._genre_node_names()}
                for part in first_book_path.parts:
                    if part.lower() in names:
                        return part
            except Exception:
                pass
        return ''

    def _library_folder_names(self):
        """Имена папок верхнего уровня реальной библиотеки (кэшируется на
        инстансе) — фактические genre-папки на диске, актуальнее статического
        genres.xml (который присвоение жанра никогда не обновляет)."""
        cached = getattr(self, '_library_folder_names_cache', None)
        if cached is not None:
            return cached
        names = []
        try:
            from .settings_manager import SettingsManager
            _fb2_data_dir = Path(__file__).resolve().parent.parent / 'fb2_data'
            _config_path = str(_fb2_data_dir / 'settings' / 'config.json')
            library_path = SettingsManager(_config_path).get_library_path() or ''
            if library_path:
                lib_dir = Path(library_path)
                if lib_dir.is_dir():
                    names = [p.name for p in lib_dir.iterdir() if p.is_dir()]
        except Exception:
            names = []
        self._library_folder_names_cache = names
        return names

    def _genre_node_names(self):
        """Плоский список всех узлов genres.xml (кэшируется на инстансе)."""
        cached = getattr(self, '_genre_nodes_cache', None)
        if cached is not None:
            return cached
        nodes = []
        try:
            from .genres_manager import GenresManager
            from .settings_manager import SettingsManager
            _fb2_data_dir = Path(__file__).resolve().parent.parent / 'fb2_data'
            _config_path = str(_fb2_data_dir / 'settings' / 'config.json')
            # get_genres_file_path() может вернуть путь, реально не
            # существующий (напр. сохранённое по умолчанию относительное
            # "genres.xml", которое не резолвится в текущий рабочий каталог
            # процесса) — не доверяем ему "как есть", сами проверяем и при
            # необходимости используем тот же дефолт, что
            # fb2parser_bridge._genres_path().
            genres_path = SettingsManager(_config_path).get_genres_file_path() or ''
            if not genres_path or not Path(genres_path).exists():
                genres_path = str(_fb2_data_dir / 'genres.xml')
            gm = GenresManager(genres_path)

            def _collect(ns):
                for n in ns:
                    nodes.append(n)
                    _collect(n.children)
            _collect(gm.root_nodes)
        except Exception:
            nodes = []
        self._genre_nodes_cache = nodes
        return nodes

    # ------------------------------------------------------------------
    # Ручное управление составом группы (перенесено из десктопной версии,
    # gui_compiler.py: _exclude_book/_restore_book/_recalc_consecutive_runs)
    # ------------------------------------------------------------------

    def recalc_consecutive_runs(self, group: CompilationGroup) -> None:
        """Найти непрерывные подряд идущие тома среди group.books, оставить
        наибольший непрерывный участок, остальные — в auto_excluded_paths.

        Вызывается после любого ручного исключения/восстановления книги —
        состав группы меняется, и то, что раньше было "без пропусков",
        может перестать им быть (и наоборот).
        """
        def _book_vol(b: CompilationBook) -> Optional[int]:
            vl = (b.volume_label or '').strip()
            m = re.match(r'^(\d+)', vl)
            return int(m.group(1)) if m else None

        vol_books = [(v, b) for b in group.books if (v := _book_vol(b)) is not None]
        vol_books.sort(key=lambda x: x[0])

        if not vol_books:
            group.volume_range = ''
            return

        # Разбиваем на consecutive runs по уникальным top-level томам — несколько
        # книг с одинаковым номером (подсерии 1.1/1.2/1.3, или два перевода одного
        # тома) считаются одной позицией, а не разрывом.
        unique_vols = sorted(set(v for v, _ in vol_books))
        runs_vols: List[List[int]] = []
        cur_run_vols = [unique_vols[0]]
        for i in range(1, len(unique_vols)):
            if unique_vols[i] == unique_vols[i - 1] + 1:
                cur_run_vols.append(unique_vols[i])
            else:
                runs_vols.append(cur_run_vols)
                cur_run_vols = [unique_vols[i]]
        runs_vols.append(cur_run_vols)

        if len(runs_vols) > 1:
            # Есть пробелы — оставляем наибольший run (при равенстве длины — последний)
            best_vols = max(runs_vols, key=lambda r: (len(r), r[0]))
            best_vol_set = set(best_vols)
            for v, b in vol_books:
                if v not in best_vol_set:
                    group.auto_excluded_paths.append(b.abs_path)
            group.books = [b for v, b in vol_books if v in best_vol_set]
            lo, hi = best_vols[0], best_vols[-1]
        else:
            lo, hi = unique_vols[0], unique_vols[-1]

        group.volume_range = f'{lo}-{hi}' if lo != hi else str(lo)
        group.order_determined = all(not b.order_ambiguous for b in group.books)

    def exclude_book(self, group: CompilationGroup, path: Path, delete: bool) -> None:
        """Исключить книгу из компиляции.

        delete=False: файл остаётся на диске нетронутым (excluded_paths).
        delete=True:  файл дополнительно помечается на удаление (duplicate_paths).
        """
        p_res = Path(path).resolve()
        group.books = [b for b in group.books if b.abs_path.resolve() != p_res]

        if delete:
            if not any(p.resolve() == p_res for p in group.duplicate_paths):
                group.duplicate_paths.append(Path(path))
        else:
            if not any(p.resolve() == p_res for p in group.excluded_paths):
                group.excluded_paths.append(Path(path))

        # Старые авто-исключения возвращаем в books — пересчёт рана решит заново,
        # какие из них теперь укладываются в непрерывный участок.
        orig = group.original_books or []
        for prev_auto in list(group.auto_excluded_paths):
            if not any(b.abs_path.resolve() == prev_auto.resolve() for b in group.books):
                for ob in orig:
                    if ob.abs_path.resolve() == prev_auto.resolve():
                        group.books.append(ob)
                        break
        group.auto_excluded_paths = []

        self.recalc_consecutive_runs(group)

    def restore_book(self, group: CompilationGroup, path: Path) -> None:
        """Вернуть книгу из excluded_paths/duplicate_paths обратно в компиляцию."""
        p_res = Path(path).resolve()

        group.excluded_paths = [x for x in group.excluded_paths if x.resolve() != p_res]
        group.duplicate_paths = [x for x in group.duplicate_paths if x.resolve() != p_res]

        orig = group.original_books or []
        for auto_p in list(group.auto_excluded_paths):
            if not any(b.abs_path.resolve() == auto_p.resolve() for b in group.books):
                for ob in orig:
                    if ob.abs_path.resolve() == auto_p.resolve():
                        group.books.append(ob)
                        break
        group.auto_excluded_paths = []

        if not any(b.abs_path.resolve() == p_res for b in group.books):
            for ob in orig:
                if ob.abs_path.resolve() == p_res:
                    group.books.append(ob)
                    break

        group.books.sort(key=lambda b: b.sort_key)
        group.order_determined = all(not b.order_ambiguous for b in group.books)
        self.recalc_consecutive_runs(group)

    # ------------------------------------------------------------------
    # Группировка записей
    # ------------------------------------------------------------------

    def find_groups(
        self,
        records: List,
        work_dir: Path,
        on_group=None,
    ) -> List[CompilationGroup]:
        """Найти все группы (автор + серия) с ≥2 файлами.

        Args:
            records: Список BookRecord из pipeline.
            work_dir: Корневая папка (для построения абсолютных путей).
            on_group: опциональный callback(CompilationGroup) — вызывается сразу
                      при добавлении каждой группы (до финальной сортировки).

        Returns:
            Список CompilationGroup, отсортированный по (author, series).
        """
        # Книги разных наборов владельцев не сливаются в один сборник
        # (docs/multiuser-design.md): иначе книга одного пользователя оказалась
        # бы внутри сборника другого. Каждый набор владельцев — отдельная
        # «библиотека» для поиска групп; пока владелец у всех один — часть одна.
        parts: Dict[Tuple[int, ...], List] = {}
        for rec in records:
            parts.setdefault(ownership_hooks.owner_set_key(work_dir / rec.file_path), []).append(rec)
        groups: List[CompilationGroup] = []
        for part in (parts.values() if len(parts) > 1 else [records]):
            groups.extend(self._find_groups_in(part, work_dir, on_group))
        groups.sort(key=lambda g: (g.author.lower(), g.series.lower()))
        self._log(f"Найдено групп для компиляции: {len(groups)}")
        return groups

    def _find_groups_in(self, records: List, work_dir: Path, on_group=None) -> List[CompilationGroup]:
        """find_groups для книг одного набора владельцев."""
        # Группировка по (author_lower, series_lower)
        # Нормализуем ё→е в ключах, чтобы "Тёмные звёзды" и "Темные звезды" попали в одну группу.
        # Для подсерий ("Серия N\Подсерия") ключ группировки — корневое название без номера,
        # чтобы файлы "Серия 04\Роман" и "Серия" попали в одну компиляцию.
        def _punct_norm(s: str) -> str:
            """Нормализовать знаки препинания для ключа группировки серий.

            Заменяем : . , ; ! ? « » " ' — – - на пробел, схлопываем пробелы.
            Это позволяет "Ревизор. Возвращение" и "Ревизор возвращение"
            (а также "Ревизор: Возвращение") попасть в один бакет.
            Применяем ТОЛЬКО к ключу группировки — само название серии не меняем.

            Баг №67 (docs/quality-roadmap.md): хвостовая пометка-уточнение
            «(Автор)»/«(СИ)» и т.п. в конце серии тоже отбрасываем перед
            нормализацией — та же конвенция, что и `_strip_author_suffix()`
            в pass4_consensus.py, только здесь она нужна ключу группировки
            find_groups(), а не отображаемому значению серии. Реальный
            случай: Клеванский Кирилл / "Сердце Дракона" — часть файлов
            несёт в метаданных "Сердце дракона (Клеванский)" (автор
            продублировал своё имя в конце серии), остальные — голое
            "Сердце Дракона"/"Сердце дракона". Без этой обрезки суффикс
            делал ключ группировки РАЗНЫМ, раскалывая одну серию на два
            несвязанных бакета компиляции.
            """
            s = re.sub(r'\s*\([^)]*\)\s*$', '', s).strip() or s
            normalized = _norm_key(s)
            normalized = re.sub(r'[:.;,!?«»"\'—–\-]+', ' ', normalized)
            return re.sub(r'\s+', ' ', normalized).strip()

        def _series_group_key(series: str) -> str:
            if '\\' not in series:
                return _punct_norm(series)
            root, sub = series.split('\\', 1)
            root = root.strip()
            sub = sub.strip()
            root_no_num = re.sub(r'\s+\d{1,4}\s*$', '', root).strip()
            # Корень без числа — подсерии независимы (Отрок_Сотник\Отрок vs \Сотник).
            # Исключение: подсерия начинается с буквенного порядкового номера «А.», «Б.», «В.»…
            # Такие подсерии объединяются в один бакет по корню (Серия\Б. X + Серия\В. Y → Серия).
            if root_no_num == root:
                if re.match(r'^[А-ЯЁ]\.\s', sub):
                    return _punct_norm(root)
                # Подсерия начинается с ведущего числа («1. Мы — были!») —
                # это нумерованная дуга внутри серии, а не независимое
                # ответвление. Сливаем в один бакет с плоскими файлами
                # той же серии, чтобы вся серия компилировалась как одна
                # книга со сквозной нумерацией дуг.
                if re.match(r'^\d{1,4}[.\s]', sub):
                    return _punct_norm(root)
                return _punct_norm(series)
            # Корень с числом (Серия 1\X, Серия 3\Y):
            # ключ = «Серия|X» — объединяем только одноимённые подсерии,
            # разные подсерии (X≠Y) остаются в разных бакетах.
            sub_key = _punct_norm(sub) if sub else ''
            base_key = _punct_norm(root_no_num) if root_no_num else _punct_norm(series)
            return f'{base_key}|{sub_key}' if sub_key else base_key

        ctx = SimpleNamespace(_punct_norm=_punct_norm, _series_group_key=_series_group_key,
                              records=records)
        self._build_series_buckets(records, ctx)
        self._merge_series_buckets(ctx)
        self._emit_groups_from_buckets(work_dir, on_group, ctx)
        self._suppress_covered_groups(ctx)
        return ctx.groups


    def _build_series_buckets(self, records, ctx) -> None:
        r"""find_groups, шаг 1: Бакеты (автор, серия), включая предпроход иерархических «Корень\Подсерия»."""
        _punct_norm = ctx._punct_norm
        _series_group_key = ctx._series_group_key
        # Предпроход: иерархические серии «Корень\Подсерия», где КОРЕНЬ без
        # числа, а ВСЕ записи подсерии делят ОДИН и тот же series_number —
        # это "гостевой" под-цикл, занимающий РОВНО один слот в общей
        # нумерации родителя (не самостоятельный многотомный цикл на
        # несколько позиций). Реальный случай (docs/quality-roadmap.md,
        # баг №37): Роллинс Джеймс / "Отряд «Сигма»" 1-17 — позиция 8
        # занята тетралогией "Такер Уэйн" (4 книги, ВСЕ с series_number=
        # "8"). По явному запросу пользователя такой под-цикл СЛИВАЕТСЯ с
        # плоским корнем в бакет-группировке ниже — итог: ОДНА серия
        # "Отряд «Сигма»" 1-17, где позиция 8 — сама тетралогия внутри.
        _covered_positions: Dict[Tuple[str, str], set] = {}
        _unnumbered_subs: set = set()
        _parent_positions: Dict[Tuple[str, str], set] = {}
        for rec in records:
            _series_r = (rec.proposed_series or '').strip()
            _author_r = (rec.proposed_author or '').strip()
            _sn_r = (rec.series_number or '').split('.')[0].strip()
            if '\\' not in _series_r:
                if _sn_r.isdigit():
                    _parent_positions.setdefault(
                        (_norm_key(_author_r), _punct_norm(_series_r)), set()).add(int(_sn_r))
                continue
            _root_r = _series_r.split('\\', 1)[0].strip()
            if re.sub(r'\s+\d{1,4}(?:\s*[-–—]\s*\d{1,4})?\s*$', '', _root_r).strip() != _root_r:
                continue  # корень уже с числом — не наш случай (отдельная логика выше)
            _slot_key = (_norm_key(_author_r), _series_r)
            if not _sn_r or not _sn_r.isdigit():
                _unnumbered_subs.add(_slot_key)
                continue
            _covered_positions.setdefault(_slot_key, set()).add(int(_sn_r))
        # Только "однослотовые" под-циклы (ВСЕ записи делят один номер) считаются
        # гостевой вставкой — многопозиционная подсерия (своя нумерация 1..N)
        # остаётся настоящим самостоятельным пробелом, не закрытием позиции.
        # Баг №154: и только в СВОБОДНЫЙ слот родителя, и только если номер
        # есть у всех книг подсерии — побочный цикл «Царь зверей\Мир Царя
        # зверей» («1. На полную мощность» + сборник рассказов без номера)
        # выглядел гостем на позиции 1, занятой «1. Царь зверей».
        _single_slot_by_root: Dict[Tuple[str, str], set] = {}
        for (_author_k2, _series_k2), _positions in _covered_positions.items():
            if len(_positions) != 1 or (_author_k2, _series_k2) in _unnumbered_subs:
                continue
            _root_k2 = _series_k2.split('\\', 1)[0].strip()
            _root_key = (_author_k2, _punct_norm(_root_k2))
            if _positions & _parent_positions.get(_root_key, set()):
                continue
            _single_slot_by_root.setdefault(_root_key, set()).update(_positions)

        buckets: Dict[Tuple[str, str], List] = {}
        for rec in records:
            author = (rec.proposed_author or '').strip()
            series = (rec.proposed_series or '').strip()
            if not author or not series:
                continue
            # Для иерархических серий «Серия N\Подсерия» ключ = корень без числа,
            # чтобы «Пожиратель 7-8\Город воров» слился с «Пожиратель 1-6, 9-11».
            # НО: если корень не имеет числа («Антиблицкриг\ВоенТур»), подсерия
            # независима и компилируется отдельно — используем полный путь как ключ.
            if '\\' in series:
                _arc_root = series.split('\\')[0].strip()
                _arc_base = re.sub(r'\s+\d{1,4}(?:\s*[-–—]\s*\d{1,4})?\s*$', '', _arc_root).strip()
                if _arc_base != _arc_root:
                    # Корень с числом → ключ = корень без числа (сливаем с плоскими томами)
                    sk = _punct_norm(_arc_base)
                elif (_norm_key(author), _punct_norm(_arc_root)) in _single_slot_by_root:
                    # Гостевой однослотовый под-цикл (напр. "Такер Уэйн" — вся
                    # тетралогия занимает позицию 8 родителя) — по явному
                    # запросу пользователя сливается ФИЗИЧЕСКИ с плоским
                    # корнем: итоговая компиляция — ОДНА серия "Отряд «Сигма»"
                    # 1-17, где позиция 8 — сама тетралогия внутри (не
                    # отдельный файл). См. также сортировку в
                    # _determine_sort_key() — arc_n остаётся общим слотом (8),
                    # внутренняя нумерация подсерии идёт вторым уровнем.
                    sk = _punct_norm(_arc_root)
                else:
                    # Корень без числа → подсерия потенциально независима, используем полный путь
                    sk = _series_group_key(series)
            else:
                sk = _series_group_key(series)
            key = (_norm_key(author), sk)
            buckets.setdefault(key, []).append(rec)
        ctx._single_slot_by_root = _single_slot_by_root
        ctx.buckets = buckets


    def _merge_series_buckets(self, ctx) -> None:
        r"""find_groups, шаг 2: Слияние бакетов (вариации автора/серии, «Серия» + «Серия\Арка»)."""
        _punct_norm = ctx._punct_norm
        buckets = ctx.buckets
        # Комбинированное слияние бакетов: работает когда автор И/ИЛИ серия отличаются.
        # Условия слияния пары бакетов (ak1,sk1) и (ak2,sk2):
        #   • авторы: words(ak1) ⊆ words(ak2) или равны
        #   • серии:  sk1 является хвостовым суффиксом sk2, или равны
        #   • хотя бы одно из двух условий — строгое (не равенство)
        #   • метаподтверждение: хотя бы у одной записи из бакета с ДЛИННОЙ серией
        #     metadata_series (после _punct_norm) совпадает с КОРОТКОЙ серией.
        # Канонический ключ: более длинный автор + более длинная серия.
        def _word_suffix_key(short_sk: str, long_sk: str) -> bool:
            ws = short_sk.split()
            wl = long_sk.split()
            return bool(ws) and len(ws) < len(wl) and wl[-len(ws):] == ws

        def _author_words(ak: str) -> set:
            return set(re.sub(r'[,;]', ' ', ak).split())

        all_keys = list(buckets.keys())
        merged = True
        while merged:
            merged = False
            all_keys = list(buckets.keys())
            for i, (ak1, sk1) in enumerate(all_keys):
                if (ak1, sk1) not in buckets:
                    continue
                for (ak2, sk2) in all_keys[i + 1:]:
                    if (ak2, sk2) not in buckets:
                        continue
                    if (ak1, sk1) == (ak2, sk2):
                        continue

                    aw1 = _author_words(ak1)
                    aw2 = _author_words(ak2)

                    # Автор: определяем направление подмножества.
                    # Лишние токены допустимы только если выглядят как инициалы/аббревиатуры
                    # (длина ≤3 символов или содержат точку). Иначе — соавтор, не сливаем.
                    def _is_abbrev_only(extra: set) -> bool:
                        def _is_abbrev(t: str) -> bool:
                            if len(t) <= 3 or '.' in t:
                                return True
                            # А_З_К / а_з_к — буквы через подчёркивания (псевдоним-инициалы)
                            # токены уже в нижнем регистре → проверяем [а-яёa-z]
                            if re.match(r'^[а-яёa-z](?:_[а-яёa-z])+$', t):
                                return True
                            return False
                        return all(_is_abbrev(t) for t in extra)

                    if aw1 == aw2:
                        author_dir = 0        # равны
                    elif aw1 < aw2 and _is_abbrev_only(aw2 - aw1):
                        author_dir = 12       # ak1 короче, ak2 — канонический (аббревиатура)
                    elif aw2 < aw1 and _is_abbrev_only(aw1 - aw2):
                        author_dir = 21       # ak2 короче, ak1 — канонический (аббревиатура)
                    elif aw1 < aw2 and sk1 == sk2:
                        author_dir = 12       # ak1 ⊂ ak2, одна серия → допускаем слияние
                    elif aw2 < aw1 and sk1 == sk2:
                        author_dir = 21       # ak2 ⊂ ak1, одна серия → допускаем слияние
                    else:
                        continue              # пересекаются или разные серии — соавтор

                    # Серия: определяем направление суффикса
                    if sk1 == sk2:
                        series_dir = 0
                    elif _word_suffix_key(sk1, sk2):
                        series_dir = 12       # sk1 короче, sk2 — содержит
                    elif _word_suffix_key(sk2, sk1):
                        series_dir = 21       # sk2 короче, sk1 — содержит
                    else:
                        continue              # никакого суффиксного отношения

                    # Хотя бы одно измерение должно быть строгим
                    if author_dir == 0 and series_dir == 0:
                        continue

                    # Канонический: длинный автор + длинная серия
                    canon_ak = ak2 if author_dir == 12 else ak1
                    canon_sk = sk2 if series_dir == 12 else sk1
                    short_sk  = sk1 if series_dir == 12 else sk2

                    # Метаподтверждение для серийного суффикса.
                    # ВАЖНО: metadata_series записи из ДЛИННОГО бакета часто
                    # буквально повторяет имя ЕГО ЖЕ папки/серии (canon_sk) —
                    # тогда "short_sk — суффикс metadata_series" проходит
                    # ТРИВИАЛЬНО, если short_sk оказывается общим бытовым
                    # словом, которое и так входит в состав canon_sk (пример:
                    # short_sk="времена", canon_sk="темные времена" — книга
                    # из папки «Тёмные времена» с metadata_series="Темные
                    # времена" "подтверждала" слияние с СОВСЕМ другой, не
                    # связанной серией «Времена» только потому, что "времена" —
                    # последнее слово в названии ЕЁ ЖЕ собственной длинной
                    # серии). Такое самоподтверждение не доказывает связи с
                    # короткой серией — исключаем metadata, совпадающую с
                    # canon_sk целиком.
                    if series_dir != 0:
                        long_recs = buckets.get((ak1, sk1) if series_dir == 21 else (ak2, sk2), [])
                        confirmed = any(
                            (mn := _punct_norm(r.metadata_series or ''))
                            and mn != canon_sk
                            and (mn == short_sk or _word_suffix_key(short_sk, mn))
                            for r in long_recs
                        )
                        if not confirmed:
                            continue

                    canon_key = (canon_ak, canon_sk)
                    # Поглощаем оба бакета в canonical (они могут быть разными от canon)
                    for src_key in [(ak1, sk1), (ak2, sk2)]:
                        if src_key != canon_key and src_key in buckets:
                            buckets.setdefault(canon_key, []).extend(buckets.pop(src_key))
                    merged = True

        # Дополнительный проход: объединяем бакет «Серия» с «Серия\Арка» того же автора,
        # если оба существуют. Это нужно когда часть книг имеет plain proposed_series,
        # а другие — proposed_series с именованной дугой (Серия\Дуга).
        # Пример: «Не ГГ» (тт.1,4) + «Не ГГ\Курсанты» (тт.2-3) → одна группа «Не ГГ».
        # В отличие от общего цикла выше, этот проход не трогает независимые подсерии
        # (Антиблицкриг\ВоенТур без umbrella), потому что там нет plain-бакета.
        #
        # ВАЖНО: как и в основном цикле слияния выше, само по себе совпадение
        # (автор, корень серии) недостаточно — «Земной круг» у Аберкромби это общее
        # название вселенной, а не только трилогии «Первый закон»: без проверки через
        # metadata_series эта склейка объединяла реальную трилогию (тома 1-3) с
        # совершенно другими самостоятельными романами той же вселенной (Герои,
        # Красная страна, Лучше подавать холодным — не части трилогии), просто
        # потому что их plain-серия текстово совпала с корнем арки. Требуем то же
        # metadata-подтверждение, что и основной цикл: хотя бы одна запись из
        # бакета арки должна иметь metadata_series, совпадающий с plain-корнем.
        def _bucket_positions(recs) -> set:
            return {int(n) for n in ((r.series_number or '').split('.')[0].strip() for r in recs)
                    if n.isdigit()}

        _all_keys = list(buckets.keys())
        for (ak, sk) in _all_keys:
            if (ak, sk) not in buckets:
                continue
            # Ищем бакеты того же автора, чей ключ начинается с sk + backslash
            for (ak2, sk2) in list(buckets.keys()):
                if ak2 != ak or sk2 == sk:
                    continue
                if (ak2, sk2) not in buckets:
                    continue
                sk2_norm = _norm_key(sk2)
                sk_norm  = _norm_key(sk)
                if sk2_norm.startswith(sk_norm + '\\'):
                    arc_recs = buckets.get((ak2, sk2), [])
                    confirmed = any(
                        _punct_norm(r.metadata_series or '') == sk_norm
                        or _word_suffix_key(sk_norm, _punct_norm(r.metadata_series or ''))
                        for r in arc_recs
                    )
                    if not confirmed:
                        continue
                    # Баг №157: номера арки пересекаются с номерами родителя
                    # («Свободные агенты» 1-3 и «Свободные агенты\Версия 2.0»
                    # 1-3) — это вариант серии со своей нумерацией, отдельный
                    # сборник, а не тома, заполняющие пробелы родителя.
                    if _bucket_positions(arc_recs) & _bucket_positions(buckets[(ak, sk)]):
                        continue
                    # sk — plain umbrella, sk2 — её подсерия, подтверждено metadata → сливаем
                    buckets[(ak, sk)].extend(buckets.pop((ak2, sk2)))


    def _emit_groups_from_buckets(self, work_dir, on_group, ctx) -> None:
        """find_groups, шаг 3: Группа компиляции по каждому бакету (_build_group_from_bucket)."""
        _punct_norm = ctx._punct_norm
        _single_slot_by_root = ctx._single_slot_by_root
        buckets = ctx.buckets
        groups: List[CompilationGroup] = []

        def _emit(g: CompilationGroup) -> None:
            # Баг №109 (продолжение): подхватываем display_root из первой
            # книги группы, у которой он задан — все книги ОДНОЙ группы
            # физически лежат в одной организационной папке, значение
            # должно быть одинаковым у всех (и обычно пустым).
            if not g.display_root:
                for _b in g.books:
                    _dr = getattr(_b.record, 'series_display_root', '') or ''
                    if _dr:
                        g.display_root = _dr
                        break
            # Дедупликация по имени файла (case-insensitive): из пары с одинаковым
            # именем оставляем больший файл в books, меньший → duplicate_paths.
            # Только на одной позиции группы: «3. Универсал/1. Часть первая» и
            # «4. Демон Разума/1. Часть первая» (позиции 3.1 и 4.1) — первые
            # тома разных подциклов, не копии (баг №152).
            if not g.cleanup_only and g.books:
                _seen: dict = {}  # (lower_name, sort_key) → CompilationBook (наибольший)
                _name_dups: list = []
                for _b in g.books:
                    _key = (_b.abs_path.name.lower(), tuple(_b.sort_key))
                    if _key not in _seen:
                        _seen[_key] = _b
                    else:
                        _prev = _seen[_key]
                        try:
                            _sz_b    = long_path(_b.abs_path).stat().st_size
                            _sz_prev = long_path(_prev.abs_path).stat().st_size
                        except OSError:
                            _sz_b = _sz_prev = 0
                        if _sz_b >= _sz_prev:
                            _name_dups.append(_prev)
                            _seen[_key] = _b
                        else:
                            _name_dups.append(_b)
                if _name_dups:
                    if g.duplicate_paths is None:
                        g.duplicate_paths = []
                    for _nd in _name_dups:
                        g.duplicate_paths.append(_nd.abs_path)
                    g.books = [_b for _b in g.books if _b not in _name_dups]
            # Тома подпапки, повторяющей сборник из этой группы, — её дубли
            # (см. _collect_parts_of_sibling_omnibus).
            if pending_parts and not g.cleanup_only:
                for _b in list(g.books) + list(g.original_books or []):
                    _pp = pending_parts.pop(_b.abs_path, None)
                    if _pp:
                        g.duplicate_paths = list(g.duplicate_paths or []) + _pp[1]
            if not self._verify_duplicate_paths(g, work_dir, rec_by_path):
                return
            groups.append(g)
            if on_group:
                on_group(g)

        rec_by_path = {work_dir / r.file_path: r for r in ctx.records}
        pending_parts = self._collect_parts_of_sibling_omnibus(work_dir, ctx)
        for (_, _), recs in buckets.items():
            self._build_group_from_bucket(recs, work_dir, _emit, _punct_norm, _single_slot_by_root)
        # Сборник не попал ни в одну группу компиляции — тома его подпапки
        # всё равно дубли: отдельная cleanup-группа «сборник остаётся».
        for omnibus_path, (omnibus, part_paths) in list(pending_parts.items()):
            pending_parts.pop(omnibus_path)
            _emit(CompilationGroup(
                author=(omnibus.proposed_author or '').strip(),
                series=(omnibus.proposed_series or '').strip() or plain_stem(omnibus_path),
                books=[],
                order_determined=True,
                volume_range='',
                duplicate_paths=part_paths,
                kept_paths=[omnibus_path],
                cleanup_only=True,
            ))
        ctx.groups = groups


    # Порог: ложные дубли аудита — 0–2% общего текста, переиздание в новой
    # редакции (баг №138, «Сармат») — ~51%, настоящие копии — 83–100%.
    _DUPLICATE_MIN_COVERAGE = 0.45
    # Книга без номера — копия тома сборника, только если её текст почти весь
    # в нём (настоящие копии — от 83%, см. выше).
    _UNNUMBERED_MIN_COVERAGE = 0.8
    _SHINGLE_WORD_RE = re.compile(r'[^\W\d_]+|\d+')
    _SHINGLE_BINARY_RE = re.compile(rb'<binary\b[^>]*>.*?</binary>', re.DOTALL | re.IGNORECASE)
    # Память: у больших текстов (больше _SHINGLE_LARGE_WORDS слов — от трёх
    # романов) хранится каждый _SHINGLE_SAMPLE-й фрагмент (по значению хэша —
    # одна и та же выборка во всех файлах); при сравнении с таким текстом обе
    # стороны приводятся к выборке (_shingle_share). В кэше — не больше
    # _SHINGLE_CACHE_SIZE файлов. Без этого сборник на 13 томов (~1,5 млн
    # слов) занимал ~100 МБ, а кэш на прогоне всей библиотеки рос без
    # предела — MemoryError на Test2 (2026-10-27), когда чужие сборники
    # стали попадать в проверку дублей.
    _SHINGLE_SAMPLE = 8
    _SHINGLE_LARGE_WORDS = 300_000
    _SHINGLE_CACHE_SIZE = 24
    _SHINGLE_ENCODING_RE = re.compile(rb'encoding\s*=\s*["\']([A-Za-z0-9_\-]+)')

    def _text_shingles(self, path: Path) -> set:
        """Множество хэшей 6-словных фрагментов текста книги (<body>), с кэшем
        по пути и времени изменения файла."""
        try:
            st = long_path(path).stat()
            key = (str(path), st.st_mtime_ns, st.st_size)
        except OSError:
            return set()
        cache = self.__dict__.setdefault('_shingle_cache', {})
        if key in cache:
            cache[key] = cache.pop(key)                     # недавно использованный — в конец
        else:
            try:
                raw = self._SHINGLE_BINARY_RE.sub(b'', read_fb2_bytes(path))
            except (OSError, ValueError):
                raw = b''
            m = self._SHINGLE_ENCODING_RE.search(raw[:200])
            encoding = m.group(1).decode('ascii') if m else 'utf-8'
            # encoding="latin-1" при тексте в UTF-8: иначе текст — мешанина, и
            # копия такой книги не узнаётся дублем (сервер 2026-11-02).
            if declared_encoding_lies(raw, encoding):
                encoding = 'utf-8'
            try:
                text = raw.decode(encoding, errors='replace')
            except LookupError:
                text = raw.decode('utf-8', errors='replace')
            body = text[text.find('<body'):] if '<body' in text else text
            words = self._SHINGLE_WORD_RE.findall(
                re.sub(r'<[^>]+>', ' ', body).lower().replace('ё', 'е'))
            # crc32, а не hash(): hash() строк в каждом процессе свой (PYTHONHASHSEED) —
            # выборка большого текста была бы разной от запуска к запуску, и
            # решения около порога «плавали» (Test2, 2026-10-27: «Цицерон.
            # Трилогия» — 45%, то дубль, то нет).
            hashes = (zlib.crc32(' '.join(words[i:i + 6]).encode('utf-8')) for i in range(len(words) - 5))
            if len(words) > self._SHINGLE_LARGE_WORDS:
                cache[key] = _Shingles(h for h in hashes if h % self._SHINGLE_SAMPLE == 0)
                cache[key].sampled = True
            else:
                cache[key] = _Shingles(hashes)
            while len(cache) > self._SHINGLE_CACHE_SIZE:
                cache.pop(next(iter(cache)))                # самый давний
        return cache[key]

    def _shingle_sets(self, *sets):
        """Наборы фрагментов в одной выборке: если хоть один прорежен (большой
        текст) — все приводятся к той же выборке, иначе как есть."""
        if not any(getattr(s, 'sampled', False) for s in sets):
            return sets
        n = self._SHINGLE_SAMPLE
        return tuple(s if getattr(s, 'sampled', False) else {h for h in s if h % n == 0} for s in sets)

    def _shingle_share(self, part, covering) -> float:
        """Доля фрагментов `part`, которые есть хоть в одном из `covering`."""
        part, *covering = self._shingle_sets(part, *covering)
        if not part:
            return 0.0
        return len(part & set().union(*covering)) / len(part)

    def _range_not_backed_by_text(self, book: CompilationBook, lo: int, hi: int,
                                  books: List[CompilationBook]) -> bool:
        """True, если в группе есть книги на позициях lo..hi, но ни одна из них
        не содержится в `book` по тексту — диапазон `book` ложный (баг №142).

        Нет книг в диапазоне или их текст не прочитать (нет файлов) — судить не
        по чему, False: прежнее поведение.
        """
        in_range = [b for b in books
                    if b is not book and b.sort_key[0] == 0 and lo <= b.sort_key[1] <= hi]
        if not in_range:
            return False
        own = self._text_shingles(book.abs_path)
        if not own:
            return False
        for b in in_range:
            other = self._text_shingles(b.abs_path)
            if not other or self._shingle_share(other, [own]) >= self._DUPLICATE_MIN_COVERAGE:
                return False
        return True

    def _group_text_covered(self, small: CompilationGroup, large: CompilationGroup) -> bool:
        """Текст каждой книги `small` есть в книгах `large` (не меньше
        _DUPLICATE_MIN_COVERAGE) — `small` можно целиком отдать в дубли.

        Баг №151: `_suppress_covered_groups` идёт после страховки №141 и
        подавлял группу по content_hash (первые 256 КБ) или по совпадению
        названий у 75% книг — оставшиеся 25%, уникальные книги, удалялись, как
        и книги с теми же названиями, но другим текстом. Файла нет — удалять
        нечего, судить не по чему (как в _verify_duplicate_paths).
        """
        covering = [self._text_shingles(b.abs_path) for b in large.books]
        for b in small.books:
            if not long_path(b.abs_path).exists():
                continue
            own = self._text_shingles(b.abs_path)
            share = self._shingle_share(own, covering)
            if not own or share < self._DUPLICATE_MIN_COVERAGE:
                self._log(
                    f"  ⚠ «{small.series}» не подавлена группой «{large.series}»: текст "
                    f"{b.abs_path.name} есть в ней лишь на {share:.0%}"
                )
                return False
        return True

    def _verify_duplicate_paths(self, g: CompilationGroup, work_dir: Path, rec_by_path: dict) -> bool:
        """Страховка: «дубль на удаление» — только файл, чей текст действительно
        есть в остающихся файлах группы (не меньше _DUPLICATE_MIN_COVERAGE).

        Баг №141 (аудит «СЕРИЯ.LitRPG», git show v2.54.000:docs/litrpg-audit.md): из 47 «дублей» в
        29 группах настоящих оказалось 4, остальные 43 — уникальные книги
        (0–2% общего текста): «Том 3» рядом с «Том 1 и 2», «Ark. Том 10 —
        Главы 1-9» вместо томов 1–9, части одного тома и т.д. Механизмы,
        помечающие дубли, разные; удалять книгу без подтверждения по тексту
        нельзя ни в одном из них. Неподтверждённый файл не удаляется: в
        обычной группе — исключается (не компилируется, остаётся на месте,
        его можно вернуть в компиляцию), в cleanup-группе — просто снимается;
        cleanup-группа без подтверждённых дублей не выводится.

        Возвращает False, если группу выводить не нужно.
        """
        if not g.duplicate_paths:
            return True
        others = [b.abs_path for b in g.books] + list(g.kept_paths or [])
        covering = [self._text_shingles(o) for o in others]
        confirmed: List[Path] = []
        old_editions = self.__dict__.get('_old_edition_paths', ())
        for dup in g.duplicate_paths:
            if dup in old_editions:
                pass  # старая редакция (№156): только исключается — никогда не удаляется
            elif not long_path(dup).exists():
                confirmed.append(dup)  # удалять нечего — терять тоже
                continue
            else:
                own, *cov = self._shingle_sets(self._text_shingles(dup), *covering)
                kept_text = set().union(*cov)
                share = len(own & kept_text) / len(own) if own else 0.0
                # Дубль больше всего, что остаётся, — удаляется, только если
                # совпадает почти целиком: иначе в нём есть то, чего нигде нет.
                # Сервер 2026-10-28: 22 решения очистки удаляли «Слесарь (в 22
                # книгах)», оставляя «(в 15 книгах)», — у .fb2.zip число книг из
                # имени не читалось, а 15/22 текста — выше порога.
                if own and share >= self._DUPLICATE_MIN_COVERAGE and (len(own) <= len(kept_text) or share >= 0.98):
                    confirmed.append(dup)
                    continue
                self._log(
                    f"  ⚠ {dup.name}: помечен дублем, но его текст есть в остальных файлах "
                    f"группы лишь на {share:.0%}"
                    + (" (и он больше их)" if len(own) > len(kept_text) else "") + " — не удаляется"
                )
            if g.cleanup_only:
                continue
            g.excluded_paths.append(dup)
            rec = rec_by_path.get(dup)
            if rec is not None and not any(b.abs_path == dup for b in g.original_books or []):
                g.original_books = list(g.original_books or []) + [self._make_book(rec, work_dir)]
        g.duplicate_paths = confirmed
        return bool(confirmed) or not g.cleanup_only

    def _collect_parts_of_sibling_omnibus(self, work_dir, ctx) -> Dict[Path, Tuple[object, List[Path]]]:
        """find_groups, шаг 3а: тома подпапки, которая повторяет книгу-сборник рядом.

        Баги №130/№131: в одной папке лежит сборник "Перумов. Летописи Разлома 2.
        Путь некроманта.fb2", а рядом — подпапка "Перумов. Путь некроманта" с
        его исходными томами "1. …" … "4. …" (проверено по тексту: сборник
        содержит их целиком). Серия томов может совпадать с серией сборника
        ("Летописи Разлома" из метаданных — тогда тома перемешивались с
        другими подпапками по номерам) или быть своей, из имени папки
        ("Путь некроманта" — тогда компиляция создала бы копию сборника).
        В обоих случаях новая компиляция не нужна: сборник уже есть.

        Подпапка относится к сборнику, если её имя без фамилии автора в начале
        совпадает с названием книги того же автора из родительской папки.
        Тогда тома подпапки убираются из своих бакетов и становятся дублями
        группы, в которую попал сам сборник (отдельные cleanup-группы на
        каждую подпапку только путали: «зачем они, если сборники уже в
        итоговой компиляции»); если сборник ни в одну группу не попал —
        отдельной cleanup-группой «сборник остаётся». Если сборник заметно
        меньше суммы томов (вероятно, урезанное издание), ничего не меняем.

        Возвращает {путь сборника: (запись сборника, пути томов)}.
        """
        buckets = ctx.buckets

        def _key(s: str) -> str:
            s = unicodedata.normalize('NFC', s).lower().replace('ё', 'е')
            return ' '.join(re.split(r'[\W_]+', s)).strip()

        def _unpacked_size(path: Path) -> int:
            try:
                return len(read_fb2_bytes(path))
            except OSError:
                return 0

        # Книги-кандидаты в сборники: (автор, папка, название) → запись.
        omnibus_index: Dict[Tuple[str, Path, str], object] = {}
        for rec in ctx.records:
            author = _norm_key((rec.proposed_author or '').strip())
            title = _key(rec.file_title or '')
            if author and title:
                omnibus_index.setdefault(
                    (author, (work_dir / rec.file_path).parent, title), rec)

        # Тома из бакетов, сгруппированные по (автор, папка).
        by_folder: Dict[Tuple[str, Path], List] = {}
        for (author_k, _), recs in buckets.items():
            for rec in recs:
                by_folder.setdefault((author_k, (work_dir / rec.file_path).parent), []).append(rec)

        dropped: set = set()
        pending: Dict[Path, Tuple[object, List[Path]]] = {}
        for (author_k, folder), parts in by_folder.items():
            author_tokens = set(_key(parts[0].proposed_author or '').split())
            words = _key(folder.name).split()
            while words and words[0] in author_tokens:
                words.pop(0)
            fkey = ' '.join(words)
            # Короткое имя ("Том 1", "Книги") — не повод для привязки.
            if len(fkey) < 6 or len(words) < 2:
                continue
            omnibus = omnibus_index.get((author_k, folder.parent, fkey))
            if omnibus is None:
                continue
            omnibus_path = work_dir / omnibus.file_path
            part_paths = [work_dir / r.file_path for r in parts]
            if _unpacked_size(omnibus_path) < sum(_unpacked_size(pp) for pp in part_paths) * 0.7:
                self._log(
                    f"  ⚠ {omnibus_path.name} заметно меньше томов из «{folder.name}» — "
                    f"вероятно, урезанное издание, тома не убираем."
                )
                continue
            self._log(f"  ℹ Тома из «{folder.name}» уже входят в {omnibus_path.name} — на удаление.")
            dropped.update(id(r) for r in parts)
            pending[omnibus_path] = (omnibus, part_paths)
        if dropped:
            for key in list(buckets):
                buckets[key] = [r for r in buckets[key] if id(r) not in dropped]
                if not buckets[key]:
                    del buckets[key]
        return pending


    def _suppress_covered_groups(self, ctx) -> None:
        """find_groups, шаг 4: POST-PASS: подавить группы, полностью покрытые другой группой."""
        groups = ctx.groups
        # ── POST-PASS: подавить compile-группы, полностью покрытые другой группой.
        #
        # Случай A (parent-child): серия малой группы — подсерия большой (prefix + '\\')
        #   + полное content_hash-совпадение книг малой группы с книгами
        #   большой (баг №109: раньше вместо хэша достаточно было числового
        #   вхождения диапазона томов малой в диапазон большой — ложно
        #   срабатывало на двух НЕЗАВИСИМЫХ подсериях одной вселенной с
        #   совпадающей по случайности локальной нумерацией, см. коммент
        #   у самой проверки ниже).
        #   Пример: Рубеж\Сирийский рубеж (т. 5-8) ⊂ Рубеж (1-11) — те же
        #   книги, поэтому хэши совпадают и без отдельной проверки диапазона.
        #
        # Случай B (content-hash дубль): разные серии одного автора с полным
        #   совпадением content_hash книг — одни и те же файлы под разными именами серий.
        #   Побеждает группа с «правильной» серией: предпочитаем подсерийный путь (\\),
        #   потом более длинное имя серии, потом большее число книг.
        #   Пример: «Покоряя небо» (папка-сборник) vs «Авиатор\Назад в СССР» (правильное).
        _compile_only = [g for g in groups if not g.cleanup_only]
        if len(_compile_only) > 1:
            def _hashes(g):
                return {b.record.content_hash for b in g.books if b.record.content_hash}

            def _series_quality(g):
                """Чем выше — тем «правильнее» серия. Выбираем победителя при hash-дубле."""
                has_sub  = 1 if '\\' in g.series else 0
                ser_len  = len(g.series)
                n_books  = len(g.books)
                return (has_sub, ser_len, n_books)

            def _nt(s):
                s = re.sub(r'\[.*?\]|\(.*?\)', '', (s or '').lower())
                s = s.replace('ё', 'е')
                return re.sub(r'\s+', ' ', s).strip()

            # Группируем по автору — сравниваем только внутри одного автора.
            from collections import defaultdict as _dd
            _by_author = _dd(list)
            for _g in _compile_only:
                _by_author[_g.author].append(_g)

            _suppressed: set = set()
            for _author_groups in _by_author.values():
                if len(_author_groups) < 2:
                    continue
                for _small in _author_groups:
                    if id(_small) in _suppressed:
                        continue
                    for _large in _author_groups:
                        if _large is _small or id(_large) in _suppressed:
                            continue

                        # ── Случай A: parent-child ──────────────────────────
                        # Реальный баг (Test1, Эльтеррус Иар): "Русский Сонм\
                        # Горькие травы" (т. 1-3, книги "Лунное стекло"/
                        # "Священный метод"/"Дар") и родитель "Русский Сонм"
                        # (т. 1-3, СОВЕРШЕННО ДРУГИЕ книги "Огонь и ветер"/
                        # "Игры морока"/"Демиурги. Полигон богов") — два
                        # НЕЗАВИСИМЫХ произведения одной вселенной автора,
                        # каждое со своей локальной нумерацией 1-3. Числовое
                        # совпадение диапазонов — совпадение, не признак
                        # общего контента. Раньше диапазон-в-диапазоне сам по
                        # себе (без проверки хэша) считался достаточным
                        # доказательством — помечал ВСЕ 3 файла "Горькие
                        # травы" как дубликаты с kept_paths=[] (ничего не
                        # остаётся!) — при применении удалило бы книги
                        # безвозвратно, не заменяя их ничем.
                        #
                        # Пример из комментария выше ("Рубеж\Сирийский рубеж
                        # (т. 5-8) ⊂ Рубеж (1-11)") остаётся рабочим: там
                        # подсерия и родитель РЕАЛЬНО делят те же файлы, так
                        # что хэши совпадут и без отдельной проверки диапазона
                        # — сам диапазон при этом никакой дополнительной
                        # гарантии не даёт, только хэш подтверждает, что речь
                        # об одном и том же контенте.
                        if _small.series.startswith(_large.series + '\\'):
                            _sh, _lh = _hashes(_small), _hashes(_large)
                            _covered = bool(_sh) and bool(_lh) and _sh <= _lh
                            if _covered and self._group_text_covered(_small, _large):
                                _small.cleanup_only = True
                                _small.duplicate_paths = [b.abs_path for b in _small.books]
                                _small.kept_paths = []
                                _small.books = []
                                _suppressed.add(id(_small))
                                break

                        # ── Случай B/C: разные серии одного автора ──────────
                        else:
                            _sh, _lh = _hashes(_small), _hashes(_large)
                            _covered = False

                            # B: content_hash включение — файлы идентичны побайтово
                            if _sh and _lh and _sh <= _lh:
                                if _sh < _lh or _series_quality(_small) < _series_quality(_large):
                                    _covered = True

                            # C: title-overlap — одни и те же книги под разными именами серий
                            # (хэши отличаются из-за разных метаданных/редакций).
                            if not _covered and _series_quality(_small) < _series_quality(_large):
                                _tl = {_nt(b.record.file_title) for b in _large.books}
                                _matches = sum(
                                    1 for b in _small.books
                                    if len(_nt(b.record.file_title)) > 8
                                    and _nt(b.record.file_title) in _tl
                                )
                                if _small.books and _matches / len(_small.books) >= 0.75:
                                    _covered = True

                            if _covered and self._group_text_covered(_small, _large):
                                _small.cleanup_only = True
                                _small.duplicate_paths = [b.abs_path for b in _small.books]
                                _small.kept_paths = []
                                _small.books = []
                                _suppressed.add(id(_small))
                                break


    def _build_group_from_bucket(self, recs, work_dir, _emit, _punct_norm, _single_slot_by_root) -> None:
        """Тело цикла по бакетам из find_groups() — одна группа компиляции."""
        if len(recs) < 2:
            return
        author = recs[0].proposed_author.strip()

        ctx = SimpleNamespace(author=author)
        self._group_series_and_books(recs, work_dir, ctx)
        if self._group_skip_if_all_arc_precompiled(ctx):
            return
        self._group_service_word_correction(ctx)
        self._group_collection_correction(_emit, ctx)
        self._group_majority_numbering_correction(ctx)
        self._group_match_multipart_titles(ctx)
        self._group_renumber_by_title_toms(ctx)
        self._group_whole_edition_vs_toms(ctx)
        if self._group_filter_precompiled(_emit, ctx):
            return
        self._group_filter_dominant_folder(ctx)
        self._group_prefer_new_edition(ctx)
        self._group_dedupe_by_title(ctx)
        self._group_dedupe_by_position(ctx)
        if self._group_dedupe_by_content(_emit, ctx):
            return
        if self._group_emit(_emit, _punct_norm, _single_slot_by_root, ctx):
            return


    def _group_series_and_books(self, recs, work_dir, ctx) -> None:
        """Группа компиляции, шаг 1: Имя серии группы и список книг с ключами сортировки."""
        # Определяем имя серии для группы.
        # Если все записи принадлежат одной подсерии — используем полный путь
        # (Root\Sub), чтобы сохранить имя и порядковый номер подсерии.
        # Если записи из разных подсерий (объединённая группа вида Серия N\X +
        # Серия M\Y) — используем очищенный корень.
        _all_subs = {r.proposed_series.strip().split('\\', 1)[1]
                     for r in recs if '\\' in r.proposed_series}
        _s0 = recs[0].proposed_series.strip()
        # Первая запись с подсерией ('\\') — используем её как источник серии
        # если recs[0] оказался плоской записью (folder_dataset без arc-детекции).
        _s_with_sub = next((r.proposed_series.strip() for r in recs
                            if '\\' in r.proposed_series), None)
        # Если в группе есть записи без подсерии — их название задаёт зонтичную серию.
        # Пример: "Не ГГ" (тт.1,4) + "Не ГГ\Курсанты" (тт.2-3) → серия = "Не ГГ".
        _plain = next((r.proposed_series.strip() for r in recs
                       if '\\' not in r.proposed_series), None)
        if _plain:
            series = _plain
        elif len(_all_subs) == 1 and _s_with_sub:
            # Единственная подсерия и нет плоских книг — берём полный путь
            series = _s_with_sub
        else:
            if '\\' in _s0:
                _root = _s0.split('\\')[0].strip()
                series = re.sub(r'\s+\d{1,4}\s*$', '', _root).strip() or _root
            else:
                series = _s0

        books = [self._make_book(rec, work_dir) for rec in recs]
        duplicate_paths: List[Path] = []

        # Названия всех книг группы — запасная привязка диапазона к серии
        # в _precompiled_range() для франшиз, где имя серии-зонтика не
        # встречается в именах отдельных томов (см. docstring метода).
        _group_titles = [b.record.file_title or plain_stem(b.abs_path) for b in books]
        # Максимальная известная позиция в группе — единственный источник
        # правды для диапазонов вида "N-финал" (баг №68 доп.), где верхняя
        # граница не числовая. Считаем ОДИН раз на весь бакет.
        #
        # Конец диапазона у файла на своей позиции N («Фильма 7-8» — N=7)
        # — тоже известная позиция. Реальный случай (Акунин, «Смерть на
        # брудершафт», 2026-11-25): «Весь цикл в одном томе» без номера
        # получал «1-7» по позиции 7 у «7-8», и «Фильма 7-8» шёл в сборник
        # вторым томом после цельного цикла — текст 7–8 дважды, «Октология».
        _max_known_pos = 0
        _ranges = {id(b): self._precompiled_range(b, series, _group_titles) for b in books}
        for b in books:
            if b.sort_key[0] != 0 or not isinstance(b.sort_key[1], int) or b.sort_key[1] <= 0:
                continue
            _max_known_pos = max(_max_known_pos, b.sort_key[1])
            lo, hi = _ranges[id(b)]
            if lo == b.sort_key[1] and hi > _max_known_pos:
                _max_known_pos = hi
        # Файл без своей позиции, но с диапазоном, продолжающим известный ряд
        # («Фильма 9-10» без <sequence> после «7-8»), — тоже известные позиции:
        # иначе цикл из 10 фильм назывался «Окталогией». Только продолжение
        # ряда — случайное «1914-1918» в названии границу не раздувает.
        _extended = True
        while _max_known_pos and _extended:
            _extended = False
            for b in books:
                lo, hi = _ranges[id(b)]
                if 1 < lo <= _max_known_pos + 1 and _max_known_pos < hi < 1900:
                    _max_known_pos, _extended = hi, True
        _max_known_pos = _max_known_pos or None
        ctx._group_titles = _group_titles
        ctx._max_known_pos = _max_known_pos
        ctx.books = books
        ctx.duplicate_paths = duplicate_paths
        ctx.series = series


    def _group_skip_if_all_arc_precompiled(self, ctx) -> bool | None:
        """Группа компиляции, шаг 2: Пропуск: все книги — предкомпиляции разных арок с внутренними диапазонами."""
        _group_titles = ctx._group_titles
        _max_known_pos = ctx._max_known_pos
        books = ctx.books
        series = ctx.series
        # --- Если все книги в группе — уже предкомпиляции с разными series_number,
        # это отдельные скомпилированные подсерии — не объединяем их дальше.
        # Пример: "Вселенная Сафари 2. Егерь (Трилогия)" + "Вселенная Сафари 3.
        # Чёрный археолог (Трилогия)" → оба уже готовы, merge не нужен.
        # volume_label может быть ещё "2"/"3" (до контекстной коррекции),
        # поэтому проверяем через _precompiled_range напрямую.
        _precomp_ranges = {
            id(b): self._precompiled_range(b, series, _group_titles, _max_known_pos)
            for b in books
        }
        _all_precompiled = all(hi > 0 for lo, hi in _precomp_ranges.values())
        if _all_precompiled and len(books) >= 2:
            _sn_vals = [b.record.series_number or '' for b in books]
            # Только если series_number — простые целые числа (arc-номера: 2, 3…),
            # а не диапазоны ("1-3") и не пустые значения.
            _plain_ints = all(re.match(r'^\d+$', sn) for sn in _sn_vals)
            if _plain_ints and len(set(_sn_vals)) == len(_sn_vals):
                # Дополнительная проверка: если все arc-позиции одноточечные (lo==hi),
                # это отдельные arc'и родительской серии — их нужно компилировать вместе.
                # Пропускаем только если хотя бы один имеет многокнижный диапазон (lo<hi).
                _any_multi = any(lo < hi for lo, hi in _precomp_ranges.values())
                if _any_multi:
                    return True  # пропускаем — подсерии с внутренними диапазонами


    def _group_service_word_correction(self, ctx) -> None:
        """Группа компиляции, шаг 3: Контекстная коррекция: книги с сервисным словом (Трилогия…)."""
        _group_titles = ctx._group_titles
        _max_known_pos = ctx._max_known_pos
        books = ctx.books
        series = ctx.series
        # --- Контекстная коррекция: книги с сервисным словом (Трилогия…)
        # без явного series_number, которые не были опознаны _precompiled_range
        # как предкомпиляция из-за отсутствия связи с именем серии в stem.
        # Если в группе уже есть отдельные тома 1..N (N = число из слова),
        # принудительно задаём series_number='1-N' и пересчитываем sort_key.
        _known_positions = {
            (b.sort_key[2] if b.sort_key[0] == 0 and b.sort_key[1] == 0 else b.sort_key[1])
            for b in books if b.sort_key[0] == 0
        } - {0}
        _SWORDS_IDX = {kw.lower(): idx for idx, kw in enumerate(self._SERIES_WORDS) if kw}
        _SWORDS_PAT = re.compile(
            '|'.join(re.escape(kw) for kw in _SWORDS_IDX),
            re.IGNORECASE | re.UNICODE,
        )
        for book in books:
            # Уже опознанная предкомпиляция — пропускаем
            if self._RANGE_NUM_RE.match(book.volume_label or ''):
                continue
            stem_title = (plain_stem(book.abs_path) + ' ' + (book.record.file_title or '')).lower()
            m = _SWORDS_PAT.search(stem_title)
            if not m:
                continue
            # Сервисное слово — часть САМОГО НАЗВАНИЯ серии (не структурный
            # маркер "N-в-одном файле") — см. пояснение в _precompiled_range,
            # баг №51. Иначе КАЖДЫЙ отдельный том серии вроде "Трилогия
            # Дэвабада" ложно принудительно помечался диапазоном 1-N.
            if m.group(0).lower() in series.lower():
                continue
            n_vols = _SWORDS_IDX[m.group(0).lower()]
            # Условие: все тома 1..N присутствуют среди других книг группы
            if set(range(1, n_vols + 1)).issubset(_known_positions):
                book.record.series_number = f'1-{n_vols}'
                # Пересчитываем через _precompiled_range
                lo, hi = self._precompiled_range(book, series, _group_titles, _max_known_pos)
                if hi > lo:
                    book.sort_key = (0, lo, 0, 0)
                    book.volume_label = f'{lo}-{hi}'
                    book.sort_source = 'filename_range'
                    book.order_ambiguous = False


    def _group_collection_correction(self, _emit, ctx) -> None:
        """Группа компиляции, шаг 4: Коррекция «Сборника» и карта дуг."""
        author = ctx.author
        books = ctx.books
        series = ctx.series
        # --- Коррекция «Сборника»: книга с «Сборник» в имени без подсерии.
        # Читаем <annotation> сборника и сопоставляем имена всех дуг группы
        # с её текстом — так один сборник может покрывать несколько подсерий.
        # Все совпавшие дуги: отдельные книги → duplicate_paths.
        _SBORNIK_RE = re.compile(r'\bсборник\b', re.IGNORECASE)
        # Карта дуг: arc_num → {'name': str, 'books': [CompilationBook]}
        # Все книги с подсерией в proposed_series (содержат '\\').
        _arc_map2: dict = {}
        for _b in books:
            if '\\' not in (_b.record.proposed_series or ''):
                continue
            _arc_num = _b.sort_key[1] if _b.sort_key[0] == 0 and _b.sort_key[1] else 0
            if not _arc_num:
                continue
            if _arc_num not in _arc_map2:
                _sub = (_b.record.proposed_series or '').split('\\')
                _arc_part = _sub[1].strip() if len(_sub) >= 2 else ''
                _arc_name = re.sub(r'^\d+\.\s*', '', _arc_part).lower().replace('ё', 'е')
                _arc_map2[_arc_num] = {'name': _arc_name, 'books': []}
            _arc_map2[_arc_num]['books'].append(_b)

        if _arc_map2:
            for _book in list(books):
                if self._RANGE_NUM_RE.match(_book.volume_label or ''):
                    continue
                if not _SBORNIK_RE.search(plain_stem(_book.abs_path)):
                    continue
                if '\\' in (_book.record.proposed_series or ''):
                    continue
                # Приоритет: аннотация из файла, запасной — имя файла
                _search_text = self._extract_annotation_text(_book)
                if not _search_text:
                    _search_text = plain_stem(_book.abs_path).lower().replace('ё', 'е')
                # Ищем ВСЕ совпавшие дуги:
                # 1) по названию дуги (≥2 слов совпадают)
                # 2) по названиям книг дуги (хотя бы одна книга упомянута)
                _matched_arcs = []
                for _arc_num, _arc_info in _arc_map2.items():
                    # Критерий 1: название дуги
                    _words = [w for w in _arc_info['name'].split() if len(w) >= 3]
                    _score = sum(1 for w in _words if w in _search_text)
                    if _score >= 2:
                        _matched_arcs.append(_arc_num)
                        continue
                    # Критерий 2: хотя бы одна книга дуги упомянута в тексте
                    for _ab in _arc_info['books']:
                        _btitle = (_ab.record.file_title or plain_stem(_ab.abs_path)).lower().replace('ё', 'е')
                        _btitle = re.sub(r'^\d+\.\s*', '', _btitle).strip()
                        _bwords = [w for w in _btitle.split() if len(w) >= 4]
                        if _bwords and sum(1 for w in _bwords if w in _search_text) >= min(2, len(_bwords)):
                            _matched_arcs.append(_arc_num)
                            break
                if not _matched_arcs:
                    continue
                _matched_arcs.sort()
                # Сборник занимает позицию наименьшей дуги
                _book.sort_key = (0, _matched_arcs[0], 0, 0)
                _book.volume_label = str(_matched_arcs[0])
                _book.sort_source = 'inferred_sbornik'
                _book.order_ambiguous = False
                # Все книги совпавших дуг → дубликаты Сборника.
                # Сборник эмитируется как cleanup_only группа и убирается из books,
                # чтобы оставшиеся дуги обрабатывались независимо.
                _all_arc_books_to_remove: set = set()
                _sbornik_dup_paths = []
                for _arc_num in _matched_arcs:
                    for _arc_book in _arc_map2[_arc_num]['books']:
                        _sbornik_dup_paths.append(_arc_book.abs_path)
                        _all_arc_books_to_remove.add(_arc_book.abs_path)
                books = [b for b in books if b.abs_path not in _all_arc_books_to_remove]
                _arc_range = (
                    f'{_matched_arcs[0]}-{_matched_arcs[-1]}'
                    if len(_matched_arcs) > 1 else str(_matched_arcs[0])
                )
                _emit(CompilationGroup(
                    author=author, series=series, books=[],
                    order_determined=True,
                    volume_range=_arc_range,
                    duplicate_paths=_sbornik_dup_paths,
                    kept_paths=[_book.abs_path],
                    cleanup_only=True,
                ))
                books = [b for b in books if b.abs_path != _book.abs_path]
        ctx.books = books


    def _group_majority_numbering_correction(self, ctx) -> None:
        """Группа компиляции, шаг 5: Групповая коррекция по преобладающему способу нумерации."""
        books = ctx.books
        # --- Групповая коррекция: если большинство книг группы используют
        # series_number из метаданных, то книги где filename перебил метаданные
        # исправляем обратно по мета. Это решает случай когда файлы пронумерованы
        # "1. Книга 1", "2. Книга 2", "3. Книга 3" но book 3 на самом деле том 4.
        _sn_meta_books = [b for b in books if b.sort_source == 'series_number'
                          and b.sort_key[0] == 0 and b.sort_key[1] > 0]
        _sn_file_books = [b for b in books if b.sort_source == 'filename'
                          and b.sort_key[0] == 0 and b.record.series_number
                          and re.match(r'^\d+$', b.record.series_number.strip())]
        if len(_sn_meta_books) > len(_sn_file_books) and _sn_file_books:
            # Правдоподобность (баг №68, docs/quality-roadmap.md): метадата
            # большинства книг группы не гарантирует, что КОНКРЕТНОЕ значение
            # meta_n правдоподобно — реальный случай (Клеванский Кирилл /
            # "Сердце Дракона"): один файл несёт битую метадату стороннего
            # инструмента (<sequence number="32">, автор метаданных —
            # "Telegram Bot"), хотя правильный номер "18" уже верно
            # извлечён из имени файла/заголовка. Большинство ОСТАЛЬНЫХ
            # книг группы честно используют метаданные (позиции 1-15) —
            # это удовлетворяло условию "большинство доверяет метадате" и
            # безусловно затирало верный filename-номер битым "32". Не
            # применяем коррекцию, если meta_n улетает далеко за пределы
            # уже известных позиций группы — настоящая коррекция (файлы
            # "1. Книга 1", "2. Книга 2", но book 3 — на самом деле том 4)
            # всего лишь продолжает известную последовательность на
            # небольшой шаг, а не перескакивает на позицию, вдесятеро
            # большую всего остального.
            _known_positions = [
                b.sort_key[1] for b in books
                if b.sort_key[0] == 0 and isinstance(b.sort_key[1], int) and b.sort_key[1] > 0
            ]
            _plausible_ceiling = (
                max(_known_positions) + len(_sn_file_books) if _known_positions else None
            )
            for book in _sn_file_books:
                meta_n = int(book.record.series_number.strip())
                if meta_n < 1900 and meta_n > 0 and meta_n != book.sort_key[1]:
                    if _plausible_ceiling is not None and meta_n > _plausible_ceiling:
                        continue
                    # Баг №109: потолок правдоподобия ловит только "СЛИШКОМ
                    # большое" число (баг №68 — битые "32"/"99" от сторонних
                    # инструментов) — но не ловит число, которое пусть и
                    # правдоподобно само по себе, уже ЗАНЯТО другим файлом
                    # группы с его собственной, независимо подтверждённой
                    # позицией. Реальный случай (Шарапов Валерий /
                    # "Контрразведка"): том 13 несёт битую метадату (<sequence
                    # number="12">, опечатка издателя), а позиция 12 уже
                    # занята другим, настоящим 12-м томом — оба сохраняли имя
                    # файла как более надёжный сигнал, коррекция здесь
                    # создала бы неразрешимую коллизию вместо продолжения
                    # последовательности (в отличие от бага №68, где
                    # скорректированная позиция ни с кем не конфликтовала).
                    if any(
                        other is not book and other.sort_key[0] == 0
                        and other.sort_key[1] == meta_n
                        for other in books
                    ):
                        continue
                    book.sort_key = (0, meta_n, 0, book.sort_key[3])
                    book.sort_source = 'series_number'
                    book.volume_label = str(meta_n)
                    book.order_ambiguous = False


    def _group_match_multipart_titles(self, ctx) -> None:
        """Группа компиляции, шаг 6: Сопоставление многосоставных заголовков с книгами группы."""
        _group_titles = ctx._group_titles
        _max_known_pos = ctx._max_known_pos
        books = ctx.books
        series = ctx.series
        # --- Сопоставление многосоставных заголовков с книгами группы ----------
        # Внешние компиляции (e.g. «Спартанец. Великий царь. Удар в сердце»)
        # не имеют <sequence number> и «Том N» — только заголовки разделов.
        # Сопоставляем части многосоставного file_title с file_title других книг
        # в группе: если ≥2 совпадений → задаём series_number диапазоном позиций.
        _pos_to_title: Dict[int, str] = {}
        for b in books:
            if b.sort_key[0] == 0 and b.sort_key[1] > 0 and not b.order_ambiguous:
                t = (b.record.file_title or '').strip()
                if t:
                    _pos_to_title[b.sort_key[1]] = t.lower().replace('ё', 'е')
        if _pos_to_title:
            for book in books:
                if self._RANGE_NUM_RE.match(book.volume_label or ''):
                    continue  # уже распознана как предкомпиляция
                # Пропускаем файлы с ведущим числом в стеме — это обычная книга с позицией,
                # а не внешняя компиляция. «4_Спартанец. Племя равных» — том 4, не сборник.
                _stem_chk = plain_stem(book.abs_path)
                if re.match(r'^\d', _stem_chk):
                    continue
                multi = (book.record.file_title or '').strip().lower().replace('ё', 'е')
                if not multi or len(re.findall(r'\.\s+[а-яёa-z]', multi, re.IGNORECASE)) < 1:
                    continue
                own_pos = book.sort_key[1] if book.sort_key[0] == 0 else None
                # Если заголовок этого файла совпадает с заголовком его собственной позиции
                # (т.е. все книги группы имеют одинаковый file_title) — это обычный том,
                # а не внешняя компиляция других книг.
                if own_pos and _pos_to_title.get(own_pos, '') == multi:
                    continue
                matched = sorted(
                    pos for pos, t in _pos_to_title.items()
                    if t and t in multi and pos != own_pos
                )
                if len(matched) < 2:
                    continue
                lo_m, hi_m = matched[0], matched[-1]
                # Требуем непрерывный диапазон: все позиции от lo до hi должны присутствовать
                # среди совпавших. «1 и 4» без 2 и 3 — не трилогия.
                if set(matched) != set(range(lo_m, hi_m + 1)):
                    continue
                book.record.series_number = f'{lo_m}-{hi_m}'
                lo2, hi2 = self._precompiled_range(book, series, _group_titles, _max_known_pos)
                if hi2 > lo2:
                    book.sort_key = (0, lo2, 0, 0)
                    book.volume_label = f'{lo2}-{hi2}'
                    book.sort_source = 'filename_range'
                    book.order_ambiguous = False


    # «Том 3», «Том 1 и Том 2», «Том 1-2», «Том 1, Том 2», «( Том 1 и 2 )», «[том 9]».
    _TITLE_TOM_RE = re.compile(
        r'(?<![А-ЯЁа-яё])том\s*(\d{1,3})(?!\d)'
        r'(?:\s*(?:[-–—,.]|\bи\b)\s*(?:том\s*)?(\d{1,3})(?!\d))?',
        re.IGNORECASE,
    )

    @classmethod
    def _title_tom_span(cls, book: CompilationBook) -> Optional[Tuple[int, int]]:
        """Тома из названия книги: «Том 3» → (3, 3), «Том 1 и Том 2» → (1, 2).
        None — «Том» нет или он встречается несколько раз отдельно."""
        title = book.record.file_title or plain_stem(book.abs_path)
        found = list(cls._TITLE_TOM_RE.finditer(title))
        if len(found) != 1:
            return None
        lo = int(found[0].group(1))
        hi = int(found[0].group(2)) if found[0].group(2) else lo
        if lo < 1 or hi < lo:
            return None
        return lo, hi

    def _group_renumber_by_title_toms(self, ctx) -> None:
        """Группа компиляции, шаг 6а: нумерация по томам из названий (баг №167).

        «01. Демоническая экспансия. Том 1 и Том 2» + «02. … Том 3» (sequence
        number="02"): префикс и метаданные считают ИЗДАННЫЕ КНИГИ, название —
        ТОМА. Правило внутреннего тома (№62, «12. Сфера Богов том 1») давало
        «2.3», фильтр ложных сборников (№142) сбрасывал «1-2» в «1» — итог
        «(Дилогия)», «1-2.3». Если тома в названиях ВСЕХ книг группы вместе
        дают ровный ряд без пропусков и наложений — нумеруем по томам. Нет
        «Тома» хотя бы у одной книги («Сфера Богов» — тома только у 12-й
        книги) или ряд не сходится — не трогаем.
        """
        books = ctx.books
        if len(books) < 2:
            return
        spans = []
        for b in books:
            span = self._title_tom_span(b)
            if span is None:
                return
            spans.append((span, b))
        spans.sort(key=lambda s: s[0])
        for (prev, _), (cur, _) in zip(spans, spans[1:]):
            if cur[0] != prev[1] + 1:
                return
        if all(b.sort_key[0] == 0 and b.sort_key[1] == lo and b.sort_key[2] == 0
               and (b.volume_label or '') == (f'{lo}-{hi}' if hi > lo else str(lo))
               for (lo, hi), b in spans):
            return
        self._log(f"  ℹ «{ctx.series}»: нумерация по томам из названий "
                  f"({', '.join(f'{lo}-{hi}' if hi > lo else str(lo) for (lo, hi), _ in spans)})")
        for (lo, hi), b in spans:
            b.sort_key = (0, lo, 0, 0)
            b.volume_label = f'{lo}-{hi}' if hi > lo else str(lo)
            b.sort_source = 'title_tom'
            b.order_ambiguous = False
            b.record.series_number = b.volume_label

    WHOLE_EDITION_MIN_SHARE = 0.95  # цельное издание ≥ 95% текста своих томов — оно полное

    def _group_whole_edition_vs_toms(self, ctx) -> None:
        """Группа компиляции, шаг 6б: книга серии и цельным изданием, и томами.

        Реальный случай (Акунин, «Приключения магистра», 2026-11-25): №2
        «Внеклассное чтение» + «Внеклассное чтение. Том 1» + «… Том 2», №3
        «Ф. М.» + «Ф. М. Том 1» + «… Том 2» (номер книги — из метаданных).

        1. «Том 2» второй книги получал позицию «2», а не «2.2»: номер тома
           совпал с номером книги, и правило внутреннего тома (№62) приняло
           «Том 2» за саму книгу — он вставал ПЕРЕД «Томом 1» (2.1), а цельное
           издание с тем же ключом уходило в дубли. Если на позиции уже есть
           внутренние тома этой книги, «Том N» с N = позиции — тоже том.
        2. Цельное «Ф. М.» (3) и его тома (3.1, 3.2) шли в сборник все трое —
           текст дважды. Сравнение изданий на одной позиции (№60, «Шапка
           Мономаха») видит только одинаковые ключи. Остаётся то, где больше
           текста: цельное издание — если в нём не меньше 95% текста томов
           (тома повторяют аннотацию и заголовки), иначе тома.

        Только если тома позиции вместе дают полный ряд 1..K (K ≥ 2). Иначе
        это не тома одной книги, а: книги «Том N» = позиция N рядом с другим
        изданием, сдвинутым на один (Розальев, «Вертел я ваши кланы!»: «02.
        … Том 3» — «Том 2» не должен стать 2.2); части, разошедшиеся по двум
        позициям серии (Вязовский, «Шапка Мономаха. Часть I» — 4, «Часть
        II» — 5); одинокий «Падение сурка. Том 2» (Абрамов) — проверка на
        Test2 2026-11-25.
        """
        books = ctx.books

        def _base(b: CompilationBook) -> str:
            # «Ф. М.» и «Ф. М. Том 1»: срезка «. Том 1» забирает и точку.
            raw = b.record.file_title or plain_stem(b.abs_path)
            return _norm_key(self._strip_title_part_suffix(self._strip_title_noise(raw)).rstrip(' .,;:'))

        toms: Dict[Tuple[int, str], List[CompilationBook]] = {}
        for b in books:
            if b.sort_source == 'series_number_inner_tom' and b.sort_key[2]:
                toms.setdefault((b.sort_key[1], _base(b)), []).append(b)
        if not toms:
            return

        wholes: Dict[Tuple[int, str], List[CompilationBook]] = {}
        tom_equal_pos: Dict[Tuple[int, str], List[CompilationBook]] = {}
        for b in books:
            if b.sort_key[0] != 0 or b.sort_key[2] or b.sort_key[3]:
                continue
            key = (b.sort_key[1], _base(b))
            if key not in toms:
                continue
            span = self._title_tom_span(b)
            if span is not None and span[0] == span[1] == b.sort_key[1]:
                tom_equal_pos.setdefault(key, []).append(b)
            elif span is None:
                wholes.setdefault(key, []).append(b)

        complete = set()
        for key, tom_books in toms.items():
            extra = tom_equal_pos.get(key, [])
            nums = sorted([b.sort_key[2] for b in tom_books] + [key[0]] * len(extra))
            if len(nums) < 2 or nums != list(range(1, len(nums) + 1)):
                continue
            complete.add(key)
            for b in extra:
                b.sort_key = (0, key[0], key[0], 0)
                b.volume_label = f'{key[0]}.{key[0]}'
                b.sort_source = 'series_number_inner_tom'
                tom_books.append(b)

        for key, whole_books in wholes.items():
            if key not in complete:
                continue
            tom_books = toms[key]
            toms_text = sum(self._text_volume(b.abs_path)[0] for b in tom_books)
            best = max(whole_books, key=lambda b: self._text_volume(b.abs_path)[0])
            if self._text_volume(best.abs_path)[0] >= self.WHOLE_EDITION_MIN_SHARE * toms_text:
                losers = [b for b in whole_books if b is not best] + tom_books
                kept = best.abs_path.name
            else:
                losers = whole_books
                kept = ', '.join(b.abs_path.name for b in tom_books)
            self._log(f"  ℹ «{ctx.series}» №{key[0]}: и цельное издание, и тома — оставлено {kept}")
            for b in losers:
                books.remove(b)
                ctx.duplicate_paths.append(b.abs_path)

    def _group_filter_precompiled(self, _emit, ctx) -> bool | None:
        """Группа компиляции, шаг 7: Фильтр 1: заранее скомпилированные файлы."""
        _group_titles = ctx._group_titles
        _max_known_pos = ctx._max_known_pos
        author = ctx.author
        books = ctx.books
        duplicate_paths = ctx.duplicate_paths
        series = ctx.series
        # --- Фильтр 1: обработка заранее скомпилированных файлов ----------
        # Признак: stem/title содержит сервисное слово (Трилогия …) или
        # series_number — диапазон вида "1-3".
        #
        # Три состояния:
        #   1. АКТУАЛЬНА (best_count >= regular_count): компиляция уже
        #      сделана — сохраняем предкомпиляцию, отдельные тома на удаление.
        #   2. ЧАСТИЧНО УСТАРЕЛА (best_count < regular_count, но предкомпиляция
        #      содержит тома которых нет отдельно, например том 1): включаем
        #      предкомпиляцию как источник + добавляем недостающие тома.
        #      Тома, уже покрытые предкомпиляцией, помечаем на удаление.
        #   3. ПОЛНОСТЬЮ УСТАРЕЛА (все тома предкомпиляции есть и по отдельности):
        #      удаляем предкомпиляцию, компилируем из отдельных томов.
        precompiled: List[Tuple[CompilationBook, int, int]] = []  # (book, lo, hi)
        regular_books: List[CompilationBook] = []
        for book in books:
            # Сначала проверяем inner_precompilation (EBLO-скомпилированная подсерия
            # «ч. N в K книгах»). _precompiled_range не знает этот паттерн,
            # поэтому обрабатываем до его вызова.
            if book.sort_source == 'inner_precompilation':
                _rng_m = re.match(r'^(\d+)-(\d+)$', book.volume_label or '')
                if _rng_m:
                    lo, hi = int(_rng_m.group(1)), int(_rng_m.group(2))
                    # sort_source оставляем 'inner_precompilation' — _best_is_inner
                    # проверяет именно его, чтобы не путать с обычными предкомпиляциями.
                    book.order_ambiguous = False
                    precompiled.append((book, lo, hi))
                    continue
            lo, hi = self._precompiled_range(book, series, _group_titles, _max_known_pos)
            if hi > lo and self._range_not_backed_by_text(book, lo, hi, books):
                # Баг №142: диапазон N-M по имени/названию, а ни одна книга
                # группы на позициях N..M в этом файле не содержится — это не
                # сборник этих томов («1. Том 1 и 2» рядом с «2. Том 3»,
                # «Ark. Том 10 — Главы 1-9», «Книга 1 (Том 1-3)»…). Обычная
                # книга на своей позиции.
                # Позиция — из префикса имени файла («6. Кузнец. Том VII - VIII»
                # → 6): series_number к этому шагу уже мог быть переписан
                # диапазоном («7-8», «1-2» по «Дилогии»).
                _pos_m = (re.match(r'^\s*(\d{1,3})(?=[.\s_-])', plain_stem(book.abs_path))
                          or re.match(r'^\s*(\d+)', book.record.series_number or ''))
                pos = int(_pos_m.group(1)) if _pos_m else (book.sort_key[1] or lo)
                self._log(
                    f"  ℹ {book.abs_path.name}: диапазон {lo}-{hi} не подтверждён текстом "
                    f"книг на этих позициях — обычная книга, позиция {pos}"
                )
                book.sort_key = ((0, pos) + tuple(book.sort_key[2:])
                                 if book.sort_key[1] == pos else (0, pos, 0, 0))
                book.volume_label = str(pos)
                if book.sort_source == 'filename_range':
                    book.sort_source = 'series_number'
                hi = lo
            if hi > lo:
                # Обновляем sort_key и volume_label по реальному диапазону файла.
                # Без этого "1-2. Название.fb2" получает sk=(0,2,0) vl='2' вместо
                # sk=(0,1,0) vl='1-2', и _split_into_consecutive_runs считает
                # что "1-2" и "3-4" не идут подряд (lo=4 ≠ hi=2+1).
                # Для подсерий без числа в корне (parent_num=0) отдельные книги
                # используют (0, 0, sub_ordinal, 0). Ставим предкомпиляцию в ту же
                # плоскость, иначе она сортируется после всех (0 < lo).
                _pre_series_root = series.split('\\')[0].strip() if '\\' in series else ''
                _pre_root_has_num = bool(re.search(r'\d+\s*$', _pre_series_root))
                if '\\' in series and not _pre_root_has_num:
                    book.sort_key = (0, 0, lo, 0)
                else:
                    book.sort_key = (0, lo, 0, 0)
                book.volume_label = f'{lo}-{hi}'
                book.sort_source = 'filename_range'
                book.order_ambiguous = False
                precompiled.append((book, lo, hi))
            else:
                regular_books.append(book)

        if precompiled:
            regular_count = len(regular_books)
            # Берём предкомпиляцию с максимальным охватом (при равенстве — лучше размеченную)
            best_pre, best_lo, best_hi = _best_precompiled(precompiled)

            # Защита от урезанных изданий: широкий диапазон сам по себе не
            # значит "больше контента" — более старая/сокращённая редакция
            # может номинально покрывать томы 1-5, но реально содержать
            # меньше текста, чем более новые переиздания по частям.
            # Пример (реальный): "Странник. Пенталогия" (2010, ~4.3 МБ,
            # тома 1-5) выигрывала у "Странник 1-3" (2021) + "Академик
            # (Странник 4-5)" (2022) — вместе ~7.5 МБ, почти вдвое больше —
            # хотя выбиралась как "лучшая" только по ширине диапазона.
            # Если другие предкомпиляции ТОЧНО (без пропусков/наложений)
            # замощают тот же диапазон и суммарно заметно крупнее —
            # считаем best_pre подозрительно неполным и заменяем его.
            _others = [e for e in precompiled if e[0] is not best_pre]
            _tiling = sorted(_others, key=lambda t: t[1])
            _is_exact_tiling = (
                bool(_tiling)
                and _tiling[0][1] == best_lo
                and _tiling[-1][2] == best_hi
                and all(_tiling[i][2] + 1 == _tiling[i + 1][1] for i in range(len(_tiling) - 1))
            )
            if _is_exact_tiling:
                def _sz(b: 'CompilationBook') -> int:
                    # Сравниваем длину распакованного содержимого, а не
                    # байты на диске: сжатый .fb2.zip (см. функцию "Сжать"
                    # в Library) на диске меньше несжатого .fb2 с тем же
                    # или даже большим реальным содержимым — сравнение
                    # .stat().st_size ложно посчитало бы сжатый файл
                    # урезанным изданием.
                    try:
                        return len(read_fb2_bytes(b.abs_path))
                    except OSError:
                        return 0
                _best_size = _sz(best_pre)
                _tiling_size = sum(_sz(e[0]) for e in _tiling)
                if _best_size < _tiling_size * 0.7:
                    self._log(
                        f"  ⚠ {best_pre.abs_path.name} покрывает {best_lo}-{best_hi} шире всех, "
                        f"но заметно меньше по размеру суммы {[e[0].abs_path.name for e in _tiling]} "
                        f"({_best_size // 1024} КБ vs {_tiling_size // 1024} КБ) — вероятно, урезанное "
                        f"издание. Предпочитаем более полные части."
                    )
                    duplicate_paths.append(best_pre.abs_path)
                    precompiled = _others
                    best_pre, best_lo, best_hi = _best_precompiled(precompiled)

            best_count = best_hi - best_lo + 1

            # Фаза 1: дедуплицировать контент-дубли (файлы с одинаковым диапазоном).
            # Для каждой группы (lo,hi): оставляем best_pre если он в группе, иначе первый.
            # Остальные → duplicate_paths. Это предотвращает взаимное покрытие:
            # Орёл: [1-2 Саймон] + [1-2 Скэрроу.] → Скэрроу. → дубль, Саймон остаётся.
            # Кожевников: [1-3 Олег] + [1-3 "."] → обе разные → одна остаётся.
            _by_range: dict = {}
            for entry in precompiled:
                b, lo, hi = entry
                _by_range.setdefault((lo, hi), []).append(entry)
            precompiled_unique: List[Tuple] = []
            for rng, entries in _by_range.items():
                if len(entries) == 1:
                    precompiled_unique.append(entries[0])
                    continue
                # Среди нескольких файлов с одинаковым диапазоном:
                # сохраняем best_pre (если в группе) или лучше размеченный
                winner = next((e for e in entries if e[0] is best_pre), None) or _best_precompiled(entries)
                precompiled_unique.append(winner)
                for e in entries:
                    if e is not winner:
                        duplicate_paths.append(e[0].abs_path)
            precompiled = precompiled_unique

            # Фаза 2: range coverage — проверяем только файлы с разными диапазонами.
            # Прочие предкомпиляции — на удаление ТОЛЬКО если их диапазон полностью
            # покрыт хотя бы одной другой (best или иной).
            other_precompiled: List[Tuple] = []
            for entry in precompiled:
                book, lo, hi = entry
                if book is best_pre:
                    continue
                # Arc-point pre-compilations (lo==hi) не дедуплицируем друг против друга:
                # два файла с одинаковым arc-position могут покрывать РАЗНЫЙ внутренний
                # контент (например, Брия 1 кн.1-2 и Брия 1 кн.3-4 оба имеют arc-pos 1).
                # Для подсерий (is_subseries) нужна проверка series_number — иначе
                # «Дилогия арк 3» (lo=1,hi=2) ошибочно покроется «Тетралогией арк 2»
                # (lo=1,hi=4), хотя это разные арки одной родительской серии.
                _is_arc_point = (lo == hi)
                _book_sn = (book.record.series_number or '').strip()
                _is_subseries_bucket = '\\' in series
                covered_by_any = (not _is_arc_point) and any(
                    (o_lo <= lo and hi <= o_hi)
                    and (not _is_subseries_bucket
                         or (o_book.record.series_number or '').strip() == _book_sn)
                    for (o_book, o_lo, o_hi) in precompiled
                    if o_book is not book
                )
                if covered_by_any:
                    duplicate_paths.append(book.abs_path)
                else:
                    # Не полностью покрыт ни одной другой предкомпиляцией → источник
                    other_precompiled.append(entry)

            # АКТУАЛЬНА только если ВСЕ обычные тома входят в диапазон предкомпиляции
            # И нет других непокрытых предкомпиляций (other_precompiled пуст).
            # Пример: предкомпиляция 1-3 + обычный том 4 → НЕ актуальна (том 4 не покрыт).
            # Пример: предкомпиляция 1-2 + предкомпиляция 3-4 → НЕ актуальна (нужно объединить).
            _best_is_inner = best_pre.sort_source == 'inner_precompilation'
            _inner_arc_pos = best_pre.sort_key[1] if _best_is_inner else None

            def _vol_num_for_check(b: 'CompilationBook') -> Optional[int]:
                if b.sort_key and b.sort_key[0] == 0:
                    if _best_is_inner:
                        # Внутренняя предкомпиляция: сравниваем по sk[2] (подпозиция),
                        # только если книга находится в той же arc-позиции.
                        if b.sort_key[1] == _inner_arc_pos and b.sort_key[2] != 0:
                            return b.sort_key[2]
                        return None
                    # Для подсерий без числа в корне позиция хранится в sort_key[2]
                    return b.sort_key[2] if b.sort_key[1] == 0 else b.sort_key[1]
                return None

            # Книга без номера, чей текст уже есть в лучшей предкомпиляции, — её
            # копия (docs/series-duplicates.md: «Тор. Темный» рядом с «Принц Тор
            # (Тетралогия)», где «Темный» — том 2): дубль. Без номера она не
            # «покрыта» диапазоном, и группа не собиралась — копия лежала рядом
            # навсегда. Книги без номера, которых в сборнике нет, остаются
            # рядом (решение пользователя 2026-10-27). Страховка
            # _verify_duplicate_paths перед удалением проверяет текст ещё раз.
            # У книги без номера дубль доказывает только текст, поэтому порог
            # выше, чем у тома с номером, и книга не больше сборника: сервер
            # 2026-10-28 — «Перешагнуть пропасть. 1-13 (компиляция)» (весь цикл)
            # на 68% совпала с «(т. 4-6)», а оставшиеся 32% — целые тома; Test2 —
            # «Цикл „Эпоха перемен“» на 64% в «Трилогии». Настоящие копии на
            # Test2 — 93–100%.
            _pre_text = None
            for book in list(regular_books):
                if _vol_num_for_check(book) is not None or not long_path(book.abs_path).exists():
                    continue
                if _pre_text is None:
                    _pre_text = self._text_shingles(best_pre.abs_path)
                own, pre = self._shingle_sets(self._text_shingles(book.abs_path), _pre_text)
                share = self._shingle_share(own, [pre])
                # Больше сборника — копия, только если совпадает почти целиком
                # (Test2: «Конюшевский. Попытка возврата» — 100%, лишние 0,1% —
                # служебный текст в начале).
                if pre and share >= self._UNNUMBERED_MIN_COVERAGE and (len(own) <= len(pre) or share >= 0.98):
                    self._log(f"  ↺ {book.abs_path.name}: без номера, текст есть в "
                              f"{best_pre.abs_path.name} на {share:.0%} — дубль")
                    regular_books.remove(book)
                    duplicate_paths.append(book.abs_path)

            # Книги без номера, которых в сборнике нет, в решении «актуальна ли
            # предкомпиляция» не участвуют: они остаются рядом, ничего не
            # удаляется и не пересобирается из-за них. Раньше одна такая книга
            # (рассказ, спутник серии) срывала всю группу — и покрытые тома с
            # номерами, и копии оставались лежать рядом с компиляцией.
            _numbered = [r for r in regular_books if _vol_num_for_check(r) is not None]
            _set_aside = [r for r in regular_books if _vol_num_for_check(r) is None]
            all_covered = (
                not other_precompiled and
                (all(best_lo <= _vol_num_for_check(r) <= best_hi for r in _numbered)
                 if _numbered else bool(duplicate_paths) or not regular_books)
            )

            if all_covered:
                # 1. АКТУАЛЬНА — компиляция уже сделана, новая не нужна.
                # Отдельные тома, уже покрытые компиляцией, — на удаление.
                for book in _numbered:
                    duplicate_paths.append(book.abs_path)
                for book in _set_aside:
                    self._log(f"  · {book.abs_path.name}: без номера, в сборнике нет — остаётся рядом")
                if duplicate_paths:
                    # Есть что удалить — сообщаем через cleanup_only группу
                    _emit(CompilationGroup(
                        author=author,
                        series=series,
                        books=[],
                        order_determined=True,
                        volume_range=f'{best_lo}-{best_hi}' if best_lo != best_hi else str(best_lo),
                        duplicate_paths=duplicate_paths,
                        kept_paths=[best_pre.abs_path],
                        cleanup_only=True,
                    ))
                return True
            else:
                # Определяем, какие тома предкомпиляции присутствуют отдельно
                def _vol_num(b: CompilationBook) -> Optional[int]:
                    """Номер тома из sort_key если источник надёжен."""
                    if b.sort_key and b.sort_key[0] == 0:
                        if _best_is_inner:
                            if b.sort_key[1] == _inner_arc_pos and b.sort_key[2] != 0:
                                return b.sort_key[2]
                            return None
                        # Для подсерий без числа в корне позиция в sort_key[2]
                        return b.sort_key[2] if b.sort_key[1] == 0 else b.sort_key[1]
                    return None

                # Если regular_books пуст — нечем покрывать тома по отдельности.
                # all(...) при пустом range даёт vacuous True — это неверно:
                # «0 книг покрывают 4 тома» не означает «покрыты».
                pre_covered_individually = bool(regular_books) and all(
                    any(_vol_num(r) == v for r in regular_books)
                    for v in range(best_lo, best_hi + 1)
                )

                if pre_covered_individually:
                    # 3. ПОЛНОСТЬЮ УСТАРЕЛА — все её тома есть по отдельности
                    duplicate_paths.append(best_pre.abs_path)
                    books = regular_books
                else:
                    # 2. ЧАСТИЧНО УСТАРЕЛА
                    covered_individually = [
                        r for r in regular_books
                        if (n := _vol_num(r)) is not None and best_lo <= n <= best_hi
                    ]
                    remaining = [r for r in regular_books if r not in covered_individually]

                    # Проверяем: продолжают ли оставшиеся книги диапазон предкомпиляции?
                    # Пример: предкомп [1-4] + книги [5,6,7] → консекутивны (5 = 4+1)
                    #          → компилируем вместе → один файл 1-7
                    # Пример: предкомп [1-3] + книга [7] → НЕ консекутивны
                    #          → cleanup_only (удаляем покрытые) + книга [7] standalone
                    remaining_known_positions = [
                        n for r in remaining if (n := _vol_num(r)) is not None
                    ]
                    remaining_has_unknown = any(_vol_num(r) is None for r in remaining)
                    remaining_extends_pre = (
                        remaining_known_positions and
                        min(remaining_known_positions) == best_hi + 1
                    )

                    if covered_individually and not remaining_extends_pre and not remaining_has_unknown and not other_precompiled:
                        # Оставшиеся книги не продолжают предкомпиляцию и нет книг
                        # с неизвестной позицией → cleanup_only: предкомп остаётся,
                        # покрытые тома — на удаление; оставшиеся обрабатываются отдельно.
                        cov_dup_paths = list(duplicate_paths) + [r.abs_path for r in covered_individually]
                        _emit(CompilationGroup(
                            author=author, series=series, books=[],
                            order_determined=True,
                            volume_range=(
                                f'{best_lo}-{best_hi}' if best_lo != best_hi else str(best_lo)
                            ),
                            duplicate_paths=cov_dup_paths,
                            kept_paths=[best_pre.abs_path],
                            cleanup_only=True,
                        ))
                        duplicate_paths = []
                        books = remaining
                    else:
                        # Оставшиеся книги продолжают серию (или есть книги без номера)
                        # → включаем предкомпиляцию как источник, компилируем вместе.
                        for r in covered_individually:
                            duplicate_paths.append(r.abs_path)
                        books = [best_pre] + remaining

                # Добавляем прочие предкомпиляции с непересекающимися диапазонами
                # как дополнительные источники (они уже НЕ в duplicate_paths).
                for other_book, other_lo, other_hi in other_precompiled:
                    # Проверяем: все тома этой предкомпиляции уже есть отдельно?
                    other_fully_individual = bool(regular_books) and all(
                        any(_vol_num(r) == v for r in regular_books)
                        for v in range(other_lo, other_hi + 1)
                    )
                    if other_fully_individual:
                        duplicate_paths.append(other_book.abs_path)
                    else:
                        books.append(other_book)
                        # Индивидуальные книги в диапазоне [other_lo..other_hi]
                        # дублируют контент предкомпиляции → помечаем к удалению.
                        # Пример: «Щегол 6-11» + individual 6,7,8,9,10 →
                        # individual 6-10 в дубли (книга 11 есть только в предкомп.).
                        _cov = [r for r in list(books)
                                if r is not other_book
                                and (n := _vol_num(r)) is not None
                                and other_lo <= n <= other_hi]
                        for r in _cov:
                            duplicate_paths.append(r.abs_path)
                            try:
                                books.remove(r)
                            except ValueError:
                                pass
        else:
            books = regular_books
        ctx.books = books
        ctx.duplicate_paths = duplicate_paths


    def _group_filter_dominant_folder(self, ctx) -> None:
        """Группа компиляции, шаг 8: Фильтр 1.5: приоритет доминирующей папки."""
        books = ctx.books
        duplicate_paths = ctx.duplicate_paths
        # --- Фильтр 1.5: приоритет доминирующей папки --------------------
        # Если большинство томов группы сосредоточено в одной папке,
        # файлы из неё получают приоритет: дубли тех же томов из других
        # папок помечаются к удалению. Тома, которых нет в доминирующей
        # папке, берутся из других папок как обычно.
        _eff_vol = self._book_eff_pos

        if books:
            # Считаем сколько уникальных позиций томов покрывает каждая папка
            folder_vol_sets: Dict[str, set] = {}
            for b in books:
                folder = str(b.abs_path.parent)
                folder_vol_sets.setdefault(folder, set())
                rng_m = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', b.volume_label or '')
                if rng_m:
                    # Предкомпиляция — добавляем весь диапазон, не только lo
                    lo_r, hi_r = int(rng_m.group(1)), int(rng_m.group(2))
                    folder_vol_sets[folder].update(range(lo_r, hi_r + 1))
                else:
                    ev = _eff_vol(b)
                    if ev:
                        folder_vol_sets[folder].add(ev)
            # Считаем также число файлов в каждой папке (тайбрейкер при равных томах)
            folder_file_counts: Dict[str, int] = {}
            for b in books:
                folder_file_counts[str(b.abs_path.parent)] = \
                    folder_file_counts.get(str(b.abs_path.parent), 0) + 1
            if len(folder_vol_sets) > 1:
                dominant_folder = max(
                    folder_vol_sets,
                    key=lambda f: (len(folder_vol_sets[f]), folder_file_counts.get(f, 0))
                )
                dominant_vols = folder_vol_sets[dominant_folder]
                if dominant_vols:
                    # Баг №109: совпадение номера позиции между доминирующей
                    # папкой и ДРУГОЙ папкой не обязательно означает, что это
                    # одна и та же книга — если "другая папка" на деле
                    # независимая подсерия того же автора внутри общего
                    # организационного корня (напр. "Мир Вальдиры\Кроу" рядом
                    # с доминирующей "Мир Вальдиры\Герой крайних рубежей"),
                    # совпадение позиции случайно. Реальный случай: "Мир
                    # Вальдиры\Цикл Люца\1. Маньяк отмели..." удалялся как
                    # "дубликат" ГКР-1, хотя это совершенно другая книга.
                    # Прежде чем считать это дублем, требуем хотя бы одно общее
                    # значимое слово (≥4 символа, без ведущего номера) со
                    # stem книги(-гами) доминирующей папки на той же позиции —
                    # иначе не удаляем, оставляем обе.
                    def _significant_words(b: 'CompilationBook') -> set:
                        s = re.sub(r'^\d+\s*[.\-–—_]\s*', '', plain_stem(b.abs_path))
                        return {w.lower() for w in re.split(r'\W+', s) if len(w) >= 4}

                    dominant_books_by_vol: Dict[int, List['CompilationBook']] = {}
                    for db in books:
                        if str(db.abs_path.parent) != dominant_folder:
                            continue
                        rng_dm = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', db.volume_label or '')
                        if rng_dm:
                            for v in range(int(rng_dm.group(1)), int(rng_dm.group(2)) + 1):
                                dominant_books_by_vol.setdefault(v, []).append(db)
                        else:
                            dv = _eff_vol(db)
                            if dv:
                                dominant_books_by_vol.setdefault(dv, []).append(db)

                    new_books = []
                    for b in books:
                        folder = str(b.abs_path.parent)
                        vol = _eff_vol(b) or None
                        # Предкомпиляция с диапазоном N-M, у которой hi > max(dominant_vols):
                        # содержит уникальный контент за пределами доминирующей папки.
                        rng_pre = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', b.volume_label or '')
                        has_unique = rng_pre and any(
                            v not in dominant_vols
                            for v in range(int(rng_pre.group(1)), int(rng_pre.group(2)) + 1)
                        )
                        is_dup = folder != dominant_folder and vol and vol in dominant_vols and not has_unique
                        if is_dup:
                            peers = dominant_books_by_vol.get(vol, [])
                            shares_words = any(
                                _significant_words(b) & _significant_words(p) for p in peers
                            )
                            if not shares_words:
                                is_dup = False
                        if is_dup:
                            duplicate_paths.append(b.abs_path)
                        else:
                            new_books.append(b)
                    books = new_books
        ctx.books = books


    # Пометка новой редакции в имени файла: «(новая редакция)», «(иная
    # редакция)», «новая версия», «Ребилд»… (баг №156).
    _EDITION_MARK_RE = re.compile(
        r'\(\s*[^()]*?(?:нов|ин|втор|треть|переработанн|исправленн|авторск|полн)\w*\s+'
        r'(?:редакц|верси)\w*[^()]*\)'
        r'|\b(?:нов|ин|втор|переработанн|исправленн)\w*\s+(?:редакц|верси)\w*'
        r'|\b(?:ребилд|rebuild|ремастер|remaster)\b',
        re.IGNORECASE,
    )

    @classmethod
    def _edition_title_key(cls, stem: str) -> str:
        """Название из имени файла без номера-префикса и пометки редакции."""
        s = re.sub(r'^\s*\d{1,4}\s*[.\-–—_)]*\s*', '', stem)
        s = cls._EDITION_MARK_RE.sub(' ', s).lower().replace('ё', 'е')
        return ' '.join(re.findall(r'[^\W_]+', s))

    def _group_prefer_new_edition(self, ctx) -> None:
        """Группа компиляции, шаг 8.5: две редакции одной книги на одной позиции.

        Баг №156 (аудит LitRPG, решение пользователя): «1. Новая жизнь (новая
        версия)» и «1. Новая жизнь» — в сборник идёт помеченная как новая
        редакция, старая исключается: остаётся на месте отдельным файлом, не
        удаляется (даже если её текст почти целиком есть в новой). Только при
        том же названии без пометки и той же позиции — «Игра богов (версия
        2.0)» под своим номером не трогается.
        """
        by_pos: Dict[tuple, List[CompilationBook]] = {}
        for b in ctx.books:
            if b.sort_key[0] == 0:
                by_pos.setdefault(tuple(b.sort_key), []).append(b)
        old_editions = []
        for same in by_pos.values():
            if len(same) < 2:
                continue
            marked = [b for b in same if self._EDITION_MARK_RE.search(plain_stem(b.abs_path))]
            if len(marked) != 1:
                continue
            key = self._edition_title_key(plain_stem(marked[0].abs_path))
            for b in same:
                if b is not marked[0] and key and self._edition_title_key(plain_stem(b.abs_path)) == key:
                    old_editions.append(b)
                    self._log(f"  ℹ {b.abs_path.name}: старая редакция «{marked[0].abs_path.name}» — "
                              "не компилируется, остаётся отдельным файлом")
        if not old_editions:
            return
        keep = self.__dict__.setdefault('_old_edition_paths', set())
        for b in old_editions:
            keep.add(b.abs_path)
            ctx.duplicate_paths.append(b.abs_path)
        ctx.books = [b for b in ctx.books if b not in old_editions]

    def _group_dedupe_by_title(self, ctx) -> None:
        """Группа компиляции, шаг 9: Фильтр 2: дедупликация по нормализованному названию."""
        books = ctx.books
        duplicate_paths = ctx.duplicate_paths
        series = ctx.series
        # --- Фильтр 2: дедупликация по title (нормализованному) ----------
        # Из дублей оставляем более позднюю редакцию (по году в имени файла),
        # при равенстве — первый по алфавиту путь (детерминированный выбор).
        def _title_dedup_order(b: CompilationBook):
            year_m = re.search(r'[-–\s](\d{4})\b', plain_stem(b.abs_path))
            year = int(year_m.group(1)) if year_m else 0
            # Предкомпиляция с бо́льшим диапазоном побеждает меньшую:
            # «1-16» должна выжить против «1-14» при одинаковом title_key.
            rng_m = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', b.volume_label or '')
            range_hi = int(rng_m.group(2)) if rng_m else 0
            return (-year, -range_hi, str(b.abs_path))

        seen_titles: Dict[str, CompilationBook] = {}
        for book in sorted(books, key=_title_dedup_order):
            # Если file_title совпадает с именем серии — он не несёт информации
            # о конкретном томе, используем stem файла как более информативный.
            raw_title = book.record.file_title or plain_stem(book.abs_path)
            if _norm_key(raw_title) == _norm_key(series):
                raw_title = plain_stem(book.abs_path)
            title_key = self._normalize_title_key(raw_title, series)
            # Для книг с известной позицией тома (level-0) добавляем позицию к ключу,
            # чтобы не дедуплицировать разные тома с одинаковым названием.
            # Пример: «Маршал 1-5» и «Маршал 6-9» оба имеют file_title="Маршал" —
            # без этой защиты они бы считались дублями.
            if book.sort_key[0] == 0:
                title_key = f"{title_key}\x00{book.sort_key[1]}"
            if title_key not in seen_titles:
                seen_titles[title_key] = book
            else:
                duplicate_paths.append(book.abs_path)
        books = list(seen_titles.values())
        ctx.books = books


    def _group_dedupe_by_position(self, ctx) -> None:
        """Группа компиляции, шаг 10: Фильтр 3: дедупликация по позиции тома."""
        books = ctx.books
        duplicate_paths = ctx.duplicate_paths
        # --- Фильтр 3: дедупликация по позиции тома ----------------------
        # Если после title-дедупликации остались книги с одинаковым sort_key
        # на уровнях 0 (series_number) или 1 (filename number), оставляем
        # первую по алфавиту, остальные помечаем как дубликаты.
        books = self._dedup_by_position(books, duplicate_paths)
        ctx.books = books


    def _group_dedupe_by_content(self, _emit, ctx) -> bool | None:
        """Группа компиляции, шаг 11: Фильтр 4: дедупликация по содержимому; сортировка."""
        author = ctx.author
        books = ctx.books
        duplicate_paths = ctx.duplicate_paths
        series = ctx.series
        # --- Фильтр 4: дедупликация по содержимому -----------------------
        # Если два файла начинаются с практически одинакового текста
        # (SequenceMatcher ratio ≥ 0.85 на первых 2000 символах), один
        # из них — незарегистрированная предкомпиляция или дубликат с
        # другим форматированием. Оставляем файл с более детальной позицией
        # в серии (ненулевой subseries-компонент), иначе — больший по размеру.
        books = self._dedup_by_content(books, duplicate_paths)

        if len(books) < 2:
            # Если после dedup остался один файл, но есть дубликаты — создаём cleanup_only.
            # Пример: два файла с одинаковым sort_key (01. vs 1.) — dedup оставляет один,
            # другой попадает в duplicate_paths, но без группы они не удаляются.
            if duplicate_paths and books:
                _emit(CompilationGroup(
                    author=author,
                    series=series,
                    books=[],
                    order_determined=True,
                    volume_range='',
                    duplicate_paths=duplicate_paths,
                    kept_paths=[books[0].abs_path],
                    cleanup_only=True,
                ))
            return True
        books_sorted, order_determined, alphabetical_order = self._sort_books(books)
        self._normalize_complete_inner_tom_runs(books_sorted)
        ctx.alphabetical_order = alphabetical_order
        ctx.books_sorted = books_sorted


    def _group_emit(self, _emit, _punct_norm, _single_slot_by_root, ctx) -> bool | None:
        """Группа компиляции, шаг 12: Порядок не определён / сборка и выдача группы."""
        alphabetical_order = ctx.alphabetical_order
        author = ctx.author
        books_sorted = ctx.books_sorted
        duplicate_paths = ctx.duplicate_paths
        series = ctx.series
        if alphabetical_order:
            # ВСЕ книги бакета имеют полностью неопределённый порядок
            # (order_ambiguous=True у каждой — нет ни номера тома, ни
            # даты, ничего) — единственный детерминированный порядок
            # был бы алфавитным по названию, что не отражает никакого
            # реального порядка чтения. Реальный случай (docs/
            # quality-roadmap.md, баг №47): Житинский Александр /
            # "Младший научный сотрудник Петр Верлухин" — 6 рассказов
            # без series_number вообще. По решению пользователя такие
            # группы НЕ компилируются вовсе — если это на самом деле
            # пронумерованная серия с нераспознанным номером (а не
            # сборник самостоятельных рассказов), молчаливая
            # компиляция в произвольном порядке была бы хуже, чем
            # оставить файлы как есть.
            return True
        else:
            # Разбиваем числовые и нечисловые книги независимо:
            #   • числовые (level-0) → непрерывные подгруппы, пропуски не допускаются
            #   • нечисловые (даты / unknown) → отдельная группа «компиляция романов»
            # Это предотвращает ложное смешение диапазона (например, sn=1 + sn=3 + дата
            # дало бы volume_range='1-3' → «Трилогия», хотя тома 1 и 3 не идут подряд).
            numeric = [b for b in books_sorted if b.sort_key[0] == 0]
            others  = [b for b in books_sorted if b.sort_key[0] != 0]

            # Эвристика «неопределённый = том 1»:
            # Если ровно один файл без номера тома (год/неизвестен),
            # а среди числовых нет тома 1 — считаем его первым томом.
            if (len(others) == 1
                    and numeric
                    and min(b.sort_key[1] for b in numeric if b.sort_key[0] == 0) >= 2):
                lone = others[0]
                lone.sort_key = (0, 1, 0, 0)
                lone.sort_source = 'assumed_first'
                lone.order_ambiguous = False
                lone.volume_label = '1'
                numeric = sorted(numeric + [lone], key=lambda b: b.sort_key)
                others = []

            first_group = True  # для назначения duplicate_paths только один раз

            # ── Числовые книги: непрерывные блоки ──────────────────────
            valid_runs = [r for r in self._split_into_consecutive_runs(numeric) if len(r) >= 2]
            lone_numeric = [b for r in self._split_into_consecutive_runs(numeric) if len(r) < 2 for b in r]

            # Мостим раны через позиции, ЗАКРЫТЫЕ гостевым однослотовым
            # под-циклом того же автора+корня (см. _single_slot_by_root
            # выше) — реальный случай (баг №37): "Отряд «Сигма»" 1-7 +
            # 9-17 физически рвались на два отдельных, formально
            # неполных куска только потому, что позицию 8 занимает
            # отдельно скомпилированная тетралогия "Такер Уэйн". Раны
            # НЕ мержим по книгам произвольно — соединяем только если
            # ВЕСЬ промежуток между ними целиком закрыт такой вставкой.
            _covered_here = _single_slot_by_root.get(
                (_norm_key(author), _punct_norm(series)), set(),
            )
            if _covered_here and len(valid_runs) > 1:
                def _run_lo(_r):
                    return min(b.sort_key[1] for b in _r)

                def _run_hi(_r):
                    return max(b.sort_key[1] for b in _r)

                _sorted_runs = sorted(valid_runs, key=_run_lo)
                _bridged = [_sorted_runs[0]]
                for _run in _sorted_runs[1:]:
                    _prev = _bridged[-1]
                    _gap = set(range(_run_hi(_prev) + 1, _run_lo(_run)))
                    if _gap and _gap <= _covered_here:
                        _bridged[-1] = _prev + _run
                    else:
                        _bridged.append(_run)
                valid_runs = _bridged

            # Серия считается завершённой только если это ЕДИНСТВЕННЫЙ ран в бакете
            # и нет одиночных томов за его пределами. Наличие ЛЮБЫХ других ранов —
            # признак того, что серия продолжается за пределами этого куска (даже если
            # сам кусок внутри непрерывен), иначе первый ран из разорванной пополам
            # серии (напр. 1-19 при существующих где-то ещё 27-28, 30-33) получает
            # суффикс «в N книгах», как будто это все книги серии, вместо «т. 1-N».
            _has_other_runs = len(valid_runs) > 1
            for run in valid_runs:
                # Детектируем паттерн N.M (том.часть): если ВСЕ книги в run
                # получили sort_source='dot_part', то volume_range = диапазон томов,
                # а part_count = общее число частей (файлов).
                all_dot_part = run and all(b.sort_source == 'dot_part' for b in run)
                # Именованная дуга-подсерия, компилируемая в СВОЮ ОТДЕЛЬНУЮ
                # группу (series содержит '\'): sort_key[1] — позиция в
                # РОДИТЕЛЬСКОЙ серии (нужна только для решения, куда
                # отнести книгу), а не внутри самой дуги — её честная
                # позиция лежит в sort_key[2]. Реальный случай (Калинин
                # Даниил / "Злая Русь. Князь Фёдор"): дуга занимает
                # позиции 6-8 родительской серии, но сама состоит ровно
                # из 3 книг — итоговое имя "(т. 6-8)" выглядит так, будто
                # пропущены тома 1-5 ЭТОЙ дуги, хотя их никогда не было.
                # По решению пользователя: раз компиляция выносит
                # подсерию в отдельную группу — диапазон должен отражать
                # позицию ВНУТРИ неё. Строим диапазон из sort_key[2],
                # НЕ трогая сам sort_key (он остаётся глобальным для
                # межгруппового учёта позиций/дедупа в find_groups()).
                _all_named_arc_own = ('\\' in series) and run and all(
                    getattr(b.record, 'series_source', '') == 'filename_named_arc'
                    and b.sort_key[2] != 0
                    for b in run
                )
                if all_dot_part:
                    toms = sorted({b.sort_key[1] for b in run})
                    run_range = f'{toms[0]}-{toms[-1]}' if len(toms) > 1 else str(toms[0])
                    run_part_count = len(run)
                elif _all_named_arc_own:
                    _locals = sorted({b.sort_key[2] for b in run})
                    run_range = (
                        f'{_locals[0]}-{_locals[-1]}' if len(_locals) > 1 else str(_locals[0])
                    ) if _locals == list(range(_locals[0], _locals[-1] + 1)) else ''
                    run_part_count = 0
                else:
                    run_range = self._compute_volume_range(run, covered=_covered_here)
                    run_part_count = 0
                _emit(CompilationGroup(
                    author=author,
                    series=series,
                    books=run,
                    order_determined=True,
                    volume_range=run_range,
                    duplicate_paths=duplicate_paths if first_group else [],
                    alphabetical_order=False,
                    part_count=run_part_count,
                    series_complete=not bool(lone_numeric) and not _has_other_runs,
                ))
                first_group = False

            # ── Нечисловые книги: компиляция по году / по названию ─────
            # Если нечисловых >= 2 — обычная группа
            # Если нечисловых < 2, но есть одиночные числовые книги — объединяем всё вместе.
            # ИСКЛЮЧЕНИЕ: precompiled книги (volume_label содержит диапазон "N-M") не
            # объединяем с нечисловыми — они уже содержат несколько томов и не являются
            # "одиночными" книгами в смысле серии.
            _RANGE_VL = re.compile(r'^\d+\s*[-–—]\s*\d+$')
            lone_regular = [b for b in lone_numeric if not _RANGE_VL.match(b.volume_label or '')]
            all_others = others
            if len(others) < 2 and lone_regular:
                # Объединяем одиночные обычные (не precompiled) + нечисловые,
                # НО только если lone_regular ровно один — иначе это несколько томов
                # с явными номерами и пробелом между ними (например, тома 7 и 9 без 8):
                # такие группы не компилируем.
                # Дополнительно: не объединяем, если ВСЕ "нечисловые" книги
                # полностью неопределены (order_ambiguous) — тот же принцип,
                # что и баг №47: без реального номера/позиции нет оснований
                # считать их частью той же серии, а не случайно попавшим в
                # ту же папку посторонним произведением. Реальный случай
                # (docs/quality-roadmap.md, баг №52): Гришанин Дмитрий /
                # "Безликие" — единственный пронумерованный том 1 сливался
                # с "Мах-недоучка.fb2" (другое произведение, без номера) в
                # одну группу компиляции только потому, что оба лежали в
                # одной папке.
                if (len(lone_regular) == 1
                        and others
                        and not all(b.order_ambiguous for b in others)):
                    all_others = sorted(lone_regular, key=lambda b: b.sort_key) + list(others)
                    lone_numeric = [b for b in lone_numeric if b not in lone_regular]

            if len(all_others) >= 2:
                # Не компилируем если ни одна книга не имеет реального номера тома
                # (sort_key[0] == 0). Год публикации и «не определён» — не основание
                # для компиляции: порядок чтения неизвестен.
                if not any(b.sort_key[0] == 0 for b in all_others):
                    return True
                all_oth_ambig = all(b.order_ambiguous for b in all_others)
                oth_sorted = sorted(all_others, key=lambda b: b.sort_key)
                _emit(CompilationGroup(
                    author=author,
                    series=series,
                    books=oth_sorted,
                    order_determined=not any(b.order_ambiguous for b in all_others),
                    volume_range='',
                    duplicate_paths=duplicate_paths if first_group else [],
                    alphabetical_order=all_oth_ambig,
                ))
                first_group = False

    def _normalize_complete_inner_tom_runs(self, books: List[CompilationBook]) -> None:
        """Убрать дробную метку тома («10.2», «12.1» — см. `_determine_sort_key`,
        source='series_number_inner_tom`) там, где найденные внутренние тома
        на самом деле образуют ПОЛНЫЙ, ничем не разорванный набор.

        Баг №62: "5. Бойня. том 1.fb2" + "6. Бойня. том 2.fb2" — оба тома
        физически лежат на СОСЕДНИХ внешних позициях (не делят одну и ту же
        позицию, в отличие от "12. Сфера Богов том 1.fb2" без пары) — это
        ПОЛНАЯ дилогия, её позиции должны остаться простыми "5"/"6", а не
        "5.1"/"6.2". Дробная метка — сигнал именно НЕПОЛНОТЫ (внутренний том
        найден, а его соседей с продолжающимся номером тома нет); как только
        находится непрерывный ряд 1..K на подряд идущих внешних позициях —
        это доказывает полноту, дробь снимается.
        """
        tagged = [b for b in books if b.sort_source == 'series_number_inner_tom']
        if not tagged:
            return

        def _base_title(b: CompilationBook) -> str:
            raw = b.record.file_title or plain_stem(b.abs_path)
            return _norm_key(self._strip_title_part_suffix(self._strip_title_noise(raw)))

        clusters: Dict[str, List[CompilationBook]] = {}
        for b in tagged:
            clusters.setdefault(_base_title(b), []).append(b)

        for members in clusters.values():
            members_sorted = sorted(members, key=lambda b: b.sort_key)
            inners = [b.sort_key[2] for b in members_sorted]
            outers = [b.sort_key[1] for b in members_sorted]
            # len==1 «завершённый ряд 1..1» тривиально истинен, но одинокий
            # том без единого найденного соседа ничего не доказывает — то
            # самое "Сфера Богов. Том 1" без пары должно остаться дробным.
            _inner_complete = (
                len(inners) >= 2
                and inners == list(range(1, len(inners) + 1))
            )
            _outer_consecutive = outers == list(range(outers[0], outers[0] + len(outers)))
            if _inner_complete and _outer_consecutive:
                for b in members_sorted:
                    # Полностью сбрасываем sort_key[2] обратно в 0 (не только
                    # отображаемую метку) — иначе has_subseries/_run_stats
                    # (которые опираются ровно на sort_key[2] != 0 как признак
                    # "это подсерия/дуга") ошибочно посчитали бы честную,
                    # завершённую дилогию "подсерией" и испортили бы словесную
                    # форму суффикса ("ч. N-M в K книгах" вместо обычного
                    # "т. N-M в K книгах").
                    b.sort_key = (b.sort_key[0], b.sort_key[1], 0, b.sort_key[3])
                    b.volume_label = str(b.sort_key[1])
                    b.sort_source = 'series_number'

    def _make_book(self, rec, work_dir: Path) -> CompilationBook:
        """Создать CompilationBook из BookRecord."""
        abs_path = work_dir / rec.file_path
        sort_key, sort_source, ambiguous, volume_label = self._determine_sort_key(rec, abs_path)
        return CompilationBook(
            record=rec,
            abs_path=abs_path,
            sort_key=sort_key,
            sort_source=sort_source,
            order_ambiguous=ambiguous,
            volume_label=volume_label,
        )

    # ------------------------------------------------------------------
    # Вспомогательные методы фильтрации
    # ------------------------------------------------------------------

    # Regex для диапазонного series_number вида "1-3", "1–7"
    _RANGE_NUM_RE = re.compile(r'^\d+\s*[-–—]\s*\d+$')

    # Ключевые слова, указывающие на номер тома внутри названия
    # Порядок важен: более специфичные — первыми
    _VOLUME_KEYWORDS_RE = re.compile(
        r'(?:свиток|том|книга|часть|выпуск|арка|цикл|эпизод|volume|book|part|vol\.?)'
        r'\s*[.:-]?\s*(\d{1,4})\b',
        re.IGNORECASE | re.UNICODE,
    )

    # Римские цифры после ключевых слов тома: «Том I», «Том II», «Vol. IV» и т.п.
    _VOLUME_ROMAN_RE = re.compile(
        r'(?:свиток|том|книга|часть|выпуск|арка|цикл|эпизод|volume|book|part|vol\.?)'
        r'\s*[.:-]?\s*(M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))\b',
        re.IGNORECASE | re.UNICODE,
    )

    # Баг №116: «Том V-VI», «Том VII — VIII» — один файл, содержащий сразу
    # НЕСКОЛЬКО томов (двойное/тройное издание). Без этого паттерна
    # _VOLUME_ROMAN_RE выше захватывает только ПЕРВУЮ римскую цифру («V»),
    # молча теряя «-VI» — в volume_label/группе-диапазоне вторая половина
    # исчезает бесследно. Тот же набор ключевых слов + дефис/тире + вторая
    # римская цифра.
    _VOLUME_ROMAN_RANGE_RE = re.compile(
        r'(?:свиток|том|книга|часть|выпуск|арка|цикл|эпизод|volume|book|part|vol\.?)'
        r'\s*[.:-]?\s*(M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))'
        r'\s*[-–—]\s*(M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))\b',
        re.IGNORECASE | re.UNICODE,
    )

    # Паттерн N.M в начале stem или после разделителя — том.часть (например «1.2_Название»)
    _DOT_PART_RE = re.compile(
        r'(?:^|[\s_\-])([1-9]\d{0,1})\.([1-9]\d{0,1})(?:[\s_\-.]|$)',
        re.UNICODE,
    )

    # Паттерн «Том N. Часть M» / «Vol N. Part M» — два файла одного тома.
    # Группы: (1) номер тома (арабский или римский), (2) номер части (арабский).
    _VOLUME_PART_RE = re.compile(
        r'(?:том|volume|vol\.?)\s*[.:-]?\s*'
        r'(M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})|\d{1,4})'
        r'\s*[.,;]?\s*'
        r'(?:часть|part|ч\.?)\s*[.:-]?\s*(\d{1,4})\b',
        re.IGNORECASE | re.UNICODE,
    )

    _PREFIX_NUM_PART_RE = re.compile(r'^\s*(\d{1,3})\s*[._-]\s*(\d{1,2})(?:-?я)?\s+часть\b', re.IGNORECASE)

    _roman_to_int = staticmethod(roman_to_int)

    @classmethod
    def _extract_volume_part(cls, title: str, stem: str) -> Optional[Tuple[int, int]]:
        """Извлечь (том, часть) из паттерна «Том N. Часть M» / «Vol N. Part M».

        Возвращает (volume, part) или None если паттерн не найден.
        volume — целое число тома, part — номер части (1, 2, …).
        """
        # Баг №174: «2. 1 часть Великого похода. …» (Стариков «Игра в Жизнь») —
        # номер книги префиксом, номер части — числом ПЕРЕД словом «часть».
        m = cls._PREFIX_NUM_PART_RE.match(unicodedata.normalize('NFKC', stem or ''))
        if m and 1 <= int(m.group(1)) <= 100 and 1 <= int(m.group(2)) <= 20:
            return int(m.group(1)), int(m.group(2))
        for text in (title, stem):
            if not text:
                continue
            text_norm = unicodedata.normalize('NFKC', text)
            m = cls._VOLUME_PART_RE.search(text_norm)
            if m:
                vol_str, part_str = m.group(1), m.group(2)
                # vol_str может быть арабским или римским числом
                if vol_str.isdigit():
                    vol = int(vol_str)
                else:
                    vol = cls._roman_to_int(vol_str)
                if vol and 1 <= vol <= 100:
                    part = int(part_str)
                    if 1 <= part <= 20:
                        return vol, part
        return None

    @classmethod
    def _extract_dot_part(cls, stem: str, title: str) -> Optional[Tuple[int, int]]:
        """Извлечь (том, часть) из паттерна N.M в stem или title.

        Распознаёт: «1.2_Название», «Расходники 2.3», «2.1 Название» и т.п.
        Возвращает (том, часть) или None.
        Ограничения: N и M от 1 до 19 (исключаем годы и ISBN).
        """
        for text in (stem, title):
            if not text:
                continue
            m = cls._DOT_PART_RE.search(text)
            if m:
                vol, part = int(m.group(1)), int(m.group(2))
                if 1 <= vol <= 19 and 1 <= part <= 19:
                    return vol, part
        return None

    @classmethod
    def _extract_inline_volume_number(cls, title: str, stem: str) -> Optional[int]:
        """Извлечь номер тома из ключевых слов внутри названия.

        Ищет паттерны «Свиток 1», «Том 3», «Книга 2», «Часть 4» и т.п.,
        а также римские цифры: «Том I», «Том II», «Vol. IV».
        Возвращает число или None, если паттерн не найден.

        Проверяет как file_title, так и stem файла.
        """
        # «Книга N+M» / «Том N-M» — арифметическое выражение после ключевого слова.
        # Пример: «Книга 12+1» → 13, «Том 11+2» → 13.
        # Поддерживаем только «+» (прибавка) и «-» (вычитание) с малыми значениями.
        _KW_EXPR_RE = re.compile(
            r'(?:свиток|том|книга|часть|выпуск|арка|цикл|эпизод|volume|book|part|vol\.?)'
            r'\s*[.:-]?\s*(\d{1,4})\s*([+\-])\s*(\d{1,2})\b',
            re.IGNORECASE | re.UNICODE,
        )
        for text in (title, stem):
            if not text:
                continue
            # Нормализовать Unicode-символы римских цифр в ASCII: Ⅻ → XII, Ⅰ → I и т.п.
            text_norm = unicodedata.normalize('NFKC', text)
            # Сначала пробуем арифметическое выражение: «Книга 12+1» → 13
            m = _KW_EXPR_RE.search(text_norm)
            if m:
                base, op, delta = int(m.group(1)), m.group(2), int(m.group(3))
                result = base + delta if op == '+' else base - delta
                if 1 <= result <= 500:
                    return result
            m = cls._VOLUME_KEYWORDS_RE.search(text_norm)
            if m:
                # Баг №109: слово-ключ ("часть", "книга" и т.п.) иногда —
                # часть САМОГО названия книги ("Секретная часть"), а не
                # структурный маркер тома; если после него в тексте
                # (не обязательно сразу — паттерн допускает любой текст
                # между 1-4 цифрами) стоит год издания ("...часть -
                # 2023.fb2"), regex ловил его как "номер тома 2023".
                # Год всегда ≥1900; ни у одной реальной серии не бывает
                # 500+ томов/частей — та же граница, что уже используется
                # для арифметического варианта чуть выше и для отдельной
                # проверки "0 < book_n < 1900" в _determine_sort_key().
                n = int(m.group(1))
                if n <= 500:
                    return n
            m = cls._VOLUME_ROMAN_RE.search(text_norm)
            if m:
                n = cls._roman_to_int(m.group(1))
                if n:
                    return n
        return None

    @classmethod
    def _innermost_volume_number(cls, title: str, stem: str) -> Optional[int]:
        """Номер самой вложенной части, если ключевых слов тома в названии
        несколько: «Книга 2. Конвейер душ. Часть 1» → 1, «Жестокая игра. Книга
        5. Древние боги. Том 2» → 2; одно ключевое слово или ни одного — None.

        Баг №153: _extract_inline_volume_number берёт ПЕРВОЕ число («Книга
        2», «книга 5») — у частей одного тома оно общее, и части сталкивались
        на одной позиции (одна уходила в дубли).

        Только вложенность РАЗНЫХ слов («книга → часть», «том → часть»):
        повтор одного («Том 1. Том 2», «ТОМ 1 и ТОМ 2») — два тома в одном
        файле, диапазон, а не часть второго тома.
        """
        for text in (title, stem):
            if not text:
                continue
            hits = [(re.match(r'[^\W\d_]+', m.group(0).lower()).group(0), int(m.group(1)))
                    for m in cls._VOLUME_KEYWORDS_RE.finditer(unicodedata.normalize('NFKC', text))]
            hits = [h for h in hits if h[1] <= 500]
            if len(hits) >= 2:
                return hits[-1][1] if hits[-1][0] != hits[0][0] else None
        return None

    @staticmethod
    def _number_in_stem(n: int, stem: str) -> bool:
        """Число n есть в имени файла (в т.ч. с ведущими нулями: «05»)."""
        return bool(re.search(r'\b' + str(n) + r'\b', stem)
                    or re.search(r'(?<!\d)0*' + str(n) + r'(?!\d)', stem))

    @classmethod
    def _extract_inline_volume_range(cls, title: str, stem: str) -> Optional[Tuple[int, int]]:
        """Извлечь диапазон томов «Том V-VI», «Том VII — VIII» и т.п. — баг
        №116: файл-издание, физически объединяющий несколько томов.

        Возвращает (начало, конец) или None. Используется ТОЛЬКО для
        volume_label (отображаемый диапазон) — sort_key/позиция строится
        как и раньше от первого числа (`_extract_inline_volume_number`),
        blast radius сортировки/группировки не расширяем.
        """
        for text in (title, stem):
            if not text:
                continue
            text_norm = unicodedata.normalize('NFKC', text)
            m = cls._VOLUME_ROMAN_RANGE_RE.search(text_norm)
            if m:
                lo = cls._roman_to_int(m.group(1))
                hi = cls._roman_to_int(m.group(2))
                if lo and hi and lo < hi <= 500:
                    return lo, hi
        return None

    @staticmethod
    def _sibling_title_bases(sibling_titles) -> list:
        """"Базовые" названия соседних книг группы - часть title ДО подзаголовка
        (первого разделителя ':'/'.'/'-'), нормализованная для сравнения.

        Используется как запасная привязка диапазона к серии в
        `_precompiled_range()` - для серий-франшиз, где имя ЗОНТИЧНОЙ серии
        ("Пришествие Ночи") никогда не встречается в именах отдельных томов:
        каждый том называется по своему роману ("Дисфункция реальности",
        "Нейтронный Алхимик", "Обнажённый Бог"). Короткие базы (< 8 символов)
        отбрасываются - риск случайного совпадения с посторонним текстом
        слишком высок.
        """
        if not sibling_titles:
            return []
        base_re = re.compile(r'^(.+?)\s*[:.–—-]\s')
        bases = []
        for t in sibling_titles:
            if not t:
                continue
            m = base_re.match(t)
            base = (m.group(1) if m else t).strip()
            base_norm = unicodedata.normalize('NFC', base).lower().replace('ё', 'е')
            if len(base_norm) >= 8:
                bases.append(base_norm)
        return bases

    def _precompiled_range(
        self, book: CompilationBook, series: str, sibling_titles=None,
        max_known_position: Optional[int] = None,
    ) -> Tuple[int, int]:
        """Определить диапазон томов, охватываемых предкомпилированным файлом.

        Возвращает (lo, hi) где lo и hi — первый и последний тома включительно.
        Если файл не является предкомпиляцией, возвращает (0, 0).

        Критерии определения предкомпиляции:
        1. series_number — диапазон вида "1-3": возвращает (1, 3).
        2. Диапазон "N-M" в stem/title с привязкой к серии.
        3. stem/title содержит сервисное слово (Трилогия → 3 тома) — lo=1, hi=count.

        `sibling_titles` — file_title остальных книг группы (опционально):
        реальный случай (Гамильтон Питер / "Пришествие Ночи") — "Дисфункция
        реальности 1-2 (альт. издание).fb2" покрывает тома "Дисфункция
        реальности: Увертюра"(2) и "...Угроза"(3), но имя серии-франшизы
        "Пришествие Ночи" не встречается в имени файла вовсе — только имя
        РОМАНА, совпадающее с базовым названием этих двух соседних томов.
        Без этого файл не проходил проверку "привязки к серии", и диапазон
        "1-2" в его имени игнорировался целиком.
        """
        series_lower = series.lower()
        series_words = [w for w in re.split(r'[\s\\]+', series_lower) if len(w) >= 4]
        is_subseries = '\\' in series
        _sibling_bases = self._sibling_title_bases(sibling_titles)

        def _has_series_link(txt: str) -> bool:
            import unicodedata as _ud2
            tl = _ud2.normalize('NFC', txt).lower().replace('ё', 'е')
            if not series_words or any(w in tl for w in series_words):
                return True
            return any(base in tl for base in _sibling_bases)

        # \u0411\u044b\u0441\u0442\u0440\u0430\u044f \u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0430: \u0435\u0441\u043b\u0438 \u0432 \u0441\u0442\u0435\u043c\u0435 \u0441\u0435\u0440\u0432\u0438\u0441\u043d\u043e\u0435 \u0441\u043b\u043e\u0432\u043e \u0441\u0442\u043e\u0438\u0442 \u043d\u0435\u043f\u043e\u0441\u0440\u0435\u0434\u0441\u0442\u0432\u0435\u043d\u043d\u043e
        # \u043f\u0435\u0440\u0435\u0434 \u043d\u043e\u043c\u0435\u0440\u043e\u043c \u0442\u043e\u043c\u0430 (\u00ab\u0418\u0431\u0438\u0441\u043e\u0432\u0430\u044f \u0442\u0440\u0438\u043b\u043e\u0433\u0438\u044f 2. \u0414\u044b\u043c\u043d\u0430\u044f \u0440\u0435\u043a\u0430\u00bb), \u0444\u0430\u0439\u043b \u044f\u0432\u043b\u044f\u0435\u0442\u0441\u044f
        # \u043e\u0442\u0434\u0435\u043b\u044c\u043d\u044b\u043c \u0442\u043e\u043c\u043e\u043c \u0441\u0435\u0440\u0438\u0438, \u0430 \u043d\u0435 \u043a\u043e\u043c\u043f\u0438\u043b\u044f\u0446\u0438\u0435\u0439 \u2014 \u043d\u0435\u0437\u0430\u0432\u0438\u0441\u0438\u043c\u043e \u043e\u0442 \u043c\u0435\u0442\u0430\u0434\u0430\u043d\u043d\u044b\u0445.
        _stem_lc = plain_stem(book.abs_path).lower().replace('\u0451', '\u0435')
        for _kw in self._SERIES_WORDS:
            if not _kw:
                continue
            if re.search(
                r'\b' + re.escape(_kw.lower().replace('\u0451', '\u0435')) + r'\s+\d{1,4}\s*[.\-\u2013\u2014]',
                _stem_lc,
            ):
                return 0, 0

        # Критерий 0: суффикс «(т. N-M)» / «(ч. N-M)» в stem — наш собственный формат
        # скомпилированного файла. Проверяем первым, т.к. дальнейший поиск диапазона
        # обрезается по точке в «т.» и не находит "N-M".
        _SUFFIX_RANGE_RE = re.compile(
            r'\((?:т|ч|том|часть|vol|book)\.?\s*(\d+)\s*[-–—]\s*(\d+)\s*\)',
            re.IGNORECASE | re.UNICODE,
        )
        _stem_val_early = plain_stem(book.abs_path)
        _sm = _SUFFIX_RANGE_RE.search(_stem_val_early)
        if _sm and _has_series_link(_stem_val_early):
            lo_e, hi_e = int(_sm.group(1)), int(_sm.group(2))
            if hi_e > lo_e:
                return lo_e, hi_e

        # Regex для удаления пометок тома родительской серии вида «(т. 7-8)»
        _VOL_ANNOT_STRIP = re.compile(
            r'\((?:т|том|vol|book|ч|часть)\.?\s*\d+[-–—]\d+\)', re.IGNORECASE | re.UNICODE
        )

        # Критерий 1: диапазон "N-M" в имени файла (stem) или title — приоритет выше метаданных
        # Имя файла отражает реальную организацию библиотеки, метаданные могут быть неточными.
        _RANGE_RE = re.compile(r'(\d+)\s*[-–—]\s*(\d+)', re.UNICODE)
        # Диапазон в самом начале stem: «01-2_...», «1-3 Название» — явная нумерация файла,
        # не требует проверки series_link (серия может не упоминаться в имени файла).
        _LEADING_RANGE_RE = re.compile(r'^\d+\s*[-–—]\s*\d+', re.UNICODE)
        _stem_val = plain_stem(book.abs_path)
        for candidate in (_stem_val, book.record.file_title or ''):
            if is_subseries:
                # Для подсерий: убираем пометки тома родительской серии вида «(т. 7-8)»,
                # затем проверяем series_link — иначе "Перелом 1-3" в подсерии
                # "Ратнинские бабы" ложно трактуется как предкомпиляция этой подсерии.
                # Исключение: ведущий диапазон "N-M..." принимаем без series_link.
                bare = _VOL_ANNOT_STRIP.sub('', candidate).strip()
                stem_leading = (candidate == _stem_val) and bool(_LEADING_RANGE_RE.match(bare))
                if not stem_leading and not _has_series_link(bare):
                    continue
                m = _RANGE_RE.search(bare)
            else:
                # Если диапазон стоит в начале имени файла — принимаем без series_link.
                # Пример: «01-2_Свободу демонам! Том 1 и 2» → диапазон 1-2 очевиден.
                stem_leading = (candidate == _stem_val) and bool(_LEADING_RANGE_RE.match(candidate))
                if not stem_leading and not _has_series_link(candidate):
                    continue
                # Ищем диапазон только в зоне ДО первой точки после вхождения названия серии.
                # Это исключает ложные срабатывания вида «Серия N. Подсерия M-K. Название»,
                # где M-K относится к подсерии, а не к основной серии.
                if not stem_leading:
                    _cand_low = candidate.lower()
                    _slink_pos = next((p for w in series_words
                                       for p in [_cand_low.find(w)] if p >= 0), -1)
                    if _slink_pos >= 0:
                        _after = candidate[_slink_pos:]
                        # Проверяем паттерн «SeriesName N. Подсерия M-K» — N стоит сразу
                        # после названия серии и является arc-позицией в родительской серии.
                        # Пример: «Брия 1. Книга Длинного Солнца 1-2» → arc N=1, не диапазон 1-2.
                        _arc_n_m = re.match(
                            r'^.{0,' + str(max(len(w) for w in series_words) + 5) + r'}'
                            r'\s+(\d{1,4})\s*\.',
                            _after
                        )
                        if _arc_n_m:
                            _arc_n_val = _arc_n_m.group(1)
                            _arc_n_int = int(_arc_n_val)
                            # Баг №109 (продолжение): если у книги уже есть
                            # собственная надёжная позиция (просто число, не
                            # диапазон) из series_number, СОВПАДАЮЩАЯ с этим
                            # угаданным "arc"-номером — это обычный, простой том
                            # плоской серии на позиции N ("Демон 3. Проводник
                            # хаоса.fb2", series_number="3"), а не арка внутри
                            # франшизы с внутренней поднумерацией (мотивирующий
                            # случай — "Брия 1. Книга Длинного Солнца 1-2", где
                            # после "1." идёт ЕЩЁ один, внутренний диапазон
                            # "1-2" — признак настоящей арки, найдётся кодом
                            # ниже независимо от этого шортката). Без этой
                            # проверки find_groups() видел "Демон 3."/"Демон 4."
                            # каждую как уже готовую "предкомпиляцию" своей же
                            # позиции — из-за чего вся связка (включая настоящий
                            # омнибус "Демон. Трилогия", 1-3) считалась набором
                            # независимых arc-подсерий и полностью пропускалась
                            # find_groups() (см. "_all_precompiled"/"_any_multi"
                            # выше по файлу) — серия "Демон" не компилировалась
                            # вовсе, даже её готовая часть не отображалась.
                            _own_sn_for_arc = (
                                getattr(book.record, 'series_number', '') or ''
                            ).strip()
                            # Arc-номер не должен быть частью названия серии
                            if (_own_sn_for_arc != _arc_n_val and _arc_n_int < 1900 and
                                    not re.search(r'(?<!\d)' + re.escape(_arc_n_val) + r'(?!\d)',
                                                  series_lower)):
                                return _arc_n_int, _arc_n_int  # arc-позиция, не внутренний диапазон
                        # Ищем точку-разделитель предложений, но НЕ десятичную точку (как в "2.0").
                        # Десятичная точка окружена цифрами с обеих сторон: (?<=\d)\.(?=\d).
                        _dot_m = re.search(r'(?<!\d)\.(?!\d)', _after)
                        _zone = _after[:_dot_m.start()] if _dot_m else _after
                        m = _RANGE_RE.search(_zone)
                        # Fallback: диапазон в самом конце стема, за пределами первой зоны.
                        # Пример: «Старатель. Золотая лихорадка. Урал. 19 век 1-6» — "1-6" в конце.
                        if m is None and candidate is _stem_val:
                            m = re.search(r'(\d+)\s*[-–—]\s*(\d+)\s*$', candidate)
                    else:
                        m = _RANGE_RE.search(candidate)
                else:
                    m = _RANGE_RE.search(candidate)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
                if hi > lo:
                    return lo, hi

        # Критерий 1.5: паттерн "Серия. N-M книги/томов" — диапазон после точки.
        # Пример: «Император из стали. 1-2 книги» — зона до точки не содержит диапазона,
        # но "книги/томов" после числа однозначно указывает на предкомпиляцию.
        _BOOKS_RANGE_RE = re.compile(
            r'[\.\s]\s*(\d{1,4})\s*[-–—]\s*(\d{1,4})\s*(?:книги?|кн\.?|томов?|vols?\.?)\b',
            re.IGNORECASE | re.UNICODE,
        )
        for candidate in (_stem_val, book.record.file_title or ''):
            if _has_series_link(candidate):
                bm = _BOOKS_RANGE_RE.search(candidate)
                if bm:
                    lo, hi = int(bm.group(1)), int(bm.group(2))
                    if hi > lo:
                        return lo, hi

        # Критерий 1.6: паттерн "книги/томов N-M" — слово ПЕРЕД диапазоном.
        # Пример: «Преисподняя. Компиляция. Книги 1-5» — слово "Книги" стоит до диапазона.
        # «Фильма» — части романа-кино Акунина: «Смерть на брудершафт. Фильма
        # 9-10. Батальон ангелов» (диапазон после точки, критерий 1 его не видит).
        _BOOKS_BEFORE_RANGE_RE = re.compile(
            r'(?:книги?|кн\.?|томов?|фильм[аы]?|vols?\.?)\s+(\d{1,4})\s*[-–—]\s*(\d{1,4})\b',
            re.IGNORECASE | re.UNICODE,
        )
        for candidate in (_stem_val, book.record.file_title or ''):
            if _has_series_link(candidate):
                bm = _BOOKS_BEFORE_RANGE_RE.search(candidate)
                if bm:
                    lo, hi = int(bm.group(1)), int(bm.group(2))
                    if hi > lo:
                        return lo, hi

        # Критерий 1.65: «книги/томов N-финал/конец» — верхняя граница словом,
        # а не числом (баг №68 доп., docs/quality-roadmap.md). Реальный
        # случай: Клеванский Кирилл / "Сердце Дракона" —
        # "Часть III [Книги 16-финал].fb2" покрывает тома с 16 по
        # последний реально существующий том серии, но само число "финал"
        # не даёт этому файлу пройти обычный цифра-цифра диапазон выше —
        # он падал в обычную книгу на позиции своего собственного
        # `series_number` (порядковый номер "Части", не диапазон томов),
        # сталкиваясь с настоящим томом на той же позиции. `max_known_position`
        # (максимальная известная позиция среди книг ЭТОЙ ЖЕ группы,
        # переданная вызывающим кодом) — единственный доступный источник
        # правды о том, где заканчивается серия; без него диапазон
        # намеренно не строим (лучше не считать файл предкомпиляцией
        # вовсе, чем угадать неправильную верхнюю границу).
        _BOOKS_OPEN_END_RE = re.compile(
            r'(?:книги?|кн\.?|томов?|vols?\.?)\s+(\d{1,4})\s*[-–—]\s*'
            r'(?:финал\w*|конец|последн\w*|last|end)\b',
            re.IGNORECASE | re.UNICODE,
        )
        if max_known_position:
            for candidate in (_stem_val, book.record.file_title or ''):
                if _has_series_link(candidate):
                    bm = _BOOKS_OPEN_END_RE.search(candidate)
                    if bm:
                        lo = int(bm.group(1))
                        if max_known_position > lo:
                            return lo, max_known_position

        # Критерий 1.7: слово-маркер «это целая серия одним файлом» (не
        # collection_keywords из config — тот список используется в
        # regen_csv-проходах для другого смысла, "сборник РАЗНЫХ вещей";
        # здесь нужен узкий, локальный для компилятора список маркеров
        # "весь известный цикл в одном файле") БЕЗ какого-либо числа рядом
        # вообще — трактуем как компиляцию ВСЕЙ серии (1..max_known_position),
        # если такой ориентир известен. Баг №70 (docs/quality-roadmap.md).
        # Реальный случай (Далин Макс / "Город Внизу"): "Далин - Цикл
        # «Город внизу» (СИ).fb2" — уже готовый омнибус, физически
        # содержащий все 5 повестей серии (313 КБ ≈ сумма 5 отдельных
        # файлов), но слово "Цикл" не задаёт число томов (в отличие от
        # "Трилогия"/"Пенталогия" в `_SERIES_WORDS`) — файл не проходил НИ
        # ОДИН из числовых критериев выше и полностью выпадал из
        # find_groups(): не член группы, не дубликат, просто молча
        # остаётся на диске нетронутым. Как и в критерии 1.65, без
        # `max_known_position` диапазон не строим — деградация безопасна.
        # Баг №109 (продолжение): книга с уже известной, надёжной СОБСТВЕННОЙ
        # позицией (напр. "2" из ведущей цифры в имени файла) не может ОДНОВРЕМЕННО
        # быть "всей серией в одном файле" — настоящий омнибус (баг №70, "Далин -
        # Цикл «Город Внизу»") получает позицию ТОЛЬКО через этот критерий, у него
        # нет своего номера. Реальный случай: "2. Улан. Наследие предков.fb2" —
        # обычный, единственный том (5.3 МБ, как и соседи) с ИСПОРЧЕННЫМ, похоже
        # скрейпленным с сайта, `file_title` — фраза "военная САГА" в конце
        # промо-текста (жанровый тег, не связан со структурой файла) ложно матчила
        # _WHOLE_SERIES_MARKERS, том считался "уже готовой компиляцией 1-4", а тома
        # 1/3/4 — дубликатами на удаление. Реальная потеря данных при выполнении.
        _own_sn = (getattr(book.record, 'series_number', '') or '').strip()
        _has_own_definite_position = bool(re.match(r'^\d+$', _own_sn))
        if max_known_position and max_known_position > 1 and not _has_own_definite_position:
            for candidate in (_stem_val, book.record.file_title or ''):
                if _has_series_link(candidate):
                    _cand_lower = candidate.lower()
                    if any(kw in _cand_lower for kw in self._WHOLE_SERIES_MARKERS):
                        return 1, max_known_position

        # Критерий 2.5: сервисное слово в имени ФАЙЛА (stem) — filename авторитетнее метаданных.
        # Пример: «Орел (Тетралогия)» → Тетралогия=4, хотя series_number может быть "1-2".
        # Проверяем stem ДО series_number, чтобы явное слово в имени файла не было перебито.
        # Исключение: «Ибисовая трилогия 1. Маковое море» — слово является частью названия
        # серии, за ним сразу идёт номер тома; такой файл — НЕ предкомпиляция.
        _stem_lower = plain_stem(book.abs_path).lower()
        for idx, kw in enumerate(self._SERIES_WORDS):
            if kw and kw.lower() in _stem_lower:
                # Сервисное слово — часть САМОГО НАЗВАНИЯ серии (не структурный
                # маркер "это N-в-одном файле"). Реальный случай (docs/quality-
                # roadmap.md, баг №51): серия "Трилогия Дэвабада" — "трилогия"
                # тут собственное имя серии, а не признак того, что КАЖДЫЙ
                # отдельный том 1/2/3 сам по себе является предкомпиляцией всех
                # трёх. Без этой проверки каждый отдельный том ложно считался
                # диапазоном (1,3), и дедуп вычищал 3 из 4 разных книг как
                # "дубликаты" одной и той же предкомпиляции.
                if kw.lower() in series_lower:
                    continue
                if _has_series_link(_stem_lower):
                    # «Серия N (Дилогия)» — N — номер подсерии, а не счётчик томов.
                    # В контексте зонтичной серии этот файл занимает одну позицию N,
                    # а не диапазон 1..N. Если имя серии не содержит N — мы в зонтичном
                    # контексте → не считаем предкомпиляцией (вернём 0,0 ниже).
                    # Пример: «Война Великого Бога 2 (Дилогия)» в серии «Война великого
                    # бога» → N=2, «2» нет в имени серии → (0,0).
                    # Если же серия «Война великого бога 2» → «2» есть → (1,2) ✓.
                    _kw_pos = _stem_lower.find(kw.lower())
                    _before_kw = _stem_lower[:_kw_pos]
                    # Паттерн «Серия N (Сервисное)»: N в скобках
                    _sub_n_m = re.search(r'(?<![–—\-\d])(\d{1,4})\s*\(\s*$', _before_kw)
                    if _sub_n_m:
                        _n_val = _sub_n_m.group(1)
                        if not re.search(r'(?<!\d)' + re.escape(_n_val) + r'(?!\d)', series_lower):
                            return 0, 0
                    # Паттерн «Серия N. Подсерия. Сервисное» (N через точку, не в скобках):
                    # Пример: «Вселенная Сафари 2. Егерь. Трилогия» — arc 2, не диапазон 1-3.
                    # Если N не входит в название серии → это arc-позиция, возвращаем (N, N).
                    _dot_n_m = re.search(
                        r'(?<![–—\-\d])(\d{1,4})\s*\.\s+\S+.*$', _before_kw
                    )
                    if _dot_n_m:
                        _n_val = _dot_n_m.group(1)
                        _arc_n = int(_n_val)
                        if (_arc_n < 1900 and
                                not re.search(r'(?<!\d)' + re.escape(_n_val) + r'(?!\d)', series_lower)):
                            return _arc_n, _arc_n  # arc-позиция в родительской серии
                    _ord_range = _ordinal_omnibus_range(_before_kw, idx)
                    if _ord_range:
                        return _ord_range
                    return 1, idx

        # Критерий 2: series_number — диапазон "N-M" из метаданных (запасной вариант)
        # Для подсерий допускаем только явный диапазон: одиночное число означает позицию
        # в родительской серии и не является признаком предкомпиляции подсерии.
        sn = (book.record.series_number or '').strip()
        if sn:
            m = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', sn)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
                if hi > lo:
                    return lo, hi

        # Критерий 3: title содержит сервисное слово + признак серии.
        # (stem уже проверен в Критерии 2.5)
        for _kw_text in ((book.record.file_title or '').lower(),):
            if not _kw_text:
                continue
            for idx, kw in enumerate(self._SERIES_WORDS):
                if kw and kw.lower() in _kw_text:
                    # См. пояснение в Критерии 2.5 — сервисное слово, входящее
                    # в само название серии, не структурный маркер.
                    if kw.lower() in series_lower:
                        continue
                    if _has_series_link(_kw_text):
                        # Та же проверка «N (ServiceWord)» что и в Критерии 2.5:
                        # если перед сервисным словом стоит число N и серия N не содержит,
                        # это подсерия N — не считаем предкомпиляцией зонтичной серии.
                        _kw_pos3 = _kw_text.find(kw.lower())
                        _before3 = _kw_text[:_kw_pos3]
                        _sub_n3 = re.search(r'(?<![–—\-\d])(\d{1,4})\s*\(\s*$', _before3)
                        if _sub_n3:
                            if not re.search(r'(?<!\d)' + re.escape(_sub_n3.group(1)) + r'(?!\d)', series_lower):
                                return 0, 0
                        _ord_range3 = _ordinal_omnibus_range(_before3, idx)
                        if _ord_range3:
                            return _ord_range3
                        return 1, idx  # сервисное слово → предполагаем lo=1

        # Баг №130: «Перумов. Летописи Разлома 3. Дочь Некроманта. Война мага.
        # Дебют — Миттельшпиль» — сборник трёх книг, но в серии это позиция 3
        # (так в имени файла, так и в series_number). Разделы «Книга 1/2/3»
        # в его содержимом — внутренняя нумерация сборника, не тома серии.
        # Раньше Критерий 5 возвращал по ним диапазон 1-3, и сборник поглощал
        # соседние «Летописи Разлома 1» и «… 2» как дубли. Явная позиция
        # «Серия N.» в имени, совпадающая с series_number, весомее: диапазон
        # из содержимого принимаем, только если он начинается с той же N.
        _series_root_lc = series_lower.split('\\')[0].strip().replace('ё', 'е')
        _arc_in_stem = re.search(
            re.escape(_series_root_lc) + r'\s+(\d{1,3})\s*\.(?!\d)', _stem_lc
        ) if _series_root_lc else None
        _stem_arc_pos = (
            int(_arc_in_stem.group(1))
            if _arc_in_stem and (book.record.series_number or '').strip() == _arc_in_stem.group(1)
            else None
        )

        def _content_range() -> Tuple[int, int]:
            lo_c, hi_c = self._precompiled_range_from_content(book.abs_path, series)
            if hi_c > lo_c and _stem_arc_pos is not None and lo_c != _stem_arc_pos:
                return 0, 0
            return lo_c, hi_c

        # Критерий 4: файл выглядит как компиляция (по имени/title) — читаем FB2-контент
        _COMPILATION_WORDS = re.compile(
            r'компилян|компиляц|сборник|omnibus|антолог|собрани', re.IGNORECASE | re.UNICODE
        )
        _title_text = (book.record.file_title or plain_stem(book.abs_path)).lower()
        if _COMPILATION_WORDS.search(_title_text) or _COMPILATION_WORDS.search(plain_stem(book.abs_path).lower()):
            lo, hi = _content_range()
            if hi > lo:
                return lo, hi

        # Критерий 5: несколько книжных заголовков в file_title → внешняя предкомпиляция
        # Пример: "Спартанец: Спартанец. Великий царь. Удар в сердце" — Трилогия Империи.
        # series_link НЕ требуем: компиляция может называть отдельные книги, не серию.
        # Авторитет — содержимое файла: _precompiled_range_from_content вернёт (0,0)
        # для одиночной книги с подзаголовками.
        # Минимальный фильтр: ≥2 заглавных буквы после «. » ИЛИ «Серия: Книга1. Книга2»
        # (двоеточие — классический маркер сборника).
        _multi_title = book.record.file_title or ''
        _is_multi = (
            len(re.findall(r'\.\s+[А-ЯЁA-Z]', _multi_title)) >= 2
            or (': ' in _multi_title and len(re.findall(r'\.\s+[А-ЯЁA-Z]', _multi_title)) >= 1)
        )
        # «Серия: Название. Том N. Подзаголовок» — структурированный одиночный том, не компиляция.
        # Маркер «. Том/Книга/Часть N» однозначно указывает на отдельную книгу серии.
        if _is_multi and re.search(
            r'\.\s+(?:Том|Книга|Часть|Vol\.?|Book)\s+\d+', _multi_title, re.IGNORECASE
        ):
            _is_multi = False
        if _is_multi:
            lo, hi = _content_range()
            if hi > lo:
                return lo, hi

        return 0, 0

    # ---- регулярки для парсинга FB2 ----
    _FB2_SEQUENCE_RE = re.compile(
        r'<sequence[^>]+number=["\'](\d+)["\']', re.IGNORECASE | re.DOTALL
    )
    _FB2_SECTION_TITLE_RE = re.compile(
        r'<section[^>]*>\s*<title[^>]*>\s*<p[^>]*>(.*?)</p>', re.IGNORECASE | re.DOTALL
    )

    def _precompiled_range_from_content(self, abs_path: Path, series: str) -> Tuple[int, int]:
        """Определить диапазон томов по содержимому FB2-файла.

        Читает первые 64KB и ищет:
        1. <sequence number="N"> внутри отдельных секций — берём min/max N
        2. Заголовки секций первого уровня — ищем «Том N», «Книга N», римские цифры

        Возвращает (lo, hi) или (0, 0) если не удалось определить.
        """
        try:
            if not long_path(abs_path).exists():
                return 0, 0
            with long_path(abs_path).open('rb') as f:
                raw = f.read(65536)
            try:
                text = raw.decode('utf-8', errors='replace')
            except Exception:
                text = raw.decode('cp1251', errors='replace')
        except Exception:
            return 0, 0

        nums: List[int] = []

        # Способ 1: <sequence number="N"> внутри <section> (наш компилятор прописывает их)
        for m in self._FB2_SEQUENCE_RE.finditer(text):
            n = int(m.group(1))
            if 1 <= n <= 100:
                nums.append(n)

        # Способ 2: заголовки секций первого уровня — ищем числа и ключевые слова
        for m in self._FB2_SECTION_TITLE_RE.finditer(text):
            title_text = re.sub(r'<[^>]+>', '', m.group(1)).strip()
            # Ключевые слова тома + арабская цифра
            km = self._VOLUME_KEYWORDS_RE.search(title_text)
            if km:
                n = int(km.group(1))
                if 1 <= n <= 100:
                    nums.append(n)
                continue
            # Римские цифры в заголовке
            rm = self._VOLUME_ROMAN_RE.search(title_text)
            if rm:
                n = self._roman_to_int(rm.group(1))
                if n and 1 <= n <= 100:
                    nums.append(n)
                continue
            # Голые цифры в заголовке секции (без слов-маркеров) намеренно пропускаем:
            # это почти всегда нумерация глав внутри книги, не томов компиляции.

        if nums:
            lo, hi = min(nums), max(nums)
            # Требуем хотя бы 2 разных номера, чтобы не принять один том за диапазон
            if lo != hi and hi - lo <= 20:  # слишком большой пробел — ненадёжно
                return lo, hi

        # Способ 3: текстовое оглавление внутри <annotation> — некоторые готовые
        # сборники (напр. "Клан Медведя. Сборник.fb2", "Vitovt"-компиляции вида
        # "Циклы фантастических романов") не размечают тома структурно
        # (<sequence>/заголовки секций), а просто перечисляют их вольным текстом:
        # "Содержание: 1. <strong>Автор</strong>: Название (год) ...". Без этого
        # способа такой файл выглядит как "позиция неизвестна" и на равных правах
        # смешивается с отдельными файлами тех же томов вместо того, чтобы быть
        # опознанным как уже полная предкомпиляция.
        return self._annotation_toc_range(text, series)

    _ANNOTATION_HEADER_RE = re.compile(
        r'<p>\s*<strong>\s*([^<]{2,60}?)\s*:?\s*</strong>\s*</p>', re.IGNORECASE
    )
    # <strong> после номера — необязателен: "N. <strong>Автор</strong>: Title"
    # (Клан Медведя, Циклы фантастических романов) и просто "N. Title (год)"
    # без автора вообще (Темный паладин. Сборник) — оба реальных формата.
    _ANNOTATION_ITEM_RE = re.compile(r'<p>\s*(\d{1,3})\.\s*(?:<strong>)?', re.IGNORECASE)

    def _annotation_toc_range(self, text: str, series: str) -> Tuple[int, int]:
        """Разобрать текстовое оглавление вида "N. <strong>Автор</strong>: Title"
        внутри <annotation>. Если аннотация перечисляет НЕСКОЛЬКО серий под
        заголовками-подписями ("АРТУР РЭЙШ:", "НЕ ВЫХОДИТЕ ЗАМУЖ НА СПОР:") —
        берём только пункты из сегмента, чей заголовок совпадает с искомой
        серией; при отсутствии заголовков (одна серия на весь сборник) —
        весь список целиком.
        """
        ann_m = re.search(r'<annotation[^>]*>(.*?)</annotation>', text, re.DOTALL | re.IGNORECASE)
        if not ann_m:
            return 0, 0
        annotation = ann_m.group(1)

        items = list(self._ANNOTATION_ITEM_RE.finditer(annotation))
        if not items:
            return 0, 0

        # Общая подпись вида "Содержание:"/"Оглавление:" — не название серии,
        # а просто ярлык перед списком. Некоторые сборники оборачивают её в
        # <strong> точно так же, как настоящие заголовки-разделители серий —
        # без фильтра она ложно считается "серией, которая не совпала",
        # и весь список ошибочно отбрасывается как принадлежащий чужой серии.
        #
        # Реальный случай (Каменистый Артём / "Девятый"): подпись — "Содержание
        # цикла:", а не голое "Содержание:" — точное совпадение строки не
        # срабатывало, заголовок принимался за настоящий разделитель серии,
        # слово "девятый" среди заголовков не находилось (сам заголовок ведь
        # "содержание цикла", не название серии) → весь список 1-6 ошибочно
        # отбрасывался как "чужой сборник". Допускаем одно хвостовое общее
        # уточняющее слово после "содержание"/"оглавление".
        _TOC_LABEL_RE = re.compile(
            r'^(содержание|оглавление|contents)'
            r'(?:\s+(?:цикла|серии|романа|книги|сборника|произведени[ий]))?'
            r'\s*$',
            re.IGNORECASE,
        )
        headers = [
            h for h in self._ANNOTATION_HEADER_RE.finditer(annotation)
            if not _TOC_LABEL_RE.match(h.group(1).strip())
        ]
        if headers:
            series_words = [w for w in re.split(r'[\s\\]+', series.lower().replace('ё', 'е')) if len(w) >= 4]
            target_start = target_end = None
            for i, h in enumerate(headers):
                h_norm = h.group(1).lower().replace('ё', 'е')
                # all(), не any(): у "Первая серия" и "Вторая серия" общее слово
                # "серия" само по себе не должно засчитываться как совпадение.
                if series_words and all(w in h_norm for w in series_words):
                    target_start = h.end()
                    target_end = headers[i + 1].start() if i + 1 < len(headers) else len(annotation)
                    break
            if target_start is None or target_end is None:
                return 0, 0  # многосерийный сборник, но нужная серия не найдена среди заголовков
            nums = [int(m.group(1)) for m in items if target_start <= m.start() < target_end]
        else:
            nums = [int(m.group(1)) for m in items]

        if len(nums) < 2:
            return 0, 0
        lo, hi = min(nums), max(nums)
        if lo == hi or hi - lo > 20:
            return 0, 0
        return lo, hi

    @classmethod
    def _normalize_title_key(cls, raw_title: str, series: str) -> str:
        """Нормализовать заголовок для дедупликации.

        Убирает возможный префикс в виде «<Серия>. » или «<Серия> » перед
        собственно названием книги, чтобы «Аквилон. Маг воды. Том 3» и
        «Маг воды. Том 3» воспринимались как один и тот же том.

        Применяет NFKC-нормализацию чтобы Unicode-символы римских цифр
        (Ⅰ U+2160 … Ⅻ U+216B) приводились к ASCII-эквивалентам (I … XII)
        и не создавали ложных дублей.
        """
        # NFKC: Ⅰ→I, Ⅱ→II, …, Ⅻ→XII и т.п.
        key = unicodedata.normalize('NFKC', raw_title).strip().lower().replace('ё', 'е')
        series_norm = unicodedata.normalize('NFKC', series).strip().lower().replace('ё', 'е')
        # Попробовать отрезать префикс вида "<серия>. " или "<серия> "
        for sep in ('. ', ' '):
            candidate = series_norm + sep
            if key.startswith(candidate):
                key = key[len(candidate):]
                break
        return key

    _STRIP_TAGS_RE = re.compile(r'<[^>]+>')
    # Читаем только первые 64 КБ файла — достаточно для захвата начала <body>
    _OPENING_READ_LIMIT = 65_536
    # Заголовки секций-предисловий — пропускаем при сравнении содержимого
    _PREFACE_SECTION_RE = re.compile(
        r'предисловие|вступлени[ея]|от\s+автор|от\s+переводчик|foreword|preface|'
        r'introduction|аннотаци[яи]|copyright|копирайт|все\s+права',
        re.IGNORECASE | re.UNICODE,
    )
    # URL и издательские копирайт-блоки — удаляем из сравниваемого текста
    _BOILERPLATE_RE = re.compile(
        r'https?://\S+|'                                          # URL
        r'©[^©\n]{1,120}|'                                       # © строка
        r'выпуск\s+произведения[^©\n]*|'                         # «Выпуск произведения без разрешения...»
        r'isbn[\s:]*[\d\-–—Xx]{5,}',                             # ISBN
        re.IGNORECASE | re.UNICODE,
    )

    def _extract_opening_text(self, book: CompilationBook, chars: int = 2000) -> str:
        """Вернуть первые `chars` символов нормализованного plain-text из <body>.

        Пропускает секции-предисловия (одинаковые у многих книг одной серии),
        удаляет URL и copyright-блоки, берёт текст первой содержательной секции.
        Читает только первые _OPENING_READ_LIMIT байт файла.
        """
        try:
            if not long_path(book.abs_path).exists():
                return ''
            with long_path(book.abs_path).open('rb') as fh:
                raw = fh.read(self._OPENING_READ_LIMIT)
            # Быстрое определение кодировки из XML-декларации (первые 256 байт)
            enc_m = re.search(rb'encoding\s*=\s*["\']([^"\']+)["\']', raw[:256], re.IGNORECASE)
            enc = enc_m.group(1).decode('ascii', errors='ignore') if enc_m else 'utf-8'
            try:
                text = raw.decode(enc, errors='replace')
            except (LookupError, UnicodeDecodeError):
                text = raw.decode('utf-8', errors='replace')
            # Находим начало основного <body> (не notes/footnotes)
            body_m = re.search(
                r'<(?:fb:)?body(?!\s[^>]*\bname\s*=)[^>]*>',
                text, re.IGNORECASE,
            )
            content = text[body_m.end():] if body_m else text

            # Ищем первую содержательную секцию, пропуская предисловия
            # Каждая <section> проверяется по заголовку <title>
            content_start = 0
            for sec_m in re.finditer(r'<(?:fb:)?section[^>]*>', content, re.IGNORECASE):
                sec_pos = sec_m.end()
                # Заголовок секции: следующий <title>…</title>
                title_m = re.search(
                    r'<(?:fb:)?title[^>]*>(.*?)</(?:fb:)?title>',
                    content[sec_pos:sec_pos + 400], re.IGNORECASE | re.DOTALL,
                )
                if title_m:
                    title_plain = self._STRIP_TAGS_RE.sub('', title_m.group(1)).strip()
                    if self._PREFACE_SECTION_RE.search(title_plain):
                        continue  # пропускаем предисловие
                # Первая не-предисловие секция
                content_start = sec_m.start()
                break

            plain = self._STRIP_TAGS_RE.sub(' ', content[content_start:])
            # Удаляем URL, © строки, ISBN — они одинаковы у всех книг издательства
            plain = self._BOILERPLATE_RE.sub(' ', plain)
            plain = re.sub(r'\s+', ' ', plain).strip()
            return plain[:chars]
        except Exception:
            return ''

    _BINARY_BLOCK_RE = re.compile(rb'<binary\b[^>]*>.*?</binary>', re.DOTALL | re.IGNORECASE)
    _XML_ENCODING_BYTES_RE = re.compile(rb'encoding\s*=\s*["\']([A-Za-z0-9_\-]+)')
    _TAG_RE = re.compile(r'<[^>]+>')
    _SPACE_RE = re.compile(r'\s+')

    @classmethod
    def _text_volume(cls, path: Path) -> Tuple[int, int]:
        """(объём текста в символах без пробелов и разметки, число иллюстраций
        <binary>) — мерка «где больше текста» при выборе издания (см.
        `_dedup_by_content`, `_group_whole_edition_vs_toms`)."""
        try:
            raw = read_fb2_bytes(path)
        except OSError:
            return 0, 0
        images = len(re.findall(rb'<binary\b', raw, re.IGNORECASE))
        raw = cls._BINARY_BLOCK_RE.sub(b'', raw)
        m = cls._XML_ENCODING_BYTES_RE.search(raw[:200])
        encoding = m.group(1).decode('ascii') if m else 'utf-8'
        try:
            text = raw.decode(encoding, errors='replace')
        except LookupError:
            text = raw.decode('utf-8', errors='replace')
        return len(cls._SPACE_RE.sub('', cls._TAG_RE.sub('', text))), images

    def _dedup_by_content(
        self,
        books: List[CompilationBook],
        duplicate_paths: List[Path],
        similarity_threshold: float = 0.85,
        compare_chars: int = 2000,
    ) -> List[CompilationBook]:
        """Убрать книги, чьё открывающее содержимое совпадает с другой книгой группы.

        Алгоритм двухфазный:
          1. Параллельное чтение первых 64 КБ всех файлов (ThreadPoolExecutor).
          2. Хэш-фильтр: одинаковый hash(text) → ratio=1.0, SequenceMatcher не нужен.
             Разные хэши → SequenceMatcher только если тексты достаточно длинные.

        Из пары дублей оставляем книгу с более конкретной позицией в серии
        (ненулевой subseries-компонент sort_key[2] или sort_key[3]). При равной
        конкретности — больший по размеру файл (вероятный сборник).
        """
        from concurrent.futures import ThreadPoolExecutor
        from difflib import SequenceMatcher

        if len(books) < 2:
            return books

        # Уже распознанные precompile-файлы (volume_label="N-M") исключаем:
        # их начало совпадает с томом 1 по определению — удалять том 1 нельзя.
        _RANGE_VL = re.compile(r'^\d+\s*[-–—]\s*\d+$')
        eligible = [b for b in books if not _RANGE_VL.match(b.volume_label or '')]
        if len(eligible) < 2:
            return books

        # ── Фаза 1: параллельное чтение файлов ────────────────────────────────
        workers = min(8, len(eligible))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            texts = list(pool.map(
                lambda b: self._extract_opening_text(b, compare_chars),
                eligible,
            ))
        opening = {id(b): t for b, t in zip(eligible, texts)}
        # Хэш для быстрого отсева идентичных пар
        hashes  = {id(b): hash(opening[id(b)]) for b in eligible}

        def _specificity(b: CompilationBook) -> int:
            sk = b.sort_key
            # sk[0]==0 — единственный уровень, где sk[1:] несёт РЕАЛЬНУЮ позицию в
            # серии (см. _determine_sort_key). На других уровнях sk[1] — год
            # ('title_date'/'publish_date', sk[0]==2/3) или вообще не задан
            # (ambiguous, sk[0]==9) — это не позиция и не должно давать
            # приоритет: год издания 2013 в sk[1] иначе ошибочно выигрывал бы у
            # книги без определённой позиции, хотя оба файла одинаково не
            # имеют доказанного места в серии.
            if sk[0] != 0:
                return 0
            # Прямая arc-позиция (sk[1]>0) предпочтительнее косвенной (sk[1]=0, sk[2]>0).
            # «Спасатель 1» (0,1,0,0) конкретнее чем «01_Книга» (0,0,1,0).
            if len(sk) > 1 and sk[1] > 0:
                return 3  # прямая позиция — максимальный приоритет
            return (1 if len(sk) > 2 and sk[2] != 0 else 0) + (1 if len(sk) > 3 and sk[3] != 0 else 0)

        TEXT_TIE = 0.01        # тексты в пределах 1% — одно и то же издание по содержанию
        ILLUSTRATED_MIN = 10   # «заметно больше иллюстраций» — не обложка-другая

        def _file_size(b: CompilationBook) -> int:
            # Объём ТЕКСТА в символах без пробелов: без встроенных <binary> (иллюстраций) —
            # иначе файл с картинками побеждал бы файл с реально бОльшим текстом
            # (тот же роман плюс дополнительная повесть) из-за веса base64 — и
            # без разметки. Именно символы, не байты: русская буква в UTF-8
            # занимает 2 байта, в windows-1251 — 1, и тот же текст в UTF-8
            # «весил» бы почти вдвое больше. Реальный случай (Большаков Валерий,
            # «Закон меча», том 1): издание 2008 года в 1251 и переиздание 2016
            # года в UTF-8 — побеждала кодировка, а не содержимое; издание в 1251
            # с дополнительной повестью проиграло бы более короткому в UTF-8 и
            # удалилось вместе с повестью. Та же ошибка ложно срабатывала в
            # защите «проигравший заметно крупнее» ниже (1,9× на одинаковом тексте).
            # Пробелы, переносы и отступы разметки не считаются: у того же тома
            # 2008 года их было больше, и по символам с пробелами он ложно
            # «перевешивал» переиздание, в котором на деле больше слов.
            return _measure(b)[0]

        _measured: Dict[int, Tuple[int, int]] = {}

        def _measure(b: CompilationBook) -> Tuple[int, int]:
            """(объём текста в символах без пробелов, число иллюстраций <binary>)."""
            if id(b) not in _measured:
                _measured[id(b)] = self._text_volume(b.abs_path)
            return _measured[id(b)]

        REVISION_OVERLAP = 0.3  # доля общих 6-словных фрагментов у редакций одной книги
        def _shingle_overlap(a: CompilationBook, b: CompilationBook) -> float:
            sa, sb = self._shingle_sets(self._text_shingles(a.abs_path), self._text_shingles(b.abs_path))
            if not sa or not sb:
                return 0.0
            return len(sa & sb) / min(len(sa), len(sb))

        def _keep_a(a: CompilationBook, b: CompilationBook) -> bool:
            """Из двух изданий одного текста оставить a? Больше текста — лучше;
            но при практически равном тексте (±1%) — издание с заметно бОльшим
            числом иллюстраций. Реальный случай: Безбашенный, «Античная
            наркомафия-8 (иллюстр)» — 226 иллюстраций при том же тексте, что и
            у издания без них (разница 0,05%); раньше оно оставалось лишь
            случайно — UTF-8 против 1251 по байтам (см. _file_size)."""
            (ta, ia), (tb, ib) = _measure(a), _measure(b)
            if max(ta, tb) and abs(ta - tb) <= TEXT_TIE * max(ta, tb) and abs(ia - ib) >= ILLUSTRATED_MIN:
                return ia > ib
            return ta >= tb

        # ── Фаза 2: попарное сравнение ─────────────────────────────────────────
        to_remove: set = set()
        for i, book_a in enumerate(eligible):
            if id(book_a) in to_remove:
                continue
            text_a = opening[id(book_a)]
            if not text_a:
                continue
            for book_b in eligible[i + 1:]:
                if id(book_b) in to_remove:
                    continue
                text_b = opening[id(book_b)]
                if not text_b:
                    continue
                # Книги с разными однозначными позициями в серии не могут быть
                # дубликатами — у них просто совпадает общий пролог/эпиграф.
                # Пример: «Китамар 1» и «Китамар 2» оба начинаются одной фразой.
                _pa, _pb = book_a.sort_key, book_b.sort_key
                if (_pa[0] == 0 and _pb[0] == 0
                        and _pa[1] != 0 and _pb[1] != 0
                        and _pa[1] != _pb[1]):
                    continue
                # Хэш-фильтр: одинаковые хэши → ratio=1.0 без SequenceMatcher
                if hashes[id(book_a)] == hashes[id(book_b)]:
                    ratio = 1.0
                else:
                    # real_quick_ratio() и quick_ratio() — верхние оценки
                    # ratio(): ниже порога — и ratio() ниже, считать его не
                    # нужно (на авторе с 278 файлами отсекает ~половину пар;
                    # ratio — основное время поиска групп).
                    matcher = SequenceMatcher(None, text_a, text_b)
                    if (matcher.real_quick_ratio() < similarity_threshold
                            or matcher.quick_ratio() < similarity_threshold):
                        ratio = 0.0
                    else:
                        ratio = matcher.ratio()
                if ratio < similarity_threshold:
                    # Баг №138: «Сармат. Кофе на крови» (2004) и «Сармат.
                    # Группа первая, резус положительный» (2010) — одна книга
                    # в другой редакции: начало переписано, сравнение первых
                    # 2000 символов её не ловило, и обе оставались томом 1.
                    # Для книг на ОДНОЙ позиции серии сверяем текст целиком:
                    # у редакций одной книги ~половина 6-словных фрагментов
                    # общая, у разных книг — ноль.
                    if not (_pa[0] == 0 and _pb[0] == 0 and _pa[1] != 0
                            and _pa[1:] == _pb[1:]):
                        continue
                    overlap = _shingle_overlap(book_a, book_b)
                    if overlap < REVISION_OVERLAP:
                        continue
                    ratio = overlap
                # Похожи: решаем, какую оставить.
                # Приоритет 1: точность позиции в серии (прямой arc > косвенный subseries).
                # Приоритет 2 (тайбрейкер): размер файла — больший файл содержит больше текста.
                spec_a, spec_b = _specificity(book_a), _specificity(book_b)
                if spec_a != spec_b:
                    loser = book_b if spec_a > spec_b else book_a
                    winner = book_a if loser is book_b else book_b
                    # Совпадение первых compare_chars символов означает лишь общее начало
                    # (тот же первый том), а не идентичность всего содержимого. Если
                    # "проигравший" заметно крупнее победителя — это, скорее всего,
                    # нераспознанный сборник из нескольких книг (напр. содержит ещё и
                    # том другого автора по общей вселенной), а не переформатированный
                    # дубликат одного и того же тома. Не удаляем — рискуем потерять
                    # уникальный контент, которого больше нигде в библиотеке нет.
                    if _file_size(loser) > _file_size(winner) * 1.6:
                        continue
                else:
                    loser = book_b if _keep_a(book_a, book_b) else book_a
                to_remove.add(id(loser))
                duplicate_paths.append(loser.abs_path)
                self._log(
                    f"  ≈ Контент-дубликат (ratio={ratio:.2f}): "
                    f"{loser.abs_path.name} → удаляется в пользу "
                    f"{'другого' if loser is book_b else book_a.abs_path.name}"
                )
                if id(book_a) in to_remove:
                    break

        return [b for b in books if id(b) not in to_remove]

    # Хвостовые пометки источника/издания, не являющиеся частью самого
    # названия: "[СИ]", "(СИ)", "[litres]", "(ЛП)" и т.п. — та же логика,
    # что и в passes/pass2_filename.py при сравнении title с автором.
    _TITLE_NOISE_RE = re.compile(r'(?:\s*(?:\[[^\[\]]*\]|\([^()]*\)))+\s*$')

    @classmethod
    def _strip_title_noise(cls, title: str) -> str:
        """Убрать хвостовые пометки источника перед сравнением названий."""
        return cls._TITLE_NOISE_RE.sub('', title).strip()

    # Хвостовой маркер "Часть N"/"Part N"/"Том N"/"Книга N" (римские и арабские
    # цифры) — когда одна и та же книга переиздана разбитой на части, каждая
    # часть в имени/title получает этот суффикс, а цельное издание — нет.
    # Баг №60: "Шапка Мономаха" (цельная книга, том 4) и "Шапка Мономаха.
    # Часть I" (тот же том 4, но только первая половина переиздания) —
    # без снятия суффикса их title считались РАЗНЫМИ книгами с совпавшим
    # номером тома (см. _dedup_by_position), и обе попадали в компиляцию.
    _TITLE_PART_SUFFIX_RE = re.compile(
        r'[.\s]+(?:Часть|Part|Том|Vol\.?|Книга|Book)\s+(?:[IVXLCDM]+|\d+)\s*$',
        re.IGNORECASE,
    )

    @classmethod
    def _strip_title_part_suffix(cls, title: str) -> str:
        """Убрать хвостовой маркер "Часть N" и т.п. перед сравнением названий
        книг, делящих одну позицию в серии (см. _dedup_by_position)."""
        stripped = cls._TITLE_PART_SUFFIX_RE.sub('', title).strip()
        return stripped or title

    def _dedup_by_position(
        self,
        books: List[CompilationBook],
        duplicate_paths: List[Path],
    ) -> List[CompilationBook]:
        """Убрать книги-дубликаты с одинаковой позицией тома.

        После title-дедупликации может остаться несколько книг с одним и тем же
        sort_key на уровне 0 (series_number) или 1 (filename number).  Из таких
        дублей оставляем первую по алфавиту (det. выбор), остальные идут в
        duplicate_paths.

        Книги с ambiguous sort_key (уровень 9) из этого фильтра исключены —
        для них позиция неизвестна, они останутся до проверки order_determined.
        """
        # Для книг с одинаковой позицией тома оставляем наиболее свежую версию.
        # Для книг с одинаковой позицией тома выбираем наиболее свежую версию.
        # Критерии (по убыванию надёжности):
        #   1. Дата из тега <date> в title-info FB2 — самый достоверный признак
        #   2. Явные ключевые слова "свежести" в имени файла или title
        #   3. Алфавитный порядок пути (детерминированный fallback)
        _FRESH_KEYWORDS = re.compile(
            r'новый?\s+вариант|новая?\s+редакц|переработан|updated?|revision|new\s+ver',
            re.IGNORECASE | re.UNICODE,
        )

        # Предвычисляем для каждой книги набор значимых слов stem (без ведущего числа)
        def _stem_words(book: CompilationBook) -> set:
            # Снимаем ведущий числовой префикс с любым разделителем: N. N- N_ N–
            s = re.sub(r'^\d+\s*[.\-–—_]\s*', '', plain_stem(book.abs_path))
            return {w.lower() for w in re.split(r'\W+', s) if len(w) >= 3}

        _all_stem_words = [_stem_words(b) for b in books]

        def _naming_fit(book: CompilationBook) -> int:
            """Число других книг группы, разделяющих ≥1 значимое слово со stem этой книги."""
            bw = _stem_words(book)
            if not bw:
                return 0
            return sum(1 for ow in _all_stem_words if len(bw & ow) >= 1)

        def _struct_prefix(book: CompilationBook) -> str:
            """Структурный «подпись» файла для определения когерентного набора.

            Два файла когерентны, если их _struct_prefix совпадает:
            - «1_Спасатель» и «2_Спасатель» → оба дают sep='_' (нормализуем цифру)
            - «Шалашов, Ковальчук. Воля императора 1.» и «...2.» → оба дают
              'Шалашов, Ковальчук. Воля императора'
            - Файл без структуры → возвращаем уникальный stem, cohesion=0.
            """
            stem = plain_stem(book.abs_path)
            # Случай 1: файл начинается с числа (NN_ или NN-) → нормализуем до разделителя
            m = re.match(r'^\d+\s*([._\-])', stem)
            if m:
                return '\x00sep:' + m.group(1)  # уникальный тег, не путается с именами
            # Случай 2: автор-префикс с номером серии внутри
            series_root = ''
            if book.record and book.record.proposed_series:
                series_root = book.record.proposed_series.split('\\')[0].strip()
            if series_root:
                pat = re.escape(series_root) + r'\s+\d'
                m2 = re.search(pat, stem, re.IGNORECASE)
                if m2:
                    return stem[:m2.start() + len(series_root)].rstrip()
            return stem  # нет структуры — уникальная строка, cohesion=0

        _all_prefixes = [_struct_prefix(b) for b in books]

        def _naming_cohesion(book: CompilationBook) -> int:
            """Число других книг группы с тем же структурным префиксом."""
            pfx = _struct_prefix(book)
            if pfx == plain_stem(book.abs_path):
                return 0  # нет структуры
            return sum(1 for p in _all_prefixes if p == pfx) - 1

        def _book_freshness(book: CompilationBook):
            """Ключ сортировки: чем свежее и ближе к паттерну группы — тем меньше (идёт первым)."""
            # 0. Когерентность именного набора: файл из одной «партии» (тот же разделитель N_/N.)
            #    предпочитается перед файлом из другой партии — даже если у второго год новее.
            #    Пример: «1_Спасатель. Злой город.» и «2_Спасатель-2» оба с '_' → cohesion=1;
            #             «1. Спасатель (2018)» с '.' → cohesion=0 → проигрывает.
            cohesion_key = -_naming_cohesion(book)

            # 1. Схожесть названия с другими книгами группы (больше = лучше = меньший ключ)
            fit_key = -_naming_fit(book)

            # 2. Год из FB2 <date> (title-info) — только год, без месяца/дня.
            # <date> в title-info описывает год НАПИСАНИЯ произведения — общее
            # свойство самого текста, поэтому у двух изданий одной и той же
            # книги он обычно совпадает буквально. Сравнивать нужно именно
            # год: если брать дату целиком как есть, два файла с ОДИНАКОВЫМ
            # годом, но разной точностью записи в исходном XML (один хранит
            # только "2015", другой — "2015-01-01", т.к. атрибут value у него
            # заполнен) дают кортежи РАЗНОЙ длины — (-2015,) и (-2015,-1,-1) —
            # и Python сравнивает их как -2015 < -2015 при равном префиксе:
            # короткий кортеж лексикографически меньше длинного, так что менее
            # точная запись побеждала бы как "более свежая", хотя даты на
            # самом деле идентичны (реальный случай: Иторр Кайл, "Золотая
            # лихорадка" — обе версии написаны в 2015-м, но у переиздания 2018
            # года <date value="2015-01-01"> точнее прежнего <date value="">,
            # из-за чего именно САМИЗДАТОВСКАЯ версия 2015 года ошибочно
            # обгоняла официальное переиздание 2018 года). При равном годе
            # решение отдаётся следующим критериям (год из имени файла и т.д.).
            date_str = self._extract_date_from_fb2(book.abs_path) or ''
            date_year = date_str.split('-', 1)[0] if date_str else ''
            date_key = (-int(date_year),) if date_year.isdigit() else (0,)

            # 3. Ключевые слова в имени/названии
            text = f"{plain_stem(book.abs_path)} {book.record.file_title or ''}"
            kw_key = 0 if _FRESH_KEYWORDS.search(text) else 1

            # 4. Одиночная книга имеет приоритет над многотомной предкомпиляцией.
            _ft = book.record.file_title or ''
            multi_key = 1 if len(re.findall(r'\.\s+[А-ЯЁA-Z]', _ft)) >= 2 else 0

            # 5. Год из имени файла (например "- 2022" → свежее 2018, "(2022)" —
            # тоже частый формат, скобка перед годом должна распознаваться так же).
            year_m = re.search(r'[-–\s(](\d{4})\b', plain_stem(book.abs_path))
            year_key = -int(year_m.group(1)) if year_m else 0

            return (cohesion_key, fit_key, date_key, kw_key, multi_key, year_key, str(book.abs_path))

        sorted_books = sorted(books, key=_book_freshness)
        seen_positions: Dict[Tuple, CompilationBook] = {}
        result: List[CompilationBook] = []
        for book in sorted_books:
            level = book.sort_key[0]
            if level == 0:
                pos_key = book.sort_key  # (0, num, 0)
                if pos_key not in seen_positions:
                    seen_positions[pos_key] = book
                    result.append(book)
                else:
                    # Одинаковый номер в серии — проверяем title.
                    # Если названия разные (издатель присвоил один номер двум разным книгам)
                    # — оставляем обе, не считаем дублем.
                    #
                    # Перед сравнением убираем хвостовые пометки источника
                    # ("[СИ]", "(СИ)", "[litres]" и т.п. — та же логика, что в
                    # pass2_filename.py) — иначе одна и та же книга, выложенная
                    # автором и на Самиздате, и в издательской версии, ложно
                    # считается двумя разными книгами с совпавшим номером тома
                    # (реальный случай: Иторр Кайл, "Зелёный луч" — "Золотая
                    # лихорадка" т.3 и "Золотая лихорадка [СИ]" т.3 обе
                    # попадали в компиляцию как разные тома).
                    existing = seen_positions[pos_key]
                    existing_title = _norm_key(self._strip_title_part_suffix(self._strip_title_noise(
                        existing.record.file_title or plain_stem(existing.abs_path))))
                    this_title = _norm_key(self._strip_title_part_suffix(self._strip_title_noise(
                        book.record.file_title or plain_stem(book.abs_path))))
                    if existing_title != this_title:
                        result.append(book)  # разные книги с одним номером — берём обе
                    else:
                        duplicate_paths.append(book.abs_path)
            else:
                result.append(book)
        return result

    def _determine_sort_key(
        self, rec, abs_path: Path
    ) -> Tuple[Tuple, str, bool, str]:
        """Многоуровневое определение порядка книги.

        Returns:
            (sort_key_tuple, source_name, is_ambiguous, volume_label)
            volume_label — отображаемый номер/диапазон: "1", "1-3", "2021" и т.п.
        """
        stem = plain_stem(rec.file_path)


        # Источник А: series_number из FB2-метаданных.
        # Пропускаем для подсерий (proposed_series содержит '\') — там series_number
        # относится к родительской серии и не отражает позицию внутри подсерии.
        #
        # ВАЖНО: series_number берётся ТОЛЬКО если metadata_series соответствует
        # proposed_series. Если в FB2 указана другая серия (например, "Викинг" вместо
        # "Варяг"), её порядковый номер не имеет смысла для текущей серии.
        is_subseries = '\\' in (rec.proposed_series or '')
        sn = (rec.series_number or '').strip()

        # Ранняя детекция EBLO-скомпилированных подсерий: «... (ч. N в K книгах)»
        # Такой файл — предкомпиляция внутреннего диапазона 1-K дуги N.
        # Возвращаем arc-позицию N как sort_key[1] и «1-K» как volume_label,
        # чтобы find_groups распознал его как precompiled и почистил исходники.
        if is_subseries:
            _inner_comp_m = re.search(r'\(ч\.\s*(\d+)\s+в\s+(\d+)\s+книгах\)', stem)
            if _inner_comp_m:
                _arc_n = int(_inner_comp_m.group(1))
                _k = int(_inner_comp_m.group(2))
                if 0 < _arc_n < 1900 and _k > 1:
                    return (0, _arc_n, 0, 0), 'inner_precompilation', False, f'1-{_k}'

        # Исключение: filename_named_arc — series_number это ГЛОБАЛЬНАЯ позиция тома
        # (выставлена нашим же кодом в _detect_named_arcs), не позиция в подсерии.
        # Используем напрямую, минуя обычную subseries-логику.
        #
        # ИСКЛЮЧЕНИЕ ИЗ ИСКЛЮЧЕНИЯ: гостевой под-цикл из НЕСКОЛЬКИХ книг в
        # ОДНОМ родительском слоте (напр. Роллинс Джеймс / "Отряд «Сигма»"
        # 08 — вся тетралогия "Такер Уэйн" занимает позицию 8, но это её
        # ЧЕТЫРЕ РАЗНЫЕ книги, не одна). series_number у всех книг подсерии
        # ОДИНАКОВ — если использовать его как sort_key[1] напрямую (как
        # для одиночного гостя), все 4 получают ОДИНАКОВЫЙ sort_key и
        # схлопываются в одну позицию через dedup-по-контенту (docs/
        # quality-roadmap.md, баг №37), хотя это не дубли, а разные тома
        # внутри своей мини-серии. Если у стема есть СОБСТВЕННАЯ
        # внутренняя нумерация подсерии ("Такер Уэйн 2" → 2) — кладём её
        # ВТОРЫМ уровнем sort_key (родительский слот 8 остаётся первым
        # уровнем, как и для любой другой книги основной серии) — по
        # запросу пользователя такая подсерия физически сливается с
        # основной серией в один compile-group (см. find_groups()).
        if sn and is_subseries and (rec.series_source or '') == 'filename_named_arc':
            if re.match(r'^\d+$', sn):
                _arc_n = int(sn)
                if _arc_n and _arc_n < 1900:
                    _sub_name = (rec.proposed_series or '').split('\\', 1)[1].strip()
                    _inner_n = 0
                    if _sub_name:
                        # ё/е может расходиться между канонической подсерией
                        # (proposed_series, обычно уже нормализованная) и
                        # исходным именем файла ("Князь Федор" vs "Князь
                        # Фёдор" в стеме) — сравниваем без учёта этой буквы,
                        # иначе поиск номера дуги внутри подсерии молча не
                        # находит совпадение и _inner_n остаётся 0.
                        _inner_m = re.search(
                            re.escape(_sub_name.replace('ё', 'е')) + r'\s+(\d{1,3})\b',
                            stem.replace('ё', 'е'),
                        )
                        if _inner_m:
                            _inner_n = int(_inner_m.group(1))
                    return (0, _arc_n, _inner_n, 0), 'series_number', False, sn

        # Дробный sn вида «8.1», «8.2» или «0.1», «0.2» — позиция внутри тома/пролога.
        # Создаётся _detect_named_arcs или правилом 1.5 из дробного префикса имени файла.
        # sort_key: (0, major, minor, 0) — встраивается между целыми позициями.
        # Применяем для любого источника (не только filename_named_arc), т.к.
        # дробный sn может быть извлечён из префикса файла «0.1. Заголовок.fb2».
        if sn and not is_subseries:
            _frac_m = re.match(r'^(\d+)\.(\d+)$', sn)
            if _frac_m:
                _major = int(_frac_m.group(1))
                _minor = int(_frac_m.group(2))
                if _major < 1900:  # 0 допустим (пролог), проверяем только потолок
                    return (0, _major, _minor, 0), 'series_number', False, sn

        if sn and not is_subseries:
            meta_s = (rec.metadata_series or '').strip().lower().replace('ё', 'е')
            prop_s = (rec.proposed_series or '').strip().lower().replace('ё', 'е')
            # Слова proposed_series длиной ≥ 3 (ключевые слова серии)
            prop_words = {w for w in prop_s.split() if len(w) >= 3}
            # series_number применяем только если metadata_series не задана,
            # или совпадает с proposed_series, или содержит хотя бы одно ключевое слово
            # НО: если meta_s содержит значимые слова, которых нет в prop_s,
            # это БОЛЕЕ КОНКРЕТНАЯ серия (подсерия). Её sn — позиция внутри подсерии,
            # а не в proposed_series (umbrella). Пример: proposed="Рубеж",
            # metadata="Сирийский рубеж" → «сирийский» — лишнее слово → не совпадает.
            # Допускаем только нейтральные (сервисные) слова: цикл, серия, сага и т.п.
            _SERIES_NEUTRAL = {'цикл', 'серия', 'сага', 'the', 'series', 'cycle',
                               'трилогия', 'дилогия', 'тетралогия'}
            _meta_words = set(meta_s.split())
            _prop_words_set = set(prop_s.split())
            _extra = _meta_words - _prop_words_set - _SERIES_NEUTRAL
            # Цифры — маркеры позиции, а не содержательные слова серии.
            # «Война великого бога 2» vs «Война великого бога»: «2» не делает серию
            # "более специфичной" в смысле другой подсерии.
            _extra = {w for w in _extra if not w.isdigit()}
            _meta_more_specific = bool(_extra)  # True: meta добавляет значимые слова
            _series_ok = (
                not meta_s
                or meta_s == prop_s
                or bool(prop_words
                        and any(w in meta_s for w in prop_words)
                        and not _meta_more_specific)
            )
            if _series_ok:
                meta_num: Optional[int] = None
                if re.match(r'^\d+$', sn):
                    meta_num = int(sn)
                else:
                    rng = re.match(r'^(\d+)\s*[-–]\s*(\d+)$', sn)
                    if rng:
                        # Диапазон «1-N» в series_number чаще всего означает предкомпиляцию.
                        # Если stem содержит «P (СервисноеСлово)» — P есть позиция в
                        # зонтичной серии, тогда как «1» — позиция внутри подсерии P.
                        # Пример: «Война великого бога 2 (Дилогия)», sn="1-2" →
                        #   P=2 (из имени файла) — правильная позиция в зонтичной серии.
                        #   Если взять meta_num=1, sort_key=(0,1) совпадёт с книгой 1 →
                        #   dedup удалит Дилогию как «дубликат».
                        _sw_terms = '|'.join(
                            re.escape((kw or '').lower())
                            for kw in self._SERIES_WORDS if kw
                        )
                        _sub_cmp = re.search(
                            r'(?<![–—\-\d])(\d{1,4})\s*\((?:' + _sw_terms + r')',
                            stem.lower(),
                        ) if _sw_terms else None
                        meta_num = int(_sub_cmp.group(1)) if _sub_cmp else int(rng.group(1))

                if meta_num is not None:
                    # Паттерн N.M (dot_part) имеет приоритет над series_number:
                    # файлы вида «Расходники 2.3» должны получить sort_key (0,2,3,0)
                    # а не (0,5,0,0) из метаданных, иначе они не попадут в один run
                    # с файлами 1.1, 1.2, 2.1, у которых sn отсутствует.
                    _dp = self._extract_dot_part(stem, rec.file_title or '')
                    if _dp is not None:
                        _dv, _dpt = _dp
                        return (0, _dv, _dpt, 0), 'dot_part', False, f'{_dv}.{_dpt}'

                    # Перекрёстная проверка с именем файла.
                    # Если в stem явно написан другой номер — доверяем файлу,
                    # иначе метаданные могут быть ошибочными (например, sn='1' для тома 2).
                    fn_m = (self._STEM_NUM_RE.match(stem) or self._STEM_NUM_RE.search(stem)
                            or re.search(r'(?:^|[-–\s])(\d{1,4})\.\s+[А-ЯЁA-Z]', stem))
                    if fn_m:
                        fn_num = int(next(g for g in fn_m.groups() if g is not None))
                        # Числа >= 1900 — год в имени файла, не номер тома; игнорируем
                        if fn_num < 1900 and fn_num != meta_num:
                            # Расхождение: проверяем что meta_num не стоит ПОЗЖЕ в стеме.
                            # Иначе "Хоттабыч 1. Позывной Хоттабыч 5" → fn_num=1, meta_num=5,
                            # но "5" есть после "1" → метаданные точнее, не перебиваем.
                            _after_fn = stem[fn_m.end():]
                            if not re.search(r'\b' + str(meta_num) + r'\b', _after_fn):
                                return (0, fn_num, 0, 0), 'filename', False, str(fn_num)
                    # Дополнительная проверка: Roman numeral inline («Том Ⅱ», «Том III» …).
                    # FB2-метаданные нередко хранят series_number="1" для всех томов серии,
                    # тогда как имя файла содержит точный номер в виде римской цифры.
                    _ft2 = rec.file_title or ''
                    _ft2_is_series = bool(_ft2) and _norm_key(_ft2) == _norm_key(rec.proposed_series or '')
                    # Проверяем паттерн «Том N. Часть M» ДО roman_inline —
                    # иначе «Том XII. Часть вторая» даёт roman_inline=12 != meta_num=13
                    # и возвращает (0, 12, 0, 0) без учёта части.
                    # Условие: используем только если vol совпадает с meta_num.
                    # Иначе «Том 7. Часть 2» при sn='08' даёт (0,7,2,0) вместо (0,8,0,0):
                    # «Том 7» описывает структуру внутри тома, а не позицию в серии.
                    _ft_for_part = rec.file_title or ''
                    vp = self._extract_volume_part(_ft_for_part, stem)
                    if vp is not None:
                        vol, part = vp
                        if vol == meta_num:
                            return (0, vol, part, 0), 'volume_part', False, str(vol)
                    roman_inline = self._extract_inline_volume_number(
                        stem if _ft2_is_series else (_ft2 or stem), stem
                    )
                    # Баг №116: «Том V-VI» / «Том VII — VIII» — файл, физически
                    # объединяющий НЕСКОЛЬКО томов. roman_inline выше — только
                    # первое число диапазона (по построению regex); конец
                    # диапазона используем ТОЛЬКО для отображаемого volume_label
                    # ниже — sort_key (позиция/группировка) не трогаем.
                    _roman_range_end = None
                    if roman_inline is not None:
                        _rr = self._extract_inline_volume_range(
                            stem if _ft2_is_series else (_ft2 or stem), stem
                        )
                        if _rr is not None and _rr[0] == roman_inline:
                            _roman_range_end = _rr[1]
                    # Баг №153: «3. … Книга 2. Конвейер душ. Часть 1» — номер
                    # позиции в имени файла, внутренний — последнее ключевое
                    # слово («Часть 1»), а не первое («Книга 2», общее у частей).
                    _innermost = self._innermost_volume_number(
                        stem if _ft2_is_series else (_ft2 or stem), stem
                    )
                    if (_innermost is not None and _roman_range_end is None
                            and self._number_in_stem(meta_num, stem)):
                        if _innermost != meta_num:
                            return (
                                (0, meta_num, _innermost, 0),
                                'series_number_inner_tom',
                                False,
                                f'{meta_num}.{_innermost}',
                            )
                        roman_inline = None
                    if roman_inline is not None and roman_inline != meta_num:
                        # Если meta_num явно присутствует в стеме — доверяем метаданным.
                        # Иначе "Аватар Х. Часть 2" с meta_num=7 даёт roman_inline=2 →
                        # коллизия с книгой 2, хотя "7" есть прямо в имени файла.
                        # Дополнительно проверяем zero-padded вхождение ГДЕ УГОДНО в
                        # стеме, не только в начале: \b6\b не находит "6" в "06"
                        # (нет word boundary внутри числа), а старый anchored-к-началу
                        # regex не находил "04" в "Далин 04 Название" — ведущий номер
                        # тут стоит ПОСЛЕ имени автора, не в самом начале строки (баг
                        # №71, docs/quality-roadmap.md). Lookaround вместо \b работает
                        # в любой позиции стема.
                        _meta_in_stem = bool(
                            re.search(r'\b' + str(meta_num) + r'\b', stem)
                            or re.search(r'(?<!\d)0*' + str(meta_num) + r'(?!\d)', stem)
                        )
                        if not _meta_in_stem:
                            _label_inline = (
                                f'{roman_inline}-{_roman_range_end}' if _roman_range_end
                                else str(roman_inline)
                            )
                            return (0, roman_inline, 0, 0), 'inline_title', False, _label_inline
                        else:
                            # Баг №62: meta_num (внешняя позиция серии) подтверждена в
                            # стеме — обычно ведущий числовой префикс файла ("12. Сфера
                            # Богов том 1.fb2") — а roman_inline это ОТДЕЛЬНОЕ число из
                            # "Том N"/"Часть N" в заголовке, не совпадающее с внешней
                            # позицией. Раз внешняя позиция уже подтверждена в самом
                            # имени файла, roman_inline не альтернативная внешняя
                            # позиция (та ветка уже отработала бы выше) — это номер
                            # ВНУТРЕННЕГО тома этой же внешней позиции: сама часть
                            # серии физически разбита на несколько файлов ("12. Сфера
                            # Богов том 1" — без парного "том 2" рядом, но при его
                            # появлении он получит ТУ ЖЕ внешнюю позицию как отдельный
                            # источник, не meta_num+1 — см. реальный случай "Бойня",
                            # где оба тома НЕ делят одну позицию, а получают разные
                            # sn — там эта ветка не сработает, т.к. meta_num там прямо
                            # совпадает с roman_inline).
                            # Диапазон отображаем от РЕАЛЬНОГО номера тома
                            # (roman_inline="VII"=7), а не от позиции файла
                            # (meta_num=6, она же и так видна как позиция в
                            # общем списке) — иначе «7-8» превратилось бы в
                            # вводящее в заблуждение «6-8».
                            _label_inner = (
                                f'{roman_inline}-{_roman_range_end}' if _roman_range_end
                                else f'{meta_num}.{roman_inline}'
                            )
                            return (
                                (0, meta_num, roman_inline, 0),
                                'series_number_inner_tom',
                                False,
                                _label_inner,
                            )
                    # «Серия N. Подзаголовок. Том M» — meta_num = позиция в серии,
                    # «Том/Книга M» стоит ПОСЛЕ серийного суффикса «N.» → M как secondary.
                    # Пример: «Война великого бога 2. Внутренняя война. Том 1» → (0,2,1,0),
                    #          «Война великого бога 2. Внутренняя война. Том 2» → (0,2,2,0).
                    # Условие: fn_m нашёл meta_num, а TOM-ключевое слово идёт после него.
                    if fn_m:
                        _fn_num_chk = int(next(g for g in fn_m.groups() if g is not None))
                        # Не применяем secondary-check для ведущего числа-префикса
                        # (e.g. «13_Авиатор. Книга 12+1»): там fn_m стоит в позиции 0,
                        # а «Книга N» в остатке описывает тот же том другим способом.
                        # Паттерн применяется только когда число вложено в имя серии
                        # (e.g. «Война великого бога 2. Внутренняя война. Том 1»).
                        _is_leading_prefix = fn_m.start() == 0 and stem[:1].isdigit()
                        if _fn_num_chk == meta_num and not _is_leading_prefix:
                            _stem_nfc = unicodedata.normalize('NFKC', stem)
                            _kw_after = self._VOLUME_KEYWORDS_RE.search(_stem_nfc, fn_m.end())
                            if _kw_after:
                                _kw_n = int(_kw_after.group(1))
                                # Баг №109: то же самое, что и в _extract_inline_
                                # volume_number() — ключевое слово (том/часть/
                                # книга…) может быть частью САМОГО названия, а не
                                # структурным маркером; число после него в этом
                                # случае может оказаться годом издания. Год
                                # всегда ≥1900, ни у одной серии не бывает 500+
                                # томов — та же граница, что и везде в этом файле.
                                # Пропускаем если keyword-число совпадает с meta_num:
                                # в этом случае pass2 уже обновил series_number ← Том M,
                                # поэтому meta_num и _kw_n совпадают — secondary не нужен.
                                if _kw_n != meta_num and _kw_n <= 500:
                                    return (0, meta_num, _kw_n, 0), 'series_number', False, sn
                    # Если meta_num совпадает с числом в конце названия серии,
                    # это arc-номер (напр. "Позывной «Курсант» 2" → arc=2, sn=2).
                    # Реальный номер книги внутри arc ищем в file_title.
                    _series_trailing = re.search(r'\s+(\d{1,4})\s*$', prop_s)
                    if _series_trailing and int(_series_trailing.group(1)) == meta_num:
                        _ft_raw = (rec.file_title or '').strip()
                        _ft_book = re.search(r'[-–—\s]+(\d{1,4})\s*$', _ft_raw)
                        if _ft_book:
                            _book_n = int(_ft_book.group(1))
                            if 0 < _book_n < 1900 and _book_n != meta_num:
                                return (0, _book_n, 0, 0), 'subseries_number', False, str(_book_n)

                    if _roman_range_end and roman_inline == meta_num:
                        # Баг №116: диапазон найден, но конфликта нет (первое
                        # число диапазона совпало с meta_num, ветка выше не
                        # сработала) — «5. Кузнец. Том V-VI» не должно молча
                        # терять «VI»/6 только потому, что «V»/5 и без того
                        # совпало с позицией файла.
                        return (0, meta_num, 0, 0), 'series_number', False, f'{meta_num}-{_roman_range_end}'
                    return (0, meta_num, 0, 0), 'series_number', False, sn

        # When _series_ok is False but series_number was already set by Rule 2 (pass2),
        # trust that value instead of falling through to Source B which can't handle
        # non-digit-prefixed filenames like "Марков-Бабкин. Новый Михаил-8. ...".
        _series_ok_val = _series_ok if (sn and not is_subseries) else True
        if not _series_ok_val and sn and re.match(r'^\d+$', sn):
            fn_num_from_sn = int(sn)
            if fn_num_from_sn < 1900:
                # Баг №174: «N. M часть …» — без этого части 3-4 «Великого похода»
                # (Стариков) вставали на одну позицию 2 без порядка. Только этот
                # шаблон: «Том N. Часть M» здесь давно разбирается правилами
                # внутреннего тома ниже (Савич «Первый», Клеванский).
                _pnp = self._PREFIX_NUM_PART_RE.match(unicodedata.normalize('NFKC', stem))
                if _pnp and int(_pnp.group(1)) == fn_num_from_sn and 1 <= int(_pnp.group(2)) <= 20:
                    return (0, fn_num_from_sn, int(_pnp.group(2)), 0), 'volume_part', False, str(fn_num_from_sn)
                # Баг №62: та же проверка на внутренний том, что и в ветке выше
                # (_series_ok=True) — здесь просто ДРУГАЯ причина, по которой мы
                # доверяем sn напрямую (metadata_series отличается от
                # proposed_series значимым словом — напр. "Вечная Война
                # [Карелин]" против "Вечная Война" — из-за чего _series_ok=False
                # и код никогда не доходил до общей проверки выше). Реальный
                # случай: "12. Сфера Богов том 1.fb2" — fn_num_from_sn=12
                # подтверждён в стеме (ведущий префикс), а "Том 1" в заголовке —
                # отдельное число, номер ВНУТРЕННЕГО тома этой же позиции.
                _inline_tom = self._extract_inline_volume_number(
                    rec.file_title or stem, stem
                )
                # Баг №153: несколько ключевых слов — внутренний том по последнему.
                _innermost = self._innermost_volume_number(rec.file_title or stem, stem)
                if _innermost is not None and self._number_in_stem(fn_num_from_sn, stem):
                    _inline_tom = None if _innermost == fn_num_from_sn else _innermost
                if _inline_tom is not None and _inline_tom != fn_num_from_sn:
                    # Баг №118: приведённый выше комментарий предполагает, что
                    # fn_num_from_sn ВСЕГДА подтверждён в имени файла ("12.
                    # Сфера Богов" — ведущий префикс) — но эта ветка достигается
                    # для ЛЮБОГО sn вида "\d+", включая sn с
                    # series_number_source='metadata' (а не из имени файла
                    # вовсе). Реальный случай (Сухов Лео/Тьма): "Тьма. Том
                    # 3.fb2" — sn=2 взят из <sequence number> (издательский
                    # счётчик КНИГ — "Том 1 и 2" уже книга №1 — а не номер
                    # ТОМА), "2" нигде не встречается в имени файла. Слепое
                    # доверие fn_num_from_sn как "внешней позиции" в этом
                    # случае даёт вводящий в заблуждение sort_key и ложные
                    # "покрыт диапазоном" срабатывания ниже по конвейеру
                    # (find_groups: предкомпиляция «Том 1 и 2» ошибочно считала
                    # «Том 3» уже покрытым и удаляла его как дубликат).
                    # Подтверждаем контракт: fn_num_from_sn — «внешняя позиция»
                    # только если он ДЕЙСТВИТЕЛЬНО присутствует в имени файла
                    # (как и в ветке _series_ok=True выше, см. _meta_in_stem).
                    # Если нет — надёжнее заголовочное число, а не бухгалтерия
                    # издателя, которая может считать что-то совсем другое.
                    _fn_confirmed_in_stem = bool(
                        re.search(r'\b' + str(fn_num_from_sn) + r'\b', stem)
                        or re.search(r'(?<!\d)0*' + str(fn_num_from_sn) + r'(?!\d)', stem)
                    )
                    if _fn_confirmed_in_stem:
                        return (
                            (0, fn_num_from_sn, _inline_tom, 0),
                            'series_number_inner_tom',
                            False,
                            f'{fn_num_from_sn}.{_inline_tom}',
                        )
                    return (0, _inline_tom, 0, 0), 'inline_title', False, str(_inline_tom)
                return (0, fn_num_from_sn, 0, 0), 'series_number', False, sn

        if is_subseries:
            result = self._sort_key_for_subseries(rec, sn, stem)
            if result is not None:
                return result

        # Файл — компиляция всей серии в одну книгу ("Сборник" и т.п. из
        # collection_keywords), а не отдельный том. Источники Б/В/Г ниже все
        # умеют вытащить число прямо из имени файла — но для такого файла
        # ведущее/любое другое число обычно НЕ позиция в этой серии (напр.
        # "5. Отдел 15-К. Сборник.fb2" — 5-й файл в папке "Сборники" среди
        # РАЗНЫХ сборников автора, не 5-я книга серии "Отдел 15-К"). Ложная
        # числовая позиция ломает проверку "серия завершена?": группа {1,2,3}
        # выглядит незавершённой (есть "том 5"), и вместо "Трилогия" в имени
        # получается "т. 1-3". Пропускаем Б/В/Г — файл провалится до
        # даты/order_ambiguous и не будет мешать нумерации сиблингов.
        _is_collection_file = False
        if self.collection_keywords:
            _stem_lower = stem.lower().replace('ё', 'е')
            _title_lower = (rec.file_title or '').lower().replace('ё', 'е')
            _is_collection_file = (
                contains_any_keyword(_stem_lower, self.collection_keywords)
                or contains_any_keyword(_title_lower, self.collection_keywords)
            )

        # Баг №109 (продолжение, по решению пользователя: приквелы/рассказы
        # без собственной позиции просто остаются отдельными файлами, не
        # сливаются с серией) — если сам stem содержит буквальное имя серии
        # (proposed_series), число ВНУТРИ этого фрагмента — часть названия
        # серии (напр. "Миры Крадущегося 2. Ветер и искры" — "2" это номер
        # МИРА, не позиция книги), а не позиция самой книги. Реальный
        # случай: файл без своей позиции, переименованный синхронизацией в
        # "Автор - <Серия>. <Заголовок>.fb2", при повторном скане ложно
        # получал sort_key из числа, встроенного в САМО имя серии — два
        # разных приквела получали ОДИНАКОВУЮ ложную позицию и терялись
        # при дедупликации как "дубликаты". Маскируем текст серии (той же
        # длины — не сдвигает позиции для секций ниже, использующих
        # stem[num_m.end():]) перед поиском числа.
        _series_for_mask = (rec.proposed_series or '').strip()
        _stem_for_num_search = stem
        if _series_for_mask and _series_for_mask in stem:
            _stem_for_num_search = stem.replace(_series_for_mask, '\x00' * len(_series_for_mask))

        # Источник Б: число в начале/конце имени файла.
        # При многоуровневой нумерации ("Серия N. Подсерия M. ... Том K") извлекаем
        # secondary и tertiary, чтобы избежать коллизий sort_key между подсериями.
        num_m = None if _is_collection_file else (
            self._STEM_NUM_RE.match(_stem_for_num_search)
            or self._STEM_NUM_RE.search(_stem_for_num_search)
            or re.search(
                r'(?:^|[-–\s])(\d{1,4})\.\s+[А-ЯЁA-Z]', _stem_for_num_search
            )
        )
        if num_m:
            num = int(next(g for g in num_m.groups() if g is not None))
            # Числа >= 1900 — скорее всего год в имени файла, не номер тома.
            if num < 1900:
                # Пробуем извлечь secondary и tertiary из остатка stem.
                # Сначала проверяем диапазон "N-M" (подсерия покрывает несколько томов).
                # Пример: «Брия 1. Книга Длинного Солнца 1-2. Литания» → num=1, _rest содержит "1-2."
                # secondary=1 (lo диапазона), volume_label="1-2" (для get_hi = 2).
                _rest = stem[num_m.end():]
                secondary = 0
                volume_label = str(num)
                _range_sec_m = re.search(
                    r'(?<!\d)(\d{1,4})\s*[-–—]\s*(\d{1,4})\s*[.\s]', _rest
                )
                if _range_sec_m:
                    _rlo = int(_range_sec_m.group(1))
                    _rhi = int(_range_sec_m.group(2))
                    if _rlo < 1900 and _rhi < 1900 and _rhi > _rlo:
                        secondary = _rlo
                        volume_label = f'{_rlo}-{_rhi}'
                        _rest = _rest[_range_sec_m.end():]
                if not secondary:
                    _sec_m = re.search(r'(?<![\d\-–—])(\d{1,4})\s*\.', _rest)
                    if _sec_m:
                        _sc2 = int(_sec_m.group(1))
                        if _sc2 < 1900:
                            secondary = _sc2
                            _rest = _rest[_sec_m.end():]
                if not secondary:
                    # Десятичный суффикс: «14.1 Название» → stem начинается с «N.M».
                    # _STEM_NUM_RE поглотил «N.», оставив «M Название» в _rest без точки.
                    # Проверяем прямо в стеме (не в _rest) чтобы не захватить «5. 10 лет».
                    _stem_dec_m = re.match(r'^\d{1,4}\.(\d{1,2})\b', stem)
                    if _stem_dec_m:
                        _sc3 = int(_stem_dec_m.group(1))
                        if 1 <= _sc3 <= 19:
                            secondary = _sc3
                            _rest = stem[_stem_dec_m.end():]
                # Ищем tertiary только в остатке стема (_rest), не в полном стеме.
                # Передача stem как fallback приводит к двойному счёту:
                # "Цикл «Ермак». Том 1" → num=1 из " 1$", _rest="", но stem содержит
                # "Том 1" → tertiary=1, итог sk=(0,1,0,1) вместо (0,1,0,0).
                tertiary = self._extract_inline_volume_number(_rest, '') or 0
                if secondary or tertiary:
                    return (0, num, secondary, tertiary), 'filename', False, volume_label
                return (0, num, 0, 0), 'filename', False, str(num)

        # Источник В: диапазон томов в скобках внутри stem — «(Серия 1-3)», «(4-6)»
        # Используем MIN как позицию сортировки: файл (1-3) → 1, файл (4-6) → 4
        range_m = None if _is_collection_file else re.search(
            r'\((?:[^()]*?\s)?(\d{1,4})\s*[-–—]\s*(\d{1,4})\)', stem
        )
        if range_m:
            lo, hi = range_m.group(1), range_m.group(2)
            return (0, int(lo), 0, 0), 'filename_range', False, f'{lo}-{hi}'

        # Источник Г: ключевое слово внутри title/stem («Свиток 1», «Том 3» …)
        # Если file_title совпадает с именем серии — он не несёт информации о конкретном
        # томе (например, «Тысяча и одна ночь. В 12 томах» для всех 12 файлов).
        # В таком случае используем только stem, где есть реальный номер тома.
        _ft = rec.file_title or ''
        _proposed = getattr(rec, 'proposed_series', '') or ''
        _ft_is_series = bool(_ft) and _norm_key(_ft) == _norm_key(_proposed)

        # Паттерн N.M (том.часть) — проверяем первым, до других inline-методов.
        # Пример: «Расходники 1.2_Название» → том=1, часть=2.
        dp = None if _is_collection_file else self._extract_dot_part(stem, _ft or '')
        if dp is not None:
            vol, part = dp
            return (0, vol, part, 0), 'dot_part', False, f'{vol}.{part}'

        # Проверяем паттерн «Том N. Часть M» до общего inline-поиска,
        # чтобы «Часть» не интерпретировалась как ключевое слово тома.
        vp = None if _is_collection_file else self._extract_volume_part(_ft or stem, stem)
        if vp is not None:
            vol, part = vp
            return (0, vol, part, 0), 'volume_part', False, str(vol)

        inline = None if _is_collection_file else self._extract_inline_volume_number(
            stem if _ft_is_series else (_ft or stem), stem
        )
        if inline is not None:
            return (0, inline, 0, 0), 'inline_title', False, str(inline)

        # Уровень 3: дата из FB2 title-info
        year = self._extract_year_from_fb2(abs_path, section='title-info')
        if year:
            return (2, year, 0, 0), 'title_date', False, str(year)

        # Уровень 4: дата из publish-info
        year = self._extract_year_from_fb2(abs_path, section='publish-info')
        if year:
            return (3, year, 0, 0), 'publish_date', False, str(year)

        # Порядок не определён
        return (9, 0, 0, 0), 'unknown', True, ''

    def _sort_key_for_subseries(
        self, rec, sn: str, stem: str
    ) -> Optional[Tuple]:
        """Подсерия: позиция (primary=родитель, secondary=подсерия, tertiary=том).

        Пример: «Остен Ард 3\\Последний 1\\Корона. Том 1» → (0, 3, 1, 1).
        Возвращает sort_key tuple если удалось определить позицию, иначе None.
        """
        # primary: номер родительской серии из proposed_series или из стема
        _root_part = (rec.proposed_series or '').split('\\')[0].strip()
        _parent_num_m = re.search(r'\s(\d{1,4})\s*$', _root_part)
        if _parent_num_m:
            parent_num = int(_parent_num_m.group(1))
        else:
            _root_re = re.compile(re.escape(_root_part) + r'\s+(\d{1,4})', re.IGNORECASE | re.UNICODE)
            _root_m = _root_re.search(stem)
            _c = int(_root_m.group(1)) if _root_m else 0
            parent_num = _c if _c and _c < 1900 else 0
        # Если корень не дал числа — пробуем ведущее число ПОДСЕРИИ:
        # «Отзвуки серебряного ветра\1. Мы — были!» → '1' из начала подсерии.
        if not parent_num and '\\' in (rec.proposed_series or ''):
            _sub_leading_part = (rec.proposed_series or '').split('\\', 1)[1].strip()
            _sub_lead_m = re.match(r'^(\d{1,4})[.\s]', _sub_leading_part)
            if _sub_lead_m:
                _pl = int(_sub_lead_m.group(1))
                if _pl < 1900:
                    parent_num = _pl
            elif re.match(r'^([А-ЯЁ])\.\s', _sub_leading_part):
                # Кириллическая буквенная нумерация: А.=1, Б.=2, В.=3 … (без Ё)
                _CYR_ORD = 'АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ'
                _letter = _sub_leading_part[0].upper()
                _idx = _CYR_ORD.find(_letter)
                if _idx >= 0:
                    parent_num = _idx + 1

        # secondary: номер подсерии внутри позиции родителя
        sub_ordinal = 0
        subseries_name = (rec.proposed_series or '').split('\\')[-1].strip()
        if subseries_name:
            # ё/е: имя подсерии в proposed_series нормализовано («Темные
            # искусства»), а в имени файла — как есть («Тёмные искусства 1»).
            def _yo(s: str) -> str:
                return s.replace('ё', 'е').replace('Ё', 'Е')
            _sub_re = re.compile(
                re.escape(_yo(subseries_name)) + r'\s+(\d{1,4})',
                re.IGNORECASE | re.UNICODE,
            )
            _sm = _sub_re.search(_yo(stem)) or _sub_re.search(_yo(rec.file_title or ''))
            if _sm:
                _sc = int(_sm.group(1))
                if _sc < 1900:
                    sub_ordinal = _sc

        # tertiary: номер тома внутри подсерии («Том N», «Книга N»)
        inline = self._extract_inline_volume_number(rec.file_title or stem, stem) or 0

        # Fallback для подсерий без числа в корне: ведущее число stem — позиция подсерии.
        if not parent_num and not sub_ordinal and not inline:
            _fn_m = self._STEM_NUM_RE.match(stem)
            if _fn_m:
                _fn_n = int(next(g for g in _fn_m.groups() if g is not None))
                if _fn_n and _fn_n < 1900:
                    sub_ordinal = _fn_n

        # Fallback когда parent_num известен (из «N. Подсерия») но позиция внутри
        # подсерии не определена: ведущее число stem («1. Название») = sub_ordinal.
        # Пример: «Мир\3. Хикки» + файл «1. Чертова дюжина.fb2» → sub_ordinal=1.
        if parent_num and not sub_ordinal and not inline:
            _fn_m = self._STEM_NUM_RE.match(stem)
            if _fn_m:
                _fn_n = int(next(g for g in _fn_m.groups() if g is not None))
                # Ведущая цифра имени файла — позиция файла ВНУТРИ дуги (папки).
                # Она валидна даже если совпадает с номером самой дуги (parent_num) —
                # это просто совпадение цифр, а не признак «числа не найдено».
                # Пример: дуга "2. Мы — есть!" содержит "2. Вера.fb2" — сам файл
                # действительно второй в дуге, хотя его цифра совпадает с parent_num.
                if _fn_n and _fn_n < 1900:
                    sub_ordinal = _fn_n

        # Метаданные как fallback для sub_ordinal
        if not sub_ordinal and not inline and sn:
            meta_s_low = (rec.metadata_series or '').strip().lower().replace('ё', 'е')
            sub_name_low = subseries_name.lower().replace('ё', 'е')
            if meta_s_low and sub_name_low and (
                meta_s_low == sub_name_low
                or meta_s_low in sub_name_low
                or sub_name_low in meta_s_low
            ):
                if re.match(r'^\d+$', sn):
                    sub_ordinal = int(sn)

        # Баг №107: ни корень («Мир N»), ни имя подсерии («Герой крайних
        # рубежей N») не нашли позицию в стеме/заголовке — типичный случай,
        # когда файлы называются аббревиатурой подсерии («ГКР-N.», а не
        # «Герой крайних рубежей N»). `inline` в этой ситуации мог поймать
        # ложный сигнал: «Часть N»/«Том N» в заголовке — это подзаголовок
        # КОНКРЕТНОЙ позиции («Аньгора. Часть 2» при series_number=6), а не
        # номер внутреннего тома этой позиции — 2 разных файла «Часть 1»/
        # «Часть 2» получают РАЗНЫЕ series_number (5 и 6), а не общий N с
        # разными «частями» N.1/N.2. `sn` (series_number из метаданных) уже
        # прошёл проверку согласованности с metadata_series выше по
        # конвейеру (pass1/pass2/consensus) и надёжен как прямая позиция —
        # используем его, отбрасывая ложный `inline`, когда больше ничего
        # не нашлось. Реальный случай: docs/quality-roadmap.md, баг №107.
        if not parent_num and not sub_ordinal and sn and re.match(r'^\d+$', sn):
            _sn_num = int(sn)
            if _sn_num < 1900:
                parent_num = _sn_num
                inline = 0

        # Если в имени подсерии есть диапазон «(Слово N-M)» и корень серии
        # не имеет собственного числа, используем lo диапазона как реальную позицию.
        if not parent_num and sub_ordinal:
            _sub_range_m = re.search(
                r'\(\s*(?:\w+\s+)?(\d{1,4})\s*[-–—]\s*(\d{1,4})\s*\)',
                subseries_name,
            )
            if _sub_range_m:
                _lo_r = int(_sub_range_m.group(1))
                if _lo_r and _lo_r < 1900:
                    _eff_pos = _lo_r + sub_ordinal - 1
                    return (0, _eff_pos, 0, 0), 'subseries_range', False, str(_eff_pos)

        if parent_num or sub_ordinal or inline:
            _lbl = str(parent_num)
            if sub_ordinal:
                _lbl += f'.{sub_ordinal}'
            if inline:
                _lbl += f'.{inline}'
            _src = 'subseries_number' if sub_ordinal else ('inline_title' if inline else 'parent_num')
            return (0, parent_num, sub_ordinal, inline), _src, False, _lbl

        return None

    def _extract_date_from_fb2(self, path: Path, section: str = 'title-info') -> Optional[str]:
        """Извлечь дату из <date> внутри указанной секции FB2.

        Возвращает строку вида 'YYYY-MM-DD' или 'YYYY' — пригодную для
        лексикографического сравнения (более поздняя дата > ранняя).
        Возвращает None если дата не найдена или файл недоступен.
        """
        try:
            if not long_path(path).exists():
                return None
            with long_path(path).open('rb') as f:
                chunk = f.read(8192)
            try:
                text = chunk.decode('utf-8', errors='replace')
            except Exception:
                text = chunk.decode('cp1251', errors='replace')

            sec_m = re.search(
                rf'<(?:fb:)?{re.escape(section)}>(.*?)</(?:fb:)?{re.escape(section)}>',
                text, re.DOTALL | re.IGNORECASE,
            )
            if not sec_m:
                return None
            sec_text = sec_m.group(1)

            # Предпочитаем атрибут value="YYYY-MM-DD" как наиболее точный
            m = re.search(
                r'<(?:fb:)?date[^>]*value=["\'](\d{4}(?:-\d{2}(?:-\d{2})?)?)["\']',
                sec_text, re.IGNORECASE,
            )
            if m:
                return m.group(1)
            # Fallback: текстовое содержимое тега <date>YYYY-MM-DD</date>
            m = re.search(
                r'<(?:fb:)?date[^>]*>(\d{4}(?:-\d{2}(?:-\d{2})?)?)</(?:fb:)?date>',
                sec_text, re.IGNORECASE,
            )
            if m:
                return m.group(1)
        except Exception:
            pass
        return None

    def _extract_year_from_fb2(self, path: Path, section: str) -> Optional[int]:
        """Извлечь год из <date> внутри указанной секции FB2."""
        try:
            if not long_path(path).exists():
                return None
            # Минимальное чтение — только первые 8 КБ (метаданные в начале)
            with long_path(path).open('rb') as f:
                chunk = f.read(8192)
            try:
                text = chunk.decode('utf-8', errors='replace')
            except Exception:
                text = chunk.decode('cp1251', errors='replace')

            # Найти нужную секцию
            sec_m = re.search(
                rf'<(?:fb:)?{re.escape(section)}>(.*?)</(?:fb:)?{re.escape(section)}>',
                text, re.DOTALL | re.IGNORECASE
            )
            if not sec_m:
                return None
            sec_text = sec_m.group(1)

            # <date value="YYYY-..."> или <date>YYYY</date>
            date_m = re.search(
                r'<(?:fb:)?date[^>]*value=["\'](\d{4})', sec_text, re.IGNORECASE
            ) or re.search(
                r'<(?:fb:)?date[^>]*>(\d{4})', sec_text, re.IGNORECASE
            )
            if date_m:
                return int(date_m.group(1))
        except Exception:
            pass
        return None

    @staticmethod
    def _book_eff_pos(book: 'CompilationBook') -> int:
        """Эффективная позиция книги в серии.

        Для подсерий без номера в корне (sk[1]=0) позиция хранится в
        sk[2] или sk[3]. Возвращаем первый ненулевой компонент после sk[1].
        """
        sk = book.sort_key
        if sk[0] != 0:
            return 0
        if sk[1]:
            return sk[1]
        return next((sk[i] for i in range(2, len(sk)) if sk[i] > 0), 0)

    def _split_into_consecutive_runs(
        self,
        books: List[CompilationBook],
    ) -> List[List[CompilationBook]]:
        """Разбить числовые (level-0) книги на непрерывные подгруппы без пропусков.

        На вход ожидаются ТОЛЬКО книги с sort_key[0] == 0 (series_number / filename).
        Предкомпилированные файлы с диапазоном (volume_label="1-3") учитываются по
        верхней границе: следующий файл с lo <= hi+1 считается непрерывным или
        перекрывающимся (и тогда объединяется в один блок для компиляции).
        Пример: [1-42] + [31-45]: lo=31 <= 43 → один блок → итог 1-45.
        Пример: [1-5]  + [6-9]:  lo=6  <= 6  → один блок → итог 1-9.
        Пример: [1-5]  + [7-9]:  lo=7  > 6   → разные блоки (пропуск тома 6).
        """
        if not books:
            return []

        def get_hi(book: CompilationBook) -> int:
            # Если volume_label — диапазон внутри подсерии (sort_key[2] != 0),
            # раскрывать его как верхнеуровневый диапазон нельзя:
            # используем только sort_key[1] (позицию в родительской серии).
            # Исключение: sort_key[1]=0 означает подсерию без номера в корне —
            # тогда sort_key[2] является фактической позицией книги.
            if len(book.sort_key) > 2 and book.sort_key[2] != 0:
                return FB2CompilerService._book_eff_pos(book)
            rng = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', book.volume_label or '')
            return int(rng.group(2)) if rng else book.sort_key[1]

        runs: List[List[CompilationBook]] = []
        current_run: List[CompilationBook] = [books[0]]
        prev_hi = get_hi(books[0])

        for book in books[1:]:
            # sort_key[1]=0 с sort_key[2]>0 = подсерия без номера в корне
            lo = self._book_eff_pos(book)
            if lo <= prev_hi + 1:  # следующий или перекрывающийся диапазон
                current_run.append(book)
                prev_hi = get_hi(book)
            else:
                runs.append(current_run)
                current_run = [book]
                prev_hi = get_hi(book)
        runs.append(current_run)

        return runs

    def _sort_books(
        self, books: List[CompilationBook]
    ) -> Tuple[List[CompilationBook], bool, bool]:
        """Отсортировать книги и определить, однозначен ли порядок.

        Returns:
            (sorted_books, order_determined, alphabetical_order)
            alphabetical_order=True — у всех книг неизвестная позиция,
            отсортированы по названию как единственный детерминированный вариант.
        """
        all_ambiguous = all(b.order_ambiguous for b in books)

        if all_ambiguous:
            # Нет нумерации — сортируем по названию (алфавитный порядок)
            sorted_books = sorted(
                books,
                key=lambda b: (b.record.file_title or plain_stem(b.abs_path)).lower(),
            )
            return sorted_books, True, True

        has_ambiguous = any(b.order_ambiguous for b in books)

        def _eff_sort_key(b: CompilationBook):
            """Эффективный ключ сортировки.

            Для подсерий без числа в корне (sort_key[1]=0, sort_key[2]>0)
            используем sort_key[2] как позицию в основной серии — это позволяет
            корректно строить непрерывные run'ы рядом с arc-файлами.
            Предкомпилированные диапазоны (volume_label="N-M") сортируются перед
            одиночными книгами на той же позиции — так dedup сохраняет диапазон,
            а не одиночную книгу (иначе теряется контент за пределами диапазона).
            """
            eff = FB2CompilerService._book_eff_pos(b)
            _is_frac_vl = bool(re.match(r'^\d+\.\d+$', b.volume_label or ''))
            sk = (0, eff, 0, 0) if b.sort_key[0] == 0 and b.sort_key[1] == 0 and eff > 0 and not _is_frac_vl else b.sort_key
            rng_m = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', b.volume_label or '')
            range_hi_neg = -int(rng_m.group(2)) if rng_m else 0  # более широкий диапазон → меньше → первым
            return (
                sk,
                range_hi_neg,
                0 if re.match(r'^\d', plain_stem(b.abs_path)) else 1,
                (b.record.file_title or plain_stem(b.abs_path)).lower(),
                str(b.abs_path),
            )

        sorted_books = sorted(books, key=_eff_sort_key)
        return sorted_books, not has_ambiguous, False

    def _compute_volume_range(self, books: List[CompilationBook], covered: Optional[set] = None) -> str:
        """Вернуть строку диапазона томов, например '1-7'.

        covered — позиции, которые считаются "закрытыми" внешне (гостевым
        под-циклом того же корня, занимающим ровно этот слот — см.
        _single_slot_by_root в find_groups(), баг №37) и НЕ должны
        считаться пропуском, даже если книги этой позиции в `books` нет.
        """
        nums = []
        for b in books:
            level = b.sort_key[0]
            val = b.sort_key[1]
            if level == 0 and isinstance(val, int):
                nums.append(val)

        # Также из volume_label (для прекомпилированных диапазонов типа "3-5").
        # Раскрываем только когда sort_key[2] == 0: volume_label — верхнеуровневый диапазон.
        # Если sort_key[2] != 0, volume_label — диапазон внутри подсерии (вторичный индекс),
        # его нельзя добавлять как позиции верхнего уровня серии.
        for b in books:
            if len(b.sort_key) > 2 and b.sort_key[2] != 0:
                continue
            vl = (b.volume_label or '').strip()
            rng = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', vl)
            if rng:
                lo2, hi2 = int(rng.group(1)), int(rng.group(2))
                nums.extend(range(lo2, hi2 + 1))

        # Также из series_number самой записи (может быть уже диапазоном "1-3")
        for b in books:
            sn = (b.record.series_number or '').strip()
            rng = re.match(r'^(\d+)\s*[-–]\s*(\d+)$', sn)
            if rng:
                lo, hi = int(rng.group(1)), int(rng.group(2))
                nums.extend(range(lo, hi + 1))

        if not nums:
            return ''
        lo, hi = min(nums), max(nums)

        # Баг №62: если крайняя (lo/hi) позиция диапазона — незавершённый
        # внутренний том ("12. Сфера Богов том 1.fb2" без пары, sort_source=
        # 'series_number_inner_tom', volume_label="12.1"), честно отражаем
        # это в самой границе диапазона ("10.2-12.1"), а не "10-12", что
        # выглядело бы как будто обе крайние позиции покрыты целиком.
        if lo == hi:
            return self._inner_tom_boundary_label(books, lo, str(lo))
        # Проверяем: все тома от lo до hi реально присутствуют (нет пробелов)?
        present = set(nums) | (covered or set())
        if all(v in present for v in range(lo, hi + 1)):
            return (
                f'{self._inner_tom_boundary_label(books, lo, str(lo))}'
                f'-{self._inner_tom_boundary_label(books, hi, str(hi))}'
            )
        # Есть пробелы — не создаём ложный диапазон, возвращаем пустую строку
        return ''

    @staticmethod
    def _inner_tom_boundary_label(books: List[CompilationBook], pos: int, default: str) -> str:
        """Метка граничной позиции диапазона — дробная ("12.1"), если на этой
        позиции лежит незавершённый внутренний том (баг №62,
        sort_source='series_number_inner_tom'), иначе обычная целая.
        """
        for b in books:
            if (b.sort_key[0] == 0 and b.sort_key[1] == pos
                    and b.sort_source == 'series_number_inner_tom'):
                return (b.volume_label or default).strip() or default
        return default

    _omnibus_book_count_cache: Dict[Tuple[str, float, str], int] = {}

    def _omnibus_book_count(self, book: 'CompilationBook', author: str) -> int:
        """Сколько книг внутри файла-сборника без служебного слова в имени.

        Баг №131: «Перумов. Летописи Разлома 2. Путь некроманта.fb2» — сборник
        из 4 книг, но ни «Тетралогии», ни диапазона в имени нет, и итоговая
        компиляция из 4 таких сборников называлась «(Тетралогия)» вместо
        «(Тетралогия в 12 книгах)». У таких сборников каждая книга —
        раздел верхнего уровня, чей заголовок начинается с имени автора
        («Ник Перумов Странствия мага. Том 1»). Считаем такие разделы,
        части одной книги («… Конец игры. Часть 1/2») — как одну.
        Обычный роман (главы без имени автора) даёт 1.
        """
        path = book.abs_path
        try:
            mtime = long_path(path).stat().st_mtime
        except OSError:
            return 1
        cache_key = (str(path), mtime, author)
        cached = self._omnibus_book_count_cache.get(cache_key)
        if cached is not None:
            return cached
        count = 1
        surname = (_norm_key(author).split() or [''])[0]
        try:
            text = read_fb2_bytes(path).decode('utf-8', errors='replace')
        except OSError:
            text = ''
        body_m = re.search(r'<body(?![^>]*name=.notes)[^>]*>(.*?)</body>', text, re.S)
        if surname and len(surname) >= 3 and body_m:
            titles, depth = [], 0
            for m in re.finditer(r'<(/?)section\b[^>]*>|<title\b[^>]*>(.*?)</title>', body_m.group(1), re.S):
                tag = m.group(0)
                if tag.startswith('<section'):
                    depth += 1
                elif tag.startswith('</section'):
                    depth -= 1
                elif depth == 1:
                    plain = _norm_key(_html.unescape(re.sub(r'<[^>]+>', ' ', m.group(2))))
                    titles.append(' '.join(re.split(r'[\W_]+', plain)).strip())
            books = {
                re.sub(r'\s+(?:часть|ч|part)\s+(?:\d+|[ivx]+|\w+ая)$', '', tt)
                for tt in titles if surname in tt.split()[:4]
            }
            if len(books) >= 2:
                count = len(books)
        self._omnibus_book_count_cache[cache_key] = count
        return count

    def compute_group_suffix(self, group: 'CompilationGroup') -> Tuple[str, int, int]:
        """Вычислить суффикс имени файла компиляции ("Дилогия в 8 книгах" и
        т.п.) и верхнеуровневый диапазон позиций (top_lo, top_hi).

        Единственный источник этой логики — раньше `compile_group()` и
        веб-превью группы (`_serialize_compiler_group()` в
        fb2parser_web/views.py) считали суффикс каждый по-своему, из-за
        чего превью до компиляции могло показывать другое (более бедное)
        имя, чем реальный результат: превью — "Мир вечного (Дилогия)",
        реальная сборка — "Мир вечного (Дилогия в 8 книгах)" (2 арки,
        каждая — уже готовая тетралогия из 4 книг). Теперь оба места
        зовут этот метод, разойтись физически не могут.

        НЕ применяет `_suppress_redundant_suffix` — это требует
        `safe_series`, вычисление которого специфично для вызывающей
        стороны (реальная сборка использует `_clean_series_name`, веб-превью
        может отличаться).
        """
        if not group.books:
            # cleanup_only-группа: книг для интроспекции (arc-слов и т.п.)
            # нет — берём диапазон из volume_range, как и в собственной
            # cleanup_only-ветке compile_group() (переименование уже
            # существующего kept_paths-файла).
            vol_m = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', group.volume_range or '')
            if not vol_m:
                # Нет настоящего диапазона томов (напр. дедуп выродился в
                # единственный выживший файл без диапазона) — суффикс не
                # строим вовсе, а не вырожденное "в 0 книгах" (docs/
                # quality-roadmap.md, баг №36). Реальный compile_group()
                # в этом случае тоже не переименовывает файл — оставляет
                # как есть.
                return '', 0, 0
            lo, hi = int(vol_m.group(1)), int(vol_m.group(2))
            n_volumes = hi - lo + 1
            suffix = self._series_suffix(
                n_volumes, lo, hi, 0,
                series_complete=getattr(group, 'series_complete', True),
            )
            return suffix, lo, hi

        # Именованная дуга-подсерия, скомпилированная в СВОЮ ОТДЕЛЬНУЮ
        # группу — та же логика, что и для volume_range в find_groups()
        # (см. комментарий там): позиция внутри самой дуги лежит в
        # sort_key[2], а не в sort_key[1] (позиция в родительской серии).
        # Строим суффикс из локальных номеров, не трогая _run_stats()
        # (она читает sort_key[1] — верно для любого другого случая).
        _all_named_arc_own = ('\\' in group.series) and group.books and all(
            getattr(b.record, 'series_source', '') == 'filename_named_arc'
            and b.sort_key[2] != 0
            for b in group.books
        )
        if _all_named_arc_own:
            _locals = sorted({b.sort_key[2] for b in group.books})
            _lo, _hi = _locals[0], _locals[-1]
            _complete = _locals == list(range(_lo, _hi + 1))
            _n_volumes = len(_locals)
            suffix = self._series_suffix(
                _n_volumes, _lo, _hi, 0,
                series_complete=_complete and getattr(group, 'series_complete', True),
            )
            return suffix, _lo, _hi

        part_count = getattr(group, 'part_count', 0)
        top_lo, top_hi, n_volumes, has_subseries, n_top_arcs = self._run_stats(group.books)

        # Позиция run'а идёт в суффикс: полная серия → слово, частичная → «т. N-M».
        # Если группа содержит подсерии, слово выбирается по числу верхних дуг (n_top_arcs),
        # а не по общему числу книг, чтобы «Пенталогия» (5 дуг) + «в 9 книгах» (9 файлов).
        # Если пользователь исключил книги — серия неполная, всегда т. N-M

        # Для компиляций из arc-позиционных предкомпиляций вычисляем суммарное
        # число томов по сервисным словам (Дилогия→2, Трилогия→3 и т.д.).
        # Пример: Сафари 1 (Дилогия) + Сафари 2 (Трилогия) + Сафари 3 (Трилогия)
        # → arc_count=3, total_books=8 → «Трилогия в 8 книгах».
        _arc_part_count = 0
        _group_titles_gs = [b.record.file_title or plain_stem(b.abs_path) for b in group.books]
        _max_known_pos_gs = max(
            (b.sort_key[1] for b in group.books
             if b.sort_key[0] == 0 and isinstance(b.sort_key[1], int) and b.sort_key[1] > 0),
            default=0,
        ) or None
        # Arc-unit: книга либо является arc-point предкомпиляцией (lo==hi>0),
        # либо занимает ровно одну плоскую arc-позицию (sk=(0,N,0,0)).
        # Второй случай позволяет считать «в N книгах» даже когда одна дуга
        # представлена одиночным файлом без сервисного слова в имени.
        def _is_arc_unit(b: 'CompilationBook') -> bool:
            lo, hi = self._precompiled_range(b, group.series, _group_titles_gs, _max_known_pos_gs)
            if lo == hi > 0:
                return True
            return (b.sort_key[0] == 0 and b.sort_key[1] > 0
                    and b.sort_key[2] == 0)

        _all_arc_point = bool(group.books) and all(_is_arc_unit(b) for b in group.books)
        if _all_arc_point:
            _swords_idx = {kw.lower(): idx
                           for idx, kw in enumerate(self._SERIES_WORDS) if kw}
            _swords_pat = re.compile(
                '|'.join(re.escape(kw) for kw in _swords_idx),
                re.IGNORECASE | re.UNICODE,
            )
            for b in group.books:
                lo, hi = self._precompiled_range(b, group.series, _group_titles_gs, _max_known_pos_gs)
                if lo == hi > 0:
                    # Arc-point предкомпиляция: считаем по сервисному слову/диапазону
                    _st = (plain_stem(b.abs_path) + ' ' + (b.record.file_title or '')).lower()
                    _m = _swords_pat.search(_st)
                    if _m:
                        _arc_part_count += _swords_idx[_m.group(0).lower()]
                    else:
                        _rng_in_stem = re.search(r'(\d+)\s*[-–—]\s*(\d+)', plain_stem(b.abs_path))
                        if _rng_in_stem:
                            _r_lo, _r_hi = int(_rng_in_stem.group(1)), int(_rng_in_stem.group(2))
                            if _r_hi > _r_lo and _r_hi - _r_lo < 50:
                                _arc_part_count += _r_hi - _r_lo + 1
                            else:
                                _arc_part_count += 1
                        else:
                            _arc_part_count += self._omnibus_book_count(b, group.author)
                else:
                    # Одиночная книга на плоской arc-позиции → 1 книга,
                    # если это не готовый сборник без служебного слова в
                    # имени (см. _omnibus_book_count).
                    _arc_part_count += self._omnibus_book_count(b, group.author)
            if _arc_part_count <= n_volumes:
                _arc_part_count = 0  # не имеет смысла если не больше числа arc'ов

        # Проверяем пробелы в top-level arc-позициях.
        # Для предкомпиляций используем volume_label («1-2», «3-4»…): если hi+1 >= lo
        # следующего диапазона — пробела нет. Иначе проверяем по позициям.
        def _vl_hi(b: 'CompilationBook') -> int:
            rng = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', b.volume_label or '')
            return int(rng.group(2)) if rng else b.sort_key[1]

        _arc_books_sorted = sorted(
            [b for b in group.books if b.sort_key[0] == 0 and b.sort_key[1]],
            key=lambda b: b.sort_key[1],
        )
        if len(_arc_books_sorted) < 2:
            _arc_has_gaps = False
        else:
            _arc_has_gaps = any(
                _arc_books_sorted[i].sort_key[1] > _vl_hi(_arc_books_sorted[i - 1]) + 1
                for i in range(1, len(_arc_books_sorted))
            )

        _sc_compile = not (group.excluded_paths or group.auto_excluded_paths) and getattr(group, 'series_complete', True)
        _has_exclusions = bool(group.excluded_paths or group.auto_excluded_paths)
        # Arc-point группы с неполной серией → «ч. N в K книгах»
        _arc_partial = _all_arc_point and _arc_part_count > 0 and not getattr(group, 'series_complete', True)
        if _has_exclusions:
            _lbl = 'ч.' if (has_subseries and n_top_arcs and n_top_arcs >= 2) else 'т.'
            suffix = f'{_lbl} {top_lo}' if top_lo == top_hi else f'{_lbl} {top_lo}-{top_hi}'
        elif _arc_has_gaps:
            _total = _arc_part_count or n_volumes
            suffix = f'в {_total} книгах'
        elif _arc_partial:
            _lbl = 'ч.'
            _base = f'{_lbl} {top_lo}' if top_lo == top_hi else f'{_lbl} {top_lo}-{top_hi}'
            suffix = f'{_base} в {_arc_part_count} книгах'
        elif has_subseries and n_top_arcs and n_top_arcs >= 2 and not _all_arc_point:
            # Слияние нескольких "сырых" (не предкомпилированных) дуг
            # в одну книгу серии.
            #
            # ИСКЛЮЧЕНИЕ: если серия неполная (_sc_compile=False — есть
            # разрыв в нумерации дуг, напр. дуги 1-3 присутствуют, а 4-я
            # отсутствует и есть более поздняя 5-я отдельно) — словесная
            # форма ("Трилогия") маскировала бы, КАКИЕ именно дуги внутри
            # этого файла: "Иванович Юрий / Миры Доставки" — дуга 5 сама по
            # себе честно получает "ч. 5 в 4 книгах" (см. ветку с
            # n_top_arcs==1 ниже), а слитые дуги 1-3 должны явно показывать
            # диапазон ("ч. 1-3 в 9 книгах"), а не выглядеть завершённой
            # серией целиком.
            #
            # Если разрыва нет (серия полностью завершена на этом run'е) —
            # словесная форма безопасна и даёт больше информации, чем голое
            # "в N книгах": число дуг (n_top_arcs) читается напрямую из
            # структуры серии (напр. "Второй Апокалипсис 1"/"Второй
            # Апокалипсис 2" — сама нумерация подсерий уже говорит "2 дуги",
            # реальный случай — Бэккер Ричард / "Второй Апокалипсис", 2
            # дуги по 3+4 сырых книги → "Дилогия в 7 книгах" вместо голого
            # "в 7 книгах").
            if not _sc_compile:
                suffix = f'ч. {top_lo}-{top_hi} в {len(group.books)} книгах'
            else:
                suffix = self._series_suffix(n_top_arcs, top_lo, top_hi,
                                             len(group.books), use_parts=True,
                                             series_complete=True)
        elif has_subseries and n_top_arcs and n_top_arcs >= 2:
            suffix = self._series_suffix(n_top_arcs, top_lo, top_hi,
                                         _arc_part_count or n_volumes, use_parts=True,
                                         series_complete=_sc_compile)
        elif has_subseries and n_top_arcs == 1 and n_volumes > 1 and top_lo > 1:
            # Одна дуга внутри многодуговой серии, arc-позиция > 1:
            # «ч. 2 в 3 книгах» — показывает и позицию в родителе, и объём.
            suffix = f'ч. {top_lo} в {n_volumes} книгах'
        elif not has_subseries and top_lo == top_hi and n_volumes > 1:
            # `top_lo == top_hi` при `n_volumes > 1` и БЕЗ подсерий возможно
            # только когда `_run_stats()` не нашла НИ У ОДНОЙ книги реальной
            # позиции: либо все sort_key[0]==0 c sort_key[1]==0 (см.
            # `_fake_zero_range` в `_series_suffix`), либо (этот случай,
            # docs/quality-roadmap.md, баг №46) НИ ОДНА книга вообще не
            # прошла level0-фильтр (все `sort_key[0]!=0` — источник
            # "unknown", порядок полностью неопределён) — тогда
            # `_run_stats()` возвращает `(1, 1, len(books), False, None)`
            # как общий placeholder. С реальной позицией `top_lo==top_hi`
            # при `n_volumes>1` не бывает НИКОГДА (has_subseries тогда был
            # бы True — см. её вычисление). Реальный случай: Житинский
            # Александр / "Младший научный сотрудник Петр Верлухин" — 6
            # рассказов без единой определённой позиции получали суффикс
            # "Гексалогия", как будто это последовательная 6-томная серия.
            _n_books = _arc_part_count or part_count or n_volumes
            suffix = 'в 1 книге' if _n_books == 1 else f'в {_n_books} книгах'
        else:
            suffix = self._series_suffix(
                n_volumes, top_lo, top_hi,
                _arc_part_count or part_count,
                series_complete=_sc_compile,
                lo_label=self._inner_tom_boundary_label(group.books, top_lo, str(top_lo)),
                hi_label=self._inner_tom_boundary_label(group.books, top_hi, str(top_hi)),
            )
        return suffix, top_lo, top_hi

    def cleanup_rename_target(self, group: CompilationGroup) -> Optional[Path]:
        """Новый путь оставленного сборника cleanup-группы по нашей схеме
        «Автор - Серия (Суффикс)», или None — не переименовывать. Отдельно от
        compile_group, чтобы пробный прогон чистки библиотеки показывал те же
        переименования."""
        if not getattr(group, 'cleanup_only', False) or not group.kept_paths:
            return None
        old_path = group.kept_paths[0]
        vol_m = re.match(r'^(\d+)-(\d+)$', group.volume_range or '')
        if not vol_m or not long_path(old_path).exists():
            return None
        lo, hi = int(vol_m.group(1)), int(vol_m.group(2))
        suffix = self._series_suffix(hi - lo + 1, lo, hi, 0,
                                     series_complete=getattr(group, 'series_complete', True))
        clean_series = self._clean_series_name(self._group_series_for_naming(group))
        safe_author = re.sub(r'[\\/:*?"<>|]', '_', replace_control_chars(group.author))
        safe_series = self._safe_series_filename(clean_series)
        suffix = self._suppress_redundant_suffix(safe_series, suffix)
        new_name = f"{safe_author} - {safe_series} ({suffix}).fb2" if suffix else f"{safe_author} - {safe_series}.fb2"
        if old_path.name.lower().endswith('.fb2.zip'):
            new_name += '.zip'
        new_path = old_path.parent / new_name
        if new_path == old_path:
            return None
        # Автор группы — не автор папки: разбор ошибся («Милан» у Arladaar,
        # «[unknown]» у Leach23 — сервер 2026-10-28), и переименование разнесло
        # бы ошибку в имя файла библиотеки. Свой автор — имя файла уже
        # начинается с «Автор - » или автор — папка над папкой серии (не сама
        # папка серии: у Arladaar она «Милан»).
        author_key = _norm_key(group.author)
        if not (_norm_key(old_path.name).startswith(author_key + ' - ')
                or _norm_key(old_path.parent.parent.name) == author_key):
            self._log(f"   · {old_path.name}: автор группы «{group.author}» не совпадает с папкой "
                      f"— не переименовывается")
            return None
        # Имя уже по нашему образцу «Автор - Серия (Суффикс)» — не трогаем:
        # иначе серия берётся в написании разбора («Я попал» → «Я - попал»), а
        # «(Декалогия в 16 книгах)» теряет число книг (сервер 2026-10-28).
        old_stem = plain_stem(old_path)
        old_tail = re.search(r'\(([^()]*)\)\s*$', old_stem)
        if (suffix and old_tail and _norm_key(old_stem).startswith(author_key + ' - ')
                and (old_tail.group(1).lower() + ' ').startswith(suffix.lower() + ' ')):
            return None
        # Имя занято другим файлом: rename на Linux молча заменил бы его.
        if long_path(new_path).exists() and not os.path.samefile(long_path(new_path), long_path(old_path)):
            self._log(f"   · {old_path.name}: имя «{new_name}» уже занято — не переименовывается")
            return None
        return new_path

    # ------------------------------------------------------------------
    # Компиляция
    # ------------------------------------------------------------------

    def compile_group(
        self,
        group: CompilationGroup,
        output_dir: Optional[Path],
        delete_sources: bool = False,
        genre_override: str = '',
    ) -> CompilationResult:
        """Скомпилировать группу в один FB2-файл.

        Args:
            group: Группа книг для компиляции.
            output_dir: Папка, куда поместить результирующий файл.
                        None — сохранить рядом с исходными файлами.
            delete_sources: Удалить исходники после успешной компиляции.
            genre_override: Если задан — используется как жанр итогового
                файла ВМЕСТО чтения `<genre>` из метаданных первой книги.
                Нужен вызывающему коду, который уже ЗНАЕТ правильный жанр
                независимо от содержимого исходников (см.
                auto_compile_library() — библиотека организована по
                жанровым папкам, и жанр компиляции однозначно определяется
                тем, в какой из них лежат файлы группы). Без этого жанр
                брался ТОЛЬКО из `<genre>` первой исходной книги — а у
                многих скрейпленных файлов-кандидатов на компиляцию (напр.
                "Дилогия"/"в N книгах") этот тег в метаданных пуст, из-за
                чего компилятор жёстко подставлял заглушку "other",
                игнорируя факт, что файлы физически уже лежат в правильной
                жанровой папке (реальный случай — 34 книги получили
                genre="other" при живом использовании, docs/quality-roadmap.md).

        Returns:
            CompilationResult с результатами.
        """
        self._log(f"Компиляция: {group.author} / "
                  f"{self._series_to_display(self._group_series_for_naming(group))} "
                  f"({len(group.books)} книг)")

        # Cleanup-only: новая компиляция не нужна, только удалить устаревшие файлы
        # + переименовать файл-компиляцию по нашей схеме именования (если нужно).
        if getattr(group, 'cleanup_only', False):
            if group.duplicate_paths:
                # Владельцы удаляемых дублей — владельцы оставленного сборника
                # (то же содержимое), иначе книга пропала бы у них.
                if group.kept_paths:
                    ownership_hooks.merge(group.duplicate_paths, group.kept_paths[0])
                self._delete_sources(group.duplicate_paths)
                self._log(f"   ♻ Удалено {len(group.duplicate_paths)} устаревших файлов")

            renamed_path = None
            new_path = self.cleanup_rename_target(group)
            if new_path is not None:
                old_path = group.kept_paths[0]
                try:
                    long_path(old_path).rename(long_path(new_path))
                    ownership_hooks.transfer(old_path, new_path)
                    group.kept_paths[0] = new_path
                    renamed_path = new_path
                    self._log(f"   ✎ Переименован: {old_path.name} → {new_path.name}")
                except OSError as e:
                    self._log(f"   ✗ Не удалось переименовать {old_path.name}: {e}")

            return CompilationResult(
                group=group,
                output_path=renamed_path,
                books_compiled=0,
                source_paths=list(group.duplicate_paths),
                success=True,
                error="",
            )

        try:
            # --- Читаем содержимое каждого файла с учётом перекрытий диапазонов ---
            # Если два файла — предкомпиляции с перекрывающимися диапазонами
            # (например [1-42] и [31-45]), берём из второго только те секции,
            # которые не покрыты первым (тома 43-45).
            bodies: List[Tuple[str, str]] = []  # (book_title, body_xml)
            covered_hi = 0  # максимальный номер тома, уже добавленного в bodies
            # Бинари (обложки, иллюстрации) из всех исходников; дедупликация по id
            collected_binaries: List[str] = []
            seen_binary_ids: set = set()

            cover_image_id: Optional[str] = None  # ID бинаря обложки первой книги (для <coverpage>)
            # book_cover_ids[i] — обложка i-го элемента bodies (параллельный список).
            # Заполняется одновременно с bodies, поэтому len == len(bodies) всегда.
            book_cover_ids: List[Optional[str]] = []

            _excluded_set = {p.resolve() for p in (group.excluded_paths or [])}

            for book_idx, book in enumerate(group.books, 1):
                if _excluded_set and book.abs_path.resolve() in _excluded_set:
                    book_cover_ids.append(None)
                    continue
                # Префикс для бинарей этой книги — исключает коллизии ID между томами
                vol_prefix = f'vol{book_idx}_'

                # Собираем бинари: переименовываем id в vol_N_<orig_id>.
                # seen_binary_ids предотвращает дубликаты если один и тот же id
                # встречается дважды внутри одного исходника.
                id_remap: dict = {}  # orig_id -> new_id
                for bin_block in self._extract_binaries(book):
                    id_m = re.search(r'<binary([^>]+)id=["\']([^"\']+)["\']', bin_block, re.IGNORECASE)
                    if not id_m:
                        continue
                    orig_id = id_m.group(2)
                    new_id = vol_prefix + orig_id
                    if new_id in seen_binary_ids:
                        id_remap[orig_id] = new_id  # remap нужен, но бинарь уже есть
                        continue
                    seen_binary_ids.add(new_id)
                    id_remap[orig_id] = new_id
                    # Заменяем id в теге <binary>
                    new_block = re.sub(
                        r'(<binary[^>]+id=["\'])' + re.escape(orig_id) + r'(["\'])',
                        lambda m, nid=new_id: m.group(1) + nid + m.group(2),  # noqa: B023
                        bin_block, count=1, flags=re.IGNORECASE,
                    )
                    collected_binaries.append(new_block)

                # Вычисляем cover_id этой книги — используем ниже при добавлении body.
                book_cover_id: Optional[str] = None
                if id_remap:
                    cover_orig = self._extract_coverpage_id(book)
                    if cover_orig and cover_orig in id_remap:
                        book_cover_id = id_remap[cover_orig]
                if book_idx == 1:
                    cover_image_id = book_cover_id
                # Примечание: book_cover_ids.append вызывается только вместе с bodies.append
                # чтобы len(book_cover_ids) == len(bodies) всегда.

                def _remap_image_refs(xml: str, remap: dict = id_remap) -> str:
                    """Обновить все <image l:href="#orig"> → <image l:href="#new">."""
                    def _sub(m):
                        ref = m.group(1)
                        bare = ref.lstrip('#')
                        new = remap.get(bare)
                        return m.group(0).replace(ref, '#' + new) if new else m.group(0)
                    return re.sub(r'l:href="(#?[^"]+)"', _sub, xml, flags=re.IGNORECASE)

                rng_m = re.match(r'^(\d+)\s*[-–—]\s*(\d+)$', book.volume_label or '')
                if rng_m:
                    # Предкомпиляция с известным диапазоном — разбиваем на секции
                    b_lo, b_hi = int(rng_m.group(1)), int(rng_m.group(2))
                    sections = self._extract_body_sections(book, b_lo, b_hi)
                    if not sections:
                        raise RuntimeError(
                            f"Не удалось извлечь секции из: {book.abs_path.name}"
                        )
                    # Берём только секции, ещё не покрытые предыдущими файлами
                    to_add = [(v, t, bx) for v, t, bx in sections if v > covered_hi]
                    if not to_add:
                        self._log(f"  ℹ Пропуск {book.abs_path.name} — полностью покрыт предыдущим файлом")
                        continue
                    skipped = len(sections) - len(to_add)
                    if skipped:
                        first_new = min(v for v, _, _ in to_add)
                        self._log(
                            f"  ✂ {book.abs_path.name}: пропускаем {skipped} томов "
                            f"(уже покрыты до тома {covered_hi}), "
                            f"берём {len(to_add)} томов начиная с {first_new}"
                        )
                    for i, (_vol, sec_title, sec_body) in enumerate(to_add):
                        remapped_body = _remap_image_refs(sec_body)
                        bodies.append((sec_title, remapped_body))
                        # Обложка секции: ищем dedicated cover-image внутри тела.
                        # Для нашего формата это <section><image/></section> перед контентом.
                        # Для внешних предкомпиляций — первый <image> в секции.
                        sec_cover = self._extract_section_cover_id(sec_body, id_remap)
                        if sec_cover is None and i == 0:
                            # Фоллбек: общая обложка предкомпиляции для первой секции
                            sec_cover = book_cover_id
                        book_cover_ids.append(sec_cover)
                    covered_hi = max(covered_hi, b_hi)
                else:
                    # Обычная книга — берём целиком.
                    # Если позиция уже покрыта предкомпиляцией (covered_hi ≥ sn),
                    # пропускаем: контент этого тома уже есть в ранее добавленном диапазоне.
                    # Дедуп по covered_hi применяем ТОЛЬКО к "плоским" позициям
                    # (sub_ordinal == 0) — это те, что предкомпиляция-диапазон
                    # действительно покрывает целиком. Книги внутри дуги
                    # (sort_key[2] != 0, несколько файлов на одной parent_num
                    # позиции — например "1. Мы — были!\1. Призыв" и "\2. Путь")
                    # НЕ являются дублями друг друга, хотя делят один parent_num,
                    # поэтому не участвуют в covered_hi и не пропускаются.
                    sn = book.sort_key[1] if book.sort_key[0] == 0 else 0
                    sub_ord = book.sort_key[2] if book.sort_key[0] == 0 else 0
                    if sn and sub_ord == 0 and sn <= covered_hi:
                        self._log(f"  ℹ Пропуск {book.abs_path.name} — позиция {sn} покрыта до {covered_hi}")
                        continue
                    title, body_xml = self._extract_body(book)
                    bodies.append((title, _remap_image_refs(body_xml)))
                    book_cover_ids.append(book_cover_id)
                    if sn and sub_ord == 0:
                        covered_hi = max(covered_hi, sn)

            # Если все книги исключены или группа пустая — ничего компилировать не нужно.
            if not group.books or not bodies:
                if group.duplicate_paths:
                    self._delete_sources(group.duplicate_paths)
                return CompilationResult(
                    group=group,
                    output_path=None,
                    books_compiled=0,
                    source_paths=[b.abs_path for b in group.books],
                    success=True,
                    error='',
                )

            # --- Извлекаем метаданные из первой (или лучшей) книги ---
            meta = self._extract_metadata(group.books[0])

            # --- Статистика run'а и именование ---
            # Баг №109 (продолжение): clean_series здесь идёт и в
            # <sequence name="…"> метаданных (_build_fb2 ниже), и в имя
            # файла — display_root подставляется в оба места сразу.
            clean_series = self._clean_series_name(self._group_series_for_naming(group))
            safe_author = re.sub(r'[\\/:*?"<>|]', '_', replace_control_chars(group.author))
            safe_series = self._safe_series_filename(clean_series)

            # --- Папка назначения: явная или рядом с исходниками ---
            dest_dir = output_dir if output_dir is not None else group.books[0].abs_path.parent

            # --- Суффикс и диапазон томов ---
            # Общая логика с _serialize_compiler_group() в fb2parser_web/views.py
            # (веб-превью группы до компиляции) — см. compute_group_suffix().
            suffix, top_lo, top_hi = self.compute_group_suffix(group)
            # Реальный диапазон томов для <sequence number> в метаданных.
            # top_lo=0 означает что сортировка через sort_key[2] (подсерии без числа в корне).
            _eff_lo = top_lo if top_lo else 1
            _eff_hi = top_hi if top_hi else _eff_lo
            _vol_range = f'{_eff_lo}' if _eff_lo == _eff_hi else f'{_eff_lo}-{_eff_hi}'
            first_book = group.books[0] if group.books else None
            annotation_xml = self._extract_annotation_xml(first_book) if first_book else ''
            output_xml = self._build_fb2(
                author=group.author,
                series=clean_series,
                suffix=suffix,
                genre=self._resolve_compile_genre(
                    meta.get('genre', ''), genre_override,
                    group.books[0].abs_path if group.books else None,
                ),
                bodies=bodies,
                binaries=collected_binaries,
                cover_image_id=cover_image_id,
                book_cover_ids=book_cover_ids,
                volume_range=_vol_range,
                annotation=annotation_xml,
            )

            # --- Имя выходного файла ---
            suffix = self._suppress_redundant_suffix(safe_series, suffix)
            fname = f"{safe_author} - {safe_series} ({suffix}).fb2" if suffix else f"{safe_author} - {safe_series}.fb2"

            # Если один из исходников — уже сжатый .fb2.zip (напр. ранее
            # скомпилированный и сжатый через "Сжать" в Library, теперь
            # дополняемый новым томом), пишем результат тоже сжатым — иначе
            # компиляция молча "расжимала" бы серию обратно в plain .fb2,
            # рассинхронизируя её формат с остальной сжатой библиотекой.
            was_compressed = any(
                b.abs_path.name.lower().endswith('.fb2.zip') for b in group.books
            )
            # Файл с тем же именем (сжатый или нет), который в сборку не вошёл,
            # не перезаписываем и второй рядом не кладём: сборник из новых томов
            # ложился «книга.fb2» рядом с прежним «книга.fb2.zip» — в каталоге
            # два сборника одной серии (сервер 2026-10-22: 189 пар). Тома
            # остаются отдельными файлами, решать — человеку.
            in_group = {p.resolve() for p in [b.abs_path for b in group.books] + list(group.duplicate_paths or [])}
            for existing in (dest_dir / fname, dest_dir / (fname + '.zip')):
                if long_path(existing).exists() and existing.resolve() not in in_group:
                    raise RuntimeError(f"В папке уже есть «{existing.name}», который не входит "
                                       f"в сборку, — не перезаписываю и не кладу рядом второй")
            if was_compressed:
                fname += '.zip'

            output_path = dest_dir / fname
            if not is_within(output_path, dest_dir) or output_path.parent.resolve() != Path(dest_dir).resolve():
                # Имя — из метаданных книги (серия, автор): каталоги в нём
                # подняли бы запись выше папки назначения.
                raise RuntimeError(f"Имя сборника «{fname}» выводит за папку назначения — не записываю")
            output_path.parent.mkdir(parents=True, exist_ok=True)
            if was_compressed:
                write_fb2_bytes(output_path, output_xml.encode('utf-8'))
            else:
                long_path(output_path).write_text(output_xml, encoding='utf-8')

            self._log(f"  ✓ Создан файл: {output_path.name}")

            # Владельцы сборника — владельцы исходников и дублей (их содержимое
            # в сборнике); исходники, которые остаются, сохраняют своих.
            # Исключённые вручную файлы в сборник не входят.
            ownership_hooks.merge(group.duplicate_paths or [], output_path)
            ownership_hooks.merge([b.abs_path for b in group.books if b.abs_path.resolve() not in _excluded_set],
                                  output_path, keep_sources=not delete_sources)

            # --- Удаляем дубликаты (всегда, безусловно) ---
            if group.duplicate_paths:
                self._delete_sources(group.duplicate_paths)
                self._log(f"   ♻ Удалено {len(group.duplicate_paths)} дубликатах")

            # --- Удаляем исходники ---
            # Исключённые вручную файлы не удаляем (excluded_paths)
            source_paths = [b.abs_path for b in group.books
                            if b.abs_path.resolve() not in _excluded_set]
            if delete_sources:
                self._delete_sources(source_paths)

            return CompilationResult(
                group=group,
                output_path=output_path,
                books_compiled=len(bodies),
                source_paths=source_paths,
                success=True,
            )

        except Exception as e:
            self._log(f"  ✗ Ошибка компиляции "
                      f"{self._series_to_display(self._group_series_for_naming(group))}: {e}")
            return CompilationResult(
                group=group,
                output_path=Path(''),
                books_compiled=0,
                source_paths=[b.abs_path for b in group.books],
                success=False,
                error=str(e),
            )

    def _read_file_text(self, path: Path) -> str:
        """Прочитать файл с автоопределением кодировки. Поддерживает zip-упакованные FB2."""
        raw = long_path(path).read_bytes()
        # Zip-упакованный FB2 (сигнатура PK): распаковываем первый .fb2-файл внутри
        if raw[:2] == b'PK':
            import io as _io
            import zipfile
            try:
                with zipfile.ZipFile(_io.BytesIO(raw)) as zf:
                    names = zf.namelist()
                    fb2_name = next((n for n in names if n.lower().endswith('.fb2')), names[0] if names else None)
                    if fb2_name:
                        raw = zf.read(fb2_name)
            except Exception:
                pass
        # Определяем кодировку из XML-декларации
        declared = None
        m = re.search(
            rb'<\?xml[^>]*encoding\s*=\s*["\']([^"\']+)["\']', raw[:256], re.IGNORECASE
        )
        if m:
            declared = m.group(1).decode('ascii', errors='ignore')

        for enc in filter(None, [declared, 'utf-8-sig', 'utf-8', 'cp1251']):
            try:
                return raw.decode(enc, errors='strict')
            except (UnicodeDecodeError, LookupError):
                continue
        return raw.decode('utf-8', errors='replace')

    def _extract_body(self, book: CompilationBook) -> Tuple[str, Optional[str]]:
        """Извлечь заголовок книги и главный <body> блок (без notes/footnotes)."""
        title = (book.record.file_title or '').strip() or plain_stem(book.abs_path)

        if not long_path(book.abs_path).exists():
            raise RuntimeError(f"Файл не найден: {book.abs_path.name} (путь: {book.abs_path})")

        try:
            text = self._read_file_text(book.abs_path)
        except Exception as e:
            raise RuntimeError(f"Ошибка чтения {book.abs_path.name}: {e}") from e

        all_bodies = re.findall(
            r'<(?:fb:)?body(?:\s[^>]*)?>.*?</(?:fb:)?body>',
            text, re.DOTALL | re.IGNORECASE
        )
        if not all_bodies:
            raise RuntimeError(f"Тег <body> не найден в {book.abs_path.name}")

        # Берём только главные тела (без name="notes"/"footnotes").
        # <body name="notes"> — сноски; их включение создаёт вложенные <body> в итоговом файле.
        _NOTES_RE = re.compile(r'<(?:fb:)?body[^>]+\bname\s*=\s*["\'](?:notes|footnotes)["\']',
                               re.IGNORECASE)
        main_bodies = [b for b in all_bodies if not _NOTES_RE.match(b[:200])]
        bodies = main_bodies if main_bodies else all_bodies[:1]

        combined = '\n'.join(bodies)
        return title, combined

    # ---- вспомогательные методы для разбора секций предкомпиляций ----

    @staticmethod
    def _split_top_level_sections(body_xml: str) -> List[str]:
        """Извлечь секции первого уровня из тела FB2.

        Использует счётчик глубины вложенности, чтобы корректно обрабатывать
        вложенные <section>.  Возвращает список XML-фрагментов каждой секции.
        """
        sections: List[str] = []
        depth = 0
        start = 0
        tag_re = re.compile(
            r'<(/?)(?:fb:)?section(?:\s[^>]*)?>',
            re.IGNORECASE,
        )
        for m in tag_re.finditer(body_xml):
            is_close = bool(m.group(1))
            if not is_close:
                if depth == 0:
                    start = m.start()
                depth += 1
            else:
                if depth > 0:
                    depth -= 1
                if depth == 0 and start is not None:
                    sections.append(body_xml[start:m.end()])
                    start = None
        return sections

    @staticmethod
    def _detect_section_volume(section_xml: str) -> Optional[int]:
        """Попытаться определить номер тома внутри секции.

        Порядок проверки:
        1. <sequence number="N"> — прописывается нашим компилятором.
        2. Заголовок <title> содержит «Книга N» / «Том N» / «Часть N» /
           «Book N» / «Vol N» / «Part N» / «Tom N» (1–2 варианта).
        3. Римские цифры в заголовке: «Книга II» → 2.
        Возвращает int или None.
        """
        # Способ 1: <sequence number="N">
        m = re.search(
            r'<(?:fb:)?sequence[^>]+number=["\'](\d+)["\']',
            section_xml, re.IGNORECASE,
        )
        if m:
            return int(m.group(1))

        # Способ 2: заголовок секции
        title_m = re.search(
            r'<(?:fb:)?title[^>]*>(.*?)</(?:fb:)?title>',
            section_xml, re.IGNORECASE | re.DOTALL,
        )
        if title_m:
            title_text = re.sub(r'<[^>]+>', '', title_m.group(1))
            # Нормализовать Unicode-символы римских цифр в ASCII: Ⅻ → XII, Ⅰ → I и т.п.
            title_text = unicodedata.normalize('NFKC', title_text)
            # Арабские цифры после ключевых слов
            kw_m = re.search(
                r'(?:книга|том|часть|book|vol(?:ume)?|part|том)\s*[.:\-]?\s*(\d+)',
                title_text, re.IGNORECASE,
            )
            if kw_m:
                return int(kw_m.group(1))
            # Римские цифры после ключевых слов
            # (?=[MDCLXVI]) гарантирует непустое совпадение;
            # V?I{0,3} вместо V?I{1,3} позволяет матчить V, X, XL, XLV и т.п.
            roman_m = re.search(
                r'(?:книга|том|часть|book|vol(?:ume)?|part)\s*[.:\-]?\s*'
                r'((?=[MDCLXVI])M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))',
                title_text, re.IGNORECASE,
            )
            if roman_m and roman_m.group(1):
                n = FB2CompilerService._roman_to_int(roman_m.group(1))
                if n:
                    return n
        return None

    def _extract_body_sections(
        self,
        book: CompilationBook,
        b_lo: int = 1,
        b_hi: int = 0,
    ) -> List[Tuple[int, str, str]]:
        """Разбить предкомпиляцию на секции: [(vol_num, title, body_xml), ...].

        vol_num — реальный номер тома в серии (b_lo … b_hi).

        Алгоритм:
        1. Если <body> блоков столько же, сколько томов (наш формат) —
           каждый <body> = один том, нумеруем с b_lo.
        2. Если один <body> (внешний формат) — пробуем разбить на top-level
           <section> и определить номер тома по <sequence> или заголовку.
           Если номера найдены и покрывают ≥70% секций — используем их.
           Иначе нумеруем секции последовательно с b_lo.
        3. Если секций нет — возвращаем один элемент (весь body).
        """
        stem = plain_stem(book.abs_path)
        if not long_path(book.abs_path).exists():
            return []
        try:
            text = self._read_file_text(book.abs_path)
        except Exception:
            return []

        all_raw_bodies = re.findall(
            r'<(?:fb:)?body(?:\s[^>]*)?>.*?</(?:fb:)?body>',
            text, re.DOTALL | re.IGNORECASE,
        )
        if not all_raw_bodies:
            return []

        # Отфильтровываем сноски — берём только главные тела.
        _NOTES_RE2 = re.compile(r'<(?:fb:)?body[^>]+\bname\s*=\s*["\'](?:notes|footnotes)["\']',
                                re.IGNORECASE)
        raw_bodies = [b for b in all_raw_bodies if not _NOTES_RE2.match(b[:200])]
        if not raw_bodies:
            raw_bodies = all_raw_bodies[:1]

        _title_re = re.compile(
            r'<(?:fb:)?title[^>]*>\s*<(?:fb:)?p[^>]*>(.*?)</(?:fb:)?p>',
            re.IGNORECASE | re.DOTALL,
        )

        def _body_title(xml: str, idx: int) -> str:
            m = _title_re.search(xml)
            return re.sub(r'<[^>]+>', '', m.group(1)).strip() if m else f'{stem} ({idx})'

        expected = b_hi - b_lo + 1 if b_hi >= b_lo else 0

        # --- Случай 0: наш формат — <body id="vol_N"> на каждый том ---
        # _build_fb2 кладёт перед томами отдельный <body> с оглавлением, поэтому
        # тел на одно больше, чем томов, и «Случай 1» не срабатывал: сборник
        # уходил в «Случай 2» и резался по главам — при дописывании тома в
        # существующий сборник прежние тома превращались в «Содержание»,
        # «Глава 1», «Глава 2»… Название тома — без нашего «N. » (сборщик
        # добавит номер сам, иначе «1. 1. Название»).
        vol_bodies = [b for b in raw_bodies
                      if re.match(r'<(?:fb:)?body[^>]*\bid\s*=\s*["\']vol_\d+["\']', b[:200], re.IGNORECASE)]
        if vol_bodies:
            if expected and len(vol_bodies) != expected:
                self._log(f"  ⚠ {book.abs_path.name}: томов в файле {len(vol_bodies)}, "
                          f"по диапазону {b_lo}-{b_hi} — {expected}; нумеруем с {b_lo}")
            return [
                (b_lo + i, re.sub(r'^\d+\.\s+', '', _body_title(bx, i + 1)), bx)
                for i, bx in enumerate(vol_bodies)
            ]

        # --- Случай 1: один <body> на том (без оглавления) ---
        if expected > 0 and len(raw_bodies) == expected:
            return [
                (b_lo + i, _body_title(bx, i + 1), bx)
                for i, bx in enumerate(raw_bodies)
            ]

        # --- Случай 2: один (или нестандартное количество) <body> ---
        # Объединяем все body, ищем top-level <section>
        all_content = '\n'.join(raw_bodies)
        top_sections = self._split_top_level_sections(all_content)

        if not top_sections:
            # Нет секций — возвращаем весь контент как один том
            title = (book.record.file_title or '').strip() or stem
            return [(b_lo, title, all_content)]

        # Regex для вырезания <title> из первой позиции внутри <section>.
        # Пример: <section>\n  <title><p>1. Книга I</p></title>\n  <p>текст...
        # После удаления: <section>\n  <p>текст...
        # Это предотвращает дублирование заголовка: наш <body><title> + оригинальный <section><title>.
        _SEC_TITLE_RE = re.compile(
            r'(<(?:fb:)?section(?:\s[^>]*)?>\s*)<(?:fb:)?title[^>]*>.*?</(?:fb:)?title>',
            re.IGNORECASE | re.DOTALL,
        )

        # Пробуем определить номера томов из содержимого секций
        detected: List[Tuple[Optional[int], str, str]] = []
        for i, sec_xml in enumerate(top_sections, 1):
            vol = self._detect_section_volume(sec_xml)
            raw_title = _body_title(sec_xml, i)
            # Убираем ведущий «N. » из заголовка секции — в _build_fb2 добавим свой индекс.
            # Без этого: "1. 1. Неудержимый. Книга I" вместо "1. Неудержимый. Книга I".
            title = re.sub(r'^\d+\.\s*', '', raw_title).strip() or raw_title
            # Вырезаем <title> из секции — он дублируется как <body><title> в итоговом файле.
            sec_clean = _SEC_TITLE_RE.sub(r'\1', sec_xml, count=1)
            detected.append((vol, title, f'<body>\n{sec_clean}\n</body>'))

        found_vols = [v for v, _, _ in detected if v is not None]
        use_detected = False
        if found_vols and expected > 0:
            in_range = sum(1 for v in found_vols if b_lo <= v <= b_hi)
            use_detected = in_range >= len(found_vols) * 0.7

        if use_detected:
            # Используем найденные номера; секции без номера пропускаем
            result = [
                (v, t, bx)
                for v, t, bx in detected
                if v is not None
            ]
            result.sort(key=lambda x: x[0])
            return result

        # Fallback: нумеруем секции последовательно с b_lo
        return [
            (b_lo + i, t, bx)
            for i, (_, t, bx) in enumerate(detected)
        ]

    def _extract_annotation_text(self, book: CompilationBook) -> str:
        """Извлечь текст <annotation> из FB2 (без тегов, нижний регистр, ё→е)."""
        if not long_path(book.abs_path).exists():
            return ''
        try:
            text = self._read_file_text(book.abs_path)
        except Exception:
            return ''
        # Читаем только до <body> — annotation всегда в <description>
        body_pos = text.lower().find('<body')
        head = text[:body_pos] if body_pos >= 0 else text
        m = re.search(r'<annotation\b[^>]*>(.*?)</annotation>', head, re.DOTALL | re.IGNORECASE)
        if not m:
            return ''
        return re.sub(r'<[^>]+>', ' ', m.group(1)).lower().replace('ё', 'е')

    def _extract_annotation_xml(self, book: CompilationBook) -> str:
        """Извлечь сырой XML блок <annotation>...</annotation> из первой книги."""
        if not long_path(book.abs_path).exists():
            self._log(f"  ⚠ Аннотация: файл не найден {book.abs_path.name}")
            return ''
        try:
            text = self._read_file_text(book.abs_path)
        except Exception as e:
            self._log(f"  ⚠ Аннотация: ошибка чтения {book.abs_path.name}: {e}")
            return ''
        body_pos = text.lower().find('<body')
        head = text[:body_pos] if body_pos >= 0 else text
        # Атрибуты на теге <annotation> допустимы (напр. xml:lang="ru")
        m = re.search(r'(<annotation\b[^>]*>.*?</annotation>)', head, re.DOTALL | re.IGNORECASE)
        if not m:
            self._log(f"  ℹ Аннотация не найдена в {book.abs_path.name}")
        return m.group(1) if m else ''

    def _extract_coverpage_id(self, book: CompilationBook) -> Optional[str]:
        """Извлечь ID бинаря обложки из <coverpage><image l:href="#id"/>."""
        if not long_path(book.abs_path).exists():
            return None
        try:
            text = self._read_file_text(book.abs_path)
        except Exception:
            return None
        m = re.search(
            r'<coverpage>.*?<image[^>]+l:href=["\']#([^"\']+)["\']',
            text, re.DOTALL | re.IGNORECASE,
        )
        return m.group(1) if m else None

    @staticmethod
    def _extract_section_cover_id(body_xml: str, id_remap: dict) -> Optional[str]:
        """Найти обложку конкретной секции body_xml и вернуть переименованный ID.

        Ищет первую `<section>` которая содержит ТОЛЬКО `<image>` (dedicated cover).
        Если такой нет — берёт первый `<image>` в любой секции.
        Возвращает id_remap[orig_id] или None.
        """
        # Паттерн 1: <section[attrs]>\s*<image l:href="#id"/>\s*</section>  (dedicated cover)
        _COVER_SEC = re.compile(
            r'<(?:fb:)?section[^>]*>\s*<(?:fb:)?image[^>]+l:href=["\']#?([^"\']+)["\'][^>]*/?\s*>(?:\s*</(?:fb:)?image>)?\s*</(?:fb:)?section>',
            re.IGNORECASE | re.DOTALL,
        )
        m = _COVER_SEC.search(body_xml)
        if m:
            orig = m.group(1).lstrip('#')
            return id_remap.get(orig)

        # Паттерн 2: первый <image> в теле (менее строгий)
        _ANY_IMG = re.compile(
            r'<(?:fb:)?image[^>]+l:href=["\']#?([^"\']+)["\']',
            re.IGNORECASE,
        )
        m2 = _ANY_IMG.search(body_xml)
        if m2:
            orig = m2.group(1).lstrip('#')
            return id_remap.get(orig)
        return None

    def _extract_binaries(self, book: CompilationBook) -> List[str]:
        """Извлечь все <binary>...</binary> блоки из файла.

        Возвращает список XML-фрагментов, каждый — один <binary> блок.
        """
        if not long_path(book.abs_path).exists():
            return []
        try:
            text = self._read_file_text(book.abs_path)
        except Exception:
            return []
        return re.findall(
            r'<binary\b[^>]*>.*?</binary>',
            text, re.DOTALL | re.IGNORECASE,
        )

    def _extract_metadata(self, book: CompilationBook) -> dict:
        """Извлечь жанр из записи."""
        return {
            'genre': (book.record.metadata_genre or '').strip(),
        }

    def _build_fb2(
        self,
        author: str,
        series: str,
        suffix: str,
        genre: str,
        bodies: List[Tuple[str, str]],
        binaries: Optional[List[str]] = None,
        cover_image_id: Optional[str] = None,
        book_cover_ids: Optional[List[Optional[str]]] = None,
        volume_range: Optional[str] = None,
        annotation: str = '',
    ) -> str:
        """Собрать итоговый FB2 XML из компонентов."""
        # Разбиваем автора на фамилию и имя
        parts = author.strip().split()
        last_name = _html.escape(parts[0]) if parts else ''
        first_name = _html.escape(' '.join(parts[1:])) if len(parts) > 1 else ''

        safe_series = _html.escape(series)
        n_books = len(bodies)
        book_title = f"{safe_series} ({suffix})"

        # Жанр — берём первый, если несколько через запятую
        genre_tag = ''
        if genre:
            first_genre = genre.split(',')[0].strip()
            if first_genre:
                genre_tag = f'  <genre>{_html.escape(first_genre)}</genre>\n'
        if not genre_tag:
            genre_tag = '  <genre>other</genre>\n'

        # <sequence number> — реальный диапазон томов серии (top_lo-top_hi).
        # Это важно для повторного сканирования: пайплайн читает number и
        # определяет позицию компиляции в серии. Без реального диапазона
        # "т. 3-4" получает number="1-2" и занимает позицию 1-2 при ресканировании.
        seq_range = volume_range if volume_range else ('1' if n_books == 1 else f'1-{n_books}')
        sequence_attr = f'name="{safe_series}" number="{seq_range}"'

        coverpage_tag = ''
        if cover_image_id:
            safe_cover_id = _html.escape(cover_image_id)
            coverpage_tag = f'<coverpage><image l:href="#{safe_cover_id}"/></coverpage>\n'

        annotation_tag = f'{annotation}\n' if annotation else ''

        # Описание
        description = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"'
            ' xmlns:l="http://www.w3.org/1999/xlink">\n'
            '<description>\n'
            '<title-info>\n'
            f'{genre_tag}'
            f'<author>\n  <last-name>{last_name}</last-name>\n'
            f'  <first-name>{first_name}</first-name>\n</author>\n'
            f'<book-title>{book_title}</book-title>\n'
            f'{annotation_tag}'
            f'{coverpage_tag}'
            f'<sequence {sequence_attr}/>\n'
            '</title-info>\n'
            '</description>\n'
        )

        # Тела книг — каждая книга в отдельном <body id="vol_N"> с <title>
        body_parts = []
        for idx, (title, body_xml) in enumerate(bodies, 1):
            safe_title = _html.escape(title)
            # Снимаем ВСЕ <body>/<body name="..."> и </body> теги.
            # count=1 создавал вложенные <body> если исходник содержал несколько тел.
            body_content = re.sub(r'<(?:fb:)?body(?:\s[^>]*)?>',  '', body_xml, flags=re.IGNORECASE)
            body_content = re.sub(r'</(?:fb:)?body>',              '', body_content, flags=re.IGNORECASE)
            # Убираем <title>...</title> в первой секции (заменим своим)
            body_content = re.sub(
                r'^\s*<title>.*?</title>',
                '',
                body_content,
                count=1,
                flags=re.DOTALL | re.IGNORECASE
            )
            # Убираем явные namespace-префиксы fb: для совместимости
            body_content = re.sub(r'<fb:', '<', body_content)
            body_content = re.sub(r'</fb:', '</', body_content)

            # Обложка тома — центрированная секция перед содержимым
            cover_section = ''
            vol_cover_id = (book_cover_ids[idx - 1] if book_cover_ids and idx - 1 < len(book_cover_ids) else None)
            if vol_cover_id:
                safe_cid = _html.escape(vol_cover_id)
                cover_section = (
                    f'<section>\n'
                    f'<image l:href="#{safe_cid}"/>\n'
                    f'</section>\n'
                )

            body_parts.append(
                f'<body id="vol_{idx}">\n'
                f'<title><p>{idx}. {safe_title}</p></title>\n'
                f'{cover_section}'
                f'{body_content.strip()}\n'
                f'</body>'
            )

        # Страница оглавления — только если томов больше одного
        toc_body = ''
        if n_books > 1:
            toc_lines = []
            for idx, (title, _) in enumerate(bodies, 1):
                safe_title = _html.escape(title)
                toc_lines.append(f'<p><a l:href="#vol_{idx}">{idx}. {safe_title}</a></p>')
            toc_body = (
                '<body>\n'
                '<section>\n'
                '<title><p>Содержание</p></title>\n'
                + '\n'.join(toc_lines) +
                '\n</section>\n'
                '</body>\n'
            )

        binary_section = ('\n' + '\n'.join(binaries)) if binaries else ''
        raw = description + toc_body + '\n'.join(body_parts) + binary_section + '\n</FictionBook>\n'
        return self._pretty_xml(raw)

    @staticmethod
    def _pretty_xml(xml_str: str) -> str:
        """Форматировать XML с отступами через minidom. Сохраняет UTF-8 декларацию."""
        import xml.dom.minidom as _minidom
        try:
            dom = _minidom.parseString(xml_str.encode('utf-8'))
            pretty = dom.toprettyxml(indent='  ', encoding=None)
            # toprettyxml добавляет свою декларацию — убираем её (у нас уже есть нужная)
            lines = pretty.splitlines()
            if lines and lines[0].startswith('<?xml'):
                lines = lines[1:]
            # Убираем пустые строки, которые minidom вставляет между узлами
            lines = [l for l in lines if l.strip()]
            return '<?xml version="1.0" encoding="utf-8"?>\n' + '\n'.join(lines) + '\n'
        except Exception:
            return xml_str

    # ------------------------------------------------------------------
    # Удаление исходников
    # ------------------------------------------------------------------

    def _delete_sources(self, paths: List[Path]) -> None:
        """Удалить исходные файлы после компиляции."""
        for path in paths:
            try:
                if long_path(path).exists():
                    long_path(path).unlink()
                    ownership_hooks.release(path, file_exists=False)
                    self._log(f"  🗑 Удалён исходник: {path.name}")
                # Удалить папку, если пуста
                parent = path.parent
                if parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
                    self._log(f"  🗑 Удалена пустая папка: {parent.name}")
            except Exception as e:
                self._log(f"  ⚠ Не удалось удалить {path.name}: {e}")
