"""
Утилиты для работы с FB2 и FB2.ZIP файлами.

fb2.zip — это обычный ZIP-архив, содержащий один .fb2 файл внутри.
Все функции прозрачно работают с обоими форматами.
"""
from __future__ import annotations

import io
import os
import re
import zipfile
from pathlib import Path
from typing import List, Optional, TypeVar

_CONTROL_CHARS_RE = re.compile(r'\s*[\x00-\x1f\x7f]+\s*')

_P = TypeVar('_P', str, Path)
_LONG_PATH_PREFIX = '\\\\?\\'
# MAX_PATH — 260 символов с завершающим нулём, у папок — 248; с запасом.
_WIN_LONG_PATH_FROM = 240


def long_path(path: _P) -> _P:
    """Путь для обращения к файлу на диске (открыть, проверить, переместить).

    Windows без включённой поддержки длинных путей (LongPathsEnabled=0) не
    открывает файл, если путь длиннее 260 символов: open/stat падают, а
    exists() отвечает False. Реальный случай (Test1, 2026-11-25):
    «Акунин Борис - Сборник\\История\\Библиотека проекта Б. Акунина История
    Российского государства\\Том I…\\Документальные дополнения\\IДД-01. …» —
    23 книги из 47 шли в CSV с «[unknown]»/«[no title]», а синхронизация
    молча пропустила бы их. С префиксом \\\\?\\ ограничения нет.

    Только для вызовов ОС: в ключах словарей, сравнениях, `relative_to` и
    в записях владения — путь как есть (префикс зависит от длины, у
    соседних файлов одной папки он может быть разным). На других ОС —
    путь без изменений."""
    if os.name != 'nt':
        return path
    s = os.fspath(path)
    if len(s) < _WIN_LONG_PATH_FROM or s.startswith(_LONG_PATH_PREFIX):
        return path
    s = _with_long_prefix(s)
    return Path(s) if isinstance(path, Path) else s


def _with_long_prefix(s: str) -> str:
    s = os.path.abspath(s)
    return (_LONG_PATH_PREFIX + 'UNC' + s[1:]) if s.startswith('\\\\') else _LONG_PATH_PREFIX + s


def replace_control_chars(value: str) -> str:
    """Управляющие символы (перевод строки, табуляция…) в имени файла/папки —
    на пробел (баг №162): из названия книги «Чудовище маяка\\nи другие
    хонкаку» синхронизация делала имя файла с переводом строки. Пробелы
    схлопываются только вокруг заменённого — двойные пробелы, бывшие в
    имени изначально, не трогаются."""
    return _CONTROL_CHARS_RE.sub(' ', value or '')


def fb2_rglob(directory: Path) -> List[Path]:
    """Рекурсивно найти все FB2 и FB2.ZIP файлы в каталоге.

    На Windows обход идёт через префикс \\\\?\\ (`long_path`): папку длиннее
    248 символов rglob иначе молча пропускает, и её книги не попадали бы
    в CSV. Пути в результате — в том же виде, что `directory`, без префикса."""
    root = Path(directory)
    walk_root = root
    if os.name == 'nt' and not str(root).startswith(_LONG_PATH_PREFIX):
        walk_root = Path(_with_long_prefix(str(root)))
    found = list(walk_root.rglob('*.fb2')) + list(walk_root.rglob('*.fb2.zip'))
    if walk_root != root:
        found = [root / p.relative_to(walk_root) for p in found]
    return sorted(found, key=lambda p: str(p).lower())


MAX_FB2_UNCOMPRESSED_SIZE = 200 * 1024 * 1024  # 200 МБ — см. read_fb2_bytes (баг №97)

# Баг №136: <description> обычно в начале файла, и метаданные читаются из
# первых 64 КБ. Но бывают файлы, где перед ним стоит <binary> с обложкой
# («Нанана-Нана - Покорять подземелье…\01. Том 1.fb2»: <title-info> на
# 181-м КБ) — тогда жанр, автор и название не находились, и смена жанра
# «не срабатывала». Если в прочитанном начале нет конца <title-info>,
# дочитываем, но не дальше этого предела.
TITLE_INFO_SCAN_LIMIT = 32 * 1024 * 1024
TITLE_INFO_END_RE = re.compile(r'</(?:[\w.-]+:)?title-info\s*>')
_TITLE_INFO_END_BYTES_RE = re.compile(rb'</(?:[\w.-]+:)?title-info\s*>')


_XML_ENCODING_RE = re.compile(r'(<\?xml[^>]*encoding\s*=\s*["\'])[^"\']+(["\'])')


def norm_encoding(name: str) -> str:
    return (name or '').lower().replace('-', '').replace('_', '')


_NON_ASCII = bytes(range(128, 256))


