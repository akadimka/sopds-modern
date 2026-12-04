"""
Folder Author Parser - Modular Edition

PASS0 + PASS1 + PASS2 architecture for parsing author names from folder names.

Reference: REGEN_CSV_ARCHITECTURE.md - Section 3.1 (Folder Hierarchy)
"""

import os
from pathlib import Path

from ...keyword_match import starts_with_keyword
from .pass0_structural_analysis import analyze_structure
from .pass1_pattern_selection import select_pattern
from .pass2_author_extraction import extract_author

# Blacklist categories загружаются из конфига в функциях

_SETTINGS_DIR = Path(__file__).resolve().parent.parent.parent.parent / 'fb2_data' / 'settings'
_keywords_cache: dict = {}


def _collection_keywords() -> list:
    """collection_keywords из настроек (баг №88). Настройки перечитываются,
    только когда изменился config.json или app_settings.json: раньше они
    читались и копировались на каждое имя папки — 10 тыс. раз за разбор
    Test2, около 40 с. Не читаются — пустой список."""
    config = _SETTINGS_DIR / 'config.json'
    stamp = []
    for p in (config, _SETTINGS_DIR / 'app_settings.json'):
        try:
            st = os.stat(p)
            stamp.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamp.append(None)
    stamp = tuple(stamp)
    if _keywords_cache.get('stamp') != stamp:
        try:
            from ...settings_manager import SettingsManager
            keywords = SettingsManager(str(config)).get_list('collection_keywords') or []
        except Exception:
            keywords = []
        _keywords_cache.update(stamp=stamp, keywords=keywords)
    return _keywords_cache['keywords']