def declared_encoding_lies(raw: bytes, declared: Optional[str]) -> bool:
    """Объявлена не-UTF кодировка, а текст на деле в UTF-8.

    Встречаются FB2 с encoding="latin-1" и текстом в UTF-8 («Мамбурин Харитон
    - Криндж»). latin-1 декодирует любые байты, поэтому такой файл читался
    без ошибки — кириллицей-мешаниной, — а при записи новых тегов кириллица
    молча становилась «????». Русский текст в cp1251/koi8-r как UTF-8 почти
    весь не читается, а здесь не читаются единицы байтов: во всех 6 таких
    книгах библиотеки (сервер 2026-11-02) — 1–2 битых символа в тексте,
    опечатки исходника. Поэтому допускается один битый байт на тысячу
    не-ASCII.
    """
    if not declared or norm_encoding(declared) in ('utf8', 'utf8sig', 'utf16', 'utf16le', 'utf16be'):
        return False
    non_ascii = len(raw) - len(raw.translate(None, _NON_ASCII))
    if not non_ascii:
        return False
    bad = raw.decode('utf-8', errors='replace').count('\ufffd') - raw.count(b'\xef\xbf\xbd')
    return bad * 1000 <= non_ascii


def decode_mislabeled_utf8(raw: bytes, declared: Optional[str]) -> Optional[str]:
    """Текст файла, если декларация врёт (`declared_encoding_lies`), иначе
    None. Битые байты исходника — «\\ufffd»: в настоящей кодировке их всё
    равно не прочесть."""
    if not declared_encoding_lies(raw, declared):
        return None
    return raw.decode('utf-8', errors='replace')


def set_xml_encoding(text: str, encoding: str) -> str:
    """Кодировка в XML-декларации — та, в которой файл будет записан."""
    if norm_encoding(encoding) in ('utf8', 'utf8sig'):
        encoding = 'utf-8'
    return _XML_ENCODING_RE.sub(lambda m: m.group(1) + encoding + m.group(2), text, count=1)


def read_fb2_head(path: Path, head_bytes: int = 65536) -> bytes:
    """Начало FB2 (байты XML, в т.ч. из .fb2.zip), гарантированно включающее
    конец <title-info>, если он есть в пределах TITLE_INFO_SCAN_LIMIT."""
    if path.name.lower().endswith('.zip'):
        raw = read_fb2_bytes(path)
        end = _TITLE_INFO_END_BYTES_RE.search(raw, 0, TITLE_INFO_SCAN_LIMIT)
        return raw[:max(head_bytes, end.end() if end else head_bytes)]
    with open(long_path(path), 'rb') as f:
        data = f.read(head_bytes)
        searched_from = 0
        while not _TITLE_INFO_END_BYTES_RE.search(data, searched_from) \
                and len(data) < TITLE_INFO_SCAN_LIMIT:
            chunk = f.read(4 * head_bytes)
            if not chunk:
                break
            # тег может разрезаться границей куска — перекрытие в 64 байта
            searched_from = max(0, len(data) - 64)
            data += chunk
    return data


def read_fb2_bytes(path: Path) -> bytes:
    """Прочитать содержимое FB2 (XML) из файла или zip-архива."""
    raw = long_path(Path(path)).read_bytes()
    if raw[:2] == b'PK':
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                names = zf.namelist()
                fb2_name = next(
                    (n for n in names if n.lower().endswith('.fb2')),
                    names[0] if names else None,
                )
                if fb2_name:
                    # Баг №97: без этой проверки крошечный по размеру
                    # .fb2.zip с объявленным огромным распакованным
                    # размером (zip-bomb) полностью разворачивался бы в
                    # память через zf.read() — этот путь дёргается на
                    # каждый файл при хешировании (metadata_cache.py),
                    # синхронизации и компиляции, не только при разборе
                    # одного конкретного файла.
                    if zf.getinfo(fb2_name).file_size > MAX_FB2_UNCOMPRESSED_SIZE:
                        raise ValueError(
                            f"'{fb2_name}' in {path.name} declares "
                            f"{zf.getinfo(fb2_name).file_size} bytes uncompressed "
                            f"(> {MAX_FB2_UNCOMPRESSED_SIZE}) - refusing, looks like a zip bomb"
                        )
                    return zf.read(fb2_name)
        except Exception:
            pass
    return raw


_DESCRIPTION_END_BYTES_RE = re.compile(rb'</(?:[\w.-]+:)?description\s*>')
_DESCRIPTION_CHUNK = 256 * 1024


def _read_until_description_end(stream) -> bytes:
    data = stream.read(_DESCRIPTION_CHUNK)
    searched_from = 0
    while not _DESCRIPTION_END_BYTES_RE.search(data, searched_from):
        chunk = stream.read(4 * _DESCRIPTION_CHUNK)
        if not chunk:
            break
        # тег может разрезаться границей куска — перекрытие в 64 байта
        searched_from = max(0, len(data) - 64)
        data += chunk
    return data