def parse_author_from_folder_name(folder_name: str,
                                   male_names: set = None,
                                   female_names: set = None,
                                   _split_dash: bool = True) -> str:
    """
    Parses author name from a folder name using PASS0+PASS1+PASS2 architecture.
    
    Returns empty string if:
    - folder_name is in the blacklist (category folders like "Серия", "Сборник")
    - folder_name doesn't match any known pattern
    - folder_name is too generic/not an author name
    
    Args:
        folder_name: The folder name to parse
        
    Returns:
        Author name (surname + name) or empty string
        
    Examples:
        "Волков Тим" → "Волков Тим"
        "Живовы Георгий и Геннадий" → "Живовы Георгий; Живовы Геннадий"
        "МВП-2 (1) Одиссея (Чернов)" → "Чернов"
        "Защита Периметра (Абенд Эдвард)" → "Абенд Эдвард"
        "Максим Шаттам - Собрание сочинений" → "Максим Шаттам"
        "Иван Петров, Сергей Иванов" → "Иван Петров; Сергей Иванов"
        "(Боевой отряд) Петров И." → "Петров И."
        "Серия" → ""  (blacklist)
        "Демонолог" → ""  (single word)
    """
    
    if not folder_name or not folder_name.strip():
        return ""

    name = folder_name.strip()

    # Папка из ровно одной буквы — алфавитный указатель ("Ю", "С", "А"…),
    # никогда не настоящее имя автора, даже если эта буква сама по себе
    # совпадает с редким именем в словаре (напр. "Ю" — есть в male_names).
    # Реальный случай (docs/quality-roadmap.md, баг №49): "Азбука Социальной
    # Фантастики (833)\Ю\Юдин Борис Петрович\*.fb2" — папка "Ю" кэшировалась
    # как автор с низкой уверенностью, из-за чего РЕАЛЬНАЯ папка автора
    # "Юдин Борис Петрович" считалась "конфликтующей с родителем" и
    # ошибочно принималась за подсерию вместо автора.
    if len(name) == 1 and name.isalpha():
        return ""

    # ==================== Check blacklist ====================
    # Встроенный список категорийных слов — всегда участвует в проверке,
    # независимо от того, доступен ли config.json (см. ниже).
    _BUILTIN_BLACKLIST = [
        'Серия', 'Сборник', 'Коллекция', 'Антология', 'Цикл', 'Подборка',
        'Архив', 'Разное', 'Другое', 'Unknown', 'Various'
    ]
    # Дополняем из конфига. SettingsManager() без config_path всегда
    # бросал TypeError (обязательный позиционный аргумент) — раньше это
    # тихо проглатывалось except'ом ниже, и collection_keywords из
    # config.json никогда не применялся (баг №88). Путь по умолчанию — как
    # в fb2_compiler.py. ВАЖНО: список из конфига ДОБАВЛЯЕТСЯ к встроенному,
    # а не заменяет его — collection_keywords в реальном config.json не
    # содержит часть встроенных слов ("Цикл", "Архив", "Разное", "Другое",
    # "Подборка", "Серия"), и простая замена расблокировала бы такие папки
    # как "авторов" (проверено вручную на реальном config.json).
    collection_keywords = _collection_keywords()

    name_lower = name.lower()
    for word in _BUILTIN_BLACKLIST:
        if name_lower.startswith(word.lower()):
            return ""  # This is a category, not an author
    # Маркеры из конфига — по границе слова (баг №130): иначе «топ» отсекал
    # папку «Топоров Владимир».
    if any(starts_with_keyword(name_lower, kw) for kw in collection_keywords):
        return ""
    
    # ==================== PRE-PASS: Strip dot-as-word-separator ====================
    # Folders like "Бах. Ричард" use ". " as a separator between surname and first name.
    # Replace ". " with " " when the word before the dot:
    #   - is >= 3 chars long (not a single-letter initial)
    #   - ends in a lowercase letter (not an abbreviation like "Дж." or "МИФ.")
    #   - contains no internal dots (not "Дж.Дж." or "С.Дж.")
    import re as _re_pre
    def _strip_dot_separator(s: str) -> str:
        def _repl(m: '_re_pre.Match') -> str:
            word = m.group(1)
            nxt = m.group(2)
            if len(word) >= 3 and word[-1].islower() and '.' not in word:
                return word + ' ' + nxt
            return m.group(0)
        return _re_pre.sub(r'(\S+)\. ([А-ЯЁA-Z])', _repl, s)
    name = _strip_dot_separator(name)

    # ==================== PRE-PASS: «Автор(ы) - Серия» ====================
    # Баг №135: «Гарри Гаррисон, Том Шиппи - Молот и Крест» разбиралось
    # целиком, «и» в названии серии считалось разделителем соавторов:
    # «Гарр Гаррисон, Том Шиппи - Молот; Гарр Крест». Если до « - » —
    # имена (есть известное личное имя), автор берётся только оттуда —
    # но лишь когда разбор целиком не дал автора или оставил в нём « - »:
    # удачные прежние результаты («Питер В. Бретт - Война с демонами» →
    # «Питер В. Бретт») не трогаем.
    _dash_m = _re_pre.match(r'^(.+?)\s+[-–—]\s+(.+)$', name) if _split_dash else None
    if _dash_m and not _re_pre.search(r'\d', _dash_m.group(1)):
        _head = _dash_m.group(1).strip()
        _known = {n.lower().replace('ё', 'е') for n in (male_names or set()) | (female_names or set())}
        _head_words = {w.lower().replace('ё', 'е') for w in _re_pre.split(r'[\s,;]+', _head) if w}
        if _known and _head_words & _known:
            _whole = parse_author_from_folder_name(name, male_names, female_names, _split_dash=False)
            if _whole and not _re_pre.search(r'\s[-–—]\s', _whole):
                return _whole
            _head_author = parse_author_from_folder_name(_head, male_names, female_names)
            return _head_author or _whole

    # ==================== PASS0: Structural Analysis ====================
    struct_info = analyze_structure(name)

    # ==================== PASS1: Pattern Selection ====================
    pattern = select_pattern(struct_info,
                              male_names=male_names or set(),
                              female_names=female_names or set())

    # ==================== PASS2: Author Extraction ====================
    author = extract_author(struct_info, pattern)

    if author:
        return author

    # ==================== FALLBACK: Strip middle initials ====================
    # PASS0-2 не распознали имя вообще — пробуем ещё раз, убрав инициал
    # среднего имени. Западные авторы в переводных изданиях часто фигурируют
    # так: "Роберт Дж. Сойер", "Джордж Р.Р. Мартин", "Филип К. Дик" — для
    # PASS0-2 инициал посреди строки не Имя и не Фамилия, и всё имя целиком
    # не распознаётся. Только ФОЛЛБЭК (после провала основного парсинга), а
    # не безусловный пре-пасс — иначе он перехватывает уже корректно
    # обрабатываемые паттерны вида "Фамилия И.О" (короткая форма для них
    # означала бы отбросить инициал, который основной парсер и так сохраняет).
    # Отличаем инициал от отчества/второго имени по ДЛИНЕ (≤3 буквы) и
    # обязательной точке — не по регистру: "Дж." (транслитерация J.) пишется
    # со строчной "ж", а "Михайловна" длиннее 3 букв и точки не имеет вовсе.
    _initials_m = _re_pre.match(
        r'^(\S+)\s+((?:[А-ЯЁA-Z][а-яёa-z]{0,2}\.\s*)+)(\S.*)$', name,
    )
    if _initials_m:
        first, _initials, rest = _initials_m.groups()
        if not first.endswith('.'):
            stripped = f'{first} {rest}'
            struct_info2 = analyze_structure(stripped)
            pattern2 = select_pattern(struct_info2,
                                       male_names=male_names or set(),
                                       female_names=female_names or set())
            author = extract_author(struct_info2, pattern2)

    return author


__all__ = [
    'parse_author_from_folder_name',
    'analyze_structure',
    'select_pattern',
    'extract_author',
]