def read_fb2_description(path: Path) -> bytes:
    """Начало XML FB2 до </description> включительно (может быть чуть
    дальше); нет такого тега — весь XML. Те же байты, что начало
    read_fb2_bytes (архив — по тем же правилам, при ошибке — сами байты
    файла), но без текста книги: заголовок — несколько килобайт, текст —
    мегабайты, а разбор метаданных всё равно останавливается на
    </description> (полный разбор Test2 читал 42 ГБ)."""
    with open(long_path(Path(path)), 'rb') as f:
        if f.read(2) != b'PK':
            f.seek(0)
            return _read_until_description_end(f)
        try:
            f.seek(0)
            with zipfile.ZipFile(f) as zf:
                names = zf.namelist()
                fb2_name = next(
                    (n for n in names if n.lower().endswith('.fb2')),
                    names[0] if names else None,
                )
                if fb2_name:
                    if zf.getinfo(fb2_name).file_size > MAX_FB2_UNCOMPRESSED_SIZE:
                        raise ValueError(f"'{fb2_name}' in {Path(path).name}: looks like a zip bomb")
                    with zf.open(fb2_name) as member:
                        return _read_until_description_end(member)
        except Exception:
            pass
        f.seek(0)
        return f.read()


def write_fb2_bytes(path: Path, xml_bytes: bytes) -> None:
    """Записать XML обратно в файл с сохранением формата (zip или plain).

    Если файл был zip — пересохраняет zip с тем же именем внутри архива.
    """
    if path.name.lower().endswith('.fb2.zip'):
        inner_name = path.name[:-4]  # strip .zip → "book.fb2"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr(inner_name, xml_bytes)
        long_path(path).write_bytes(buf.getvalue())
    else:
        # Для обычного .fb2 — просто запись
        long_path(path).write_bytes(xml_bytes)


def compress_fb2_file(path: Path) -> int:
    """Сжать плоский .fb2 файл в .fb2.zip рядом, удалить оригинал.

    Пишет во временный файл, проверяет его round-trip (распакованное
    содержимое совпадает с оригиналом побайтово) и только потом заменяет
    оригинал — при сбое посреди операции реальный файл не теряется.

    Returns:
        Число освобождённых байт (может быть отрицательным для очень
        маленьких файлов, где zip-заголовок съедает всю экономию).

    Raises:
        ValueError: если path уже .fb2.zip.
        Exception: при ошибке чтения/записи/round-trip — оригинал не тронут.
    """
    if path.name.lower().endswith('.fb2.zip'):
        raise ValueError(f"Уже сжат: {path}")

    path = long_path(path)
    target = path.with_name(path.name + '.zip')
    tmp = path.with_name(path.name + '.zip.tmp')
    # Рядом уже лежит «книга.fb2.zip» — rename молча перезаписал бы его
    # (на POSIX), а там может быть другая редакция/текст.
    if target.exists():
        raise FileExistsError(f"Уже есть {target.name} — не перезаписываю")
    original_bytes = path.read_bytes()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr(path.name, original_bytes)
    zip_bytes = buf.getvalue()

    tmp.write_bytes(zip_bytes)
    try:
        with zipfile.ZipFile(tmp) as zf:
            if zf.read(path.name) != original_bytes:
                raise ValueError("Round-trip проверка не прошла: содержимое не совпадает")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    original_size = path.stat().st_size
    # Сначала архив под своим именем, потом удаление оригинала: при сбое между
    # шагами остаются оба файла, а не один .tmp.
    tmp.rename(target)
    path.unlink()
    return original_size - len(zip_bytes)


def has_fb2_files(directory: Path) -> bool:
    """True если в директории есть хотя бы один FB2/FB2.ZIP файл."""
    for _ in directory.rglob('*.fb2'):
        return True
    for _ in directory.rglob('*.fb2.zip'):
        return True
    return False


_DECLARED_ENCODING_RE = re.compile(rb'<\?xml[^>]*encoding\s*=\s*["\']([^"\']+)["\']')
_BINARY_RE = re.compile(r'<binary\b.*?</binary>', re.S | re.I)
_TAG_RE = re.compile(r'<[^>]+>')
_SPACE_RE = re.compile(r'\s+')


def fb2_body_text(raw: bytes) -> str:
    """Текст книги без описания: всё от первого <body> — теги, картинки
    (<binary>) и разница в пробелах убраны, сущности раскрыты. Два файла с
    одинаковым текстом — одна книга, даже если в описании (<description>)
    разные авторы, даты или жанры (2026-11-26: «Заступник» Аржанова — в
    библиотеке один автор, во входящих он и Вольт)."""
    import html

    m = _DECLARED_ENCODING_RE.search(raw[:200])
    declared = m.group(1).decode('ascii', 'replace') if m else 'utf-8'
    text = decode_mislabeled_utf8(raw, declared)
    if text is None:
        try:
            text = raw.decode(declared, errors='replace')
        except LookupError:
            text = raw.decode('utf-8', errors='replace')
    start = text.find('<body')
    if start < 0:
        return ''
    body = _BINARY_RE.sub(' ', text[start:])
    return _SPACE_RE.sub(' ', html.unescape(_TAG_RE.sub(' ', body))).strip()
