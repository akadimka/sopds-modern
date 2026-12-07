"""Ускорения объёмных операций (2026-12-04): кэши и параллельное чтение не
меняют результат.

- Кэш метаданных Pass 1 проверяет попадание по пути, времени изменения и
  размеру, а не по MD5 всего файла (раньше попадание читало файл целиком).
- Разбор метаданных SAX останавливается на </description>: title-info —
  внутри description, текст книги разбирать не нужно (на всех 24 575
  файлах Test2 результат тот же, 45 → 5 мс на файл).
- Индекс текстов библиотеки читает файлы в несколько процессов, в порядке
  списка.
- collection_keywords разбора папок перечитываются при изменении настроек,
  а не на каждое имя папки.
"""
import os

from fb2parser_core import library_memory
from fb2parser_core.fb2_sax_extractor import FB2SAXExtractor
from fb2parser_core.metadata_cache import MetadataCache
from fb2parser_core.passes import folder_author_parser

_BODY_PARA = "<p>" + "Длинный абзац текста книги, который идёт в отпечаток. " * 3 + "{n}</p>"


def _fb2(title: str, *, body_paras: int = 5, body_tail: str = "") -> bytes:
    body = "".join(_BODY_PARA.format(n=i) for i in range(body_paras))
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
        "<description><title-info><genre>sf</genre>"
        "<author><first-name>Иван</first-name><last-name>Петров</last-name></author>"
        f"<book-title>{title}</book-title>"
        '<sequence name="Серия" number="2"/></title-info></description>'
        f"<body><section>{body}{body_tail}</section></body></FictionBook>"
    ).encode("utf-8")


def test_cache_hit_needs_same_mtime_and_size(tmp_path):
    book = tmp_path / "book.fb2"
    book.write_bytes(_fb2("Первая"))
    cache = MetadataCache(tmp_path / "cache.db")
    cache.cache_metadata(book, {"title": "Первая"})
    assert cache.get_cached_metadata(book)[0] == {"title": "Первая"}

    # Содержимое другое (другой размер), время изменения — прежнее: промах.
    st = book.stat()
    book.write_bytes(_fb2("Вторая книга"))
    os.utime(book, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert book.stat().st_mtime == st.st_mtime
    assert cache.get_cached_metadata(book) == (None, "")


def test_content_hash_is_sha_of_xml_head(tmp_path):
    """content_hash — SHA-256 первых 256 КБ XML (и у .fb2.zip — распакованного),
    хотя файл теперь читается не целиком."""
    import hashlib
    import zipfile

    from fb2parser_core.fb2_utils import read_fb2_bytes

    plain = tmp_path / "big.fb2"
    plain.write_bytes(_fb2("Большая", body_paras=3000))
    assert plain.stat().st_size > 256 * 1024
    packed = tmp_path / "big.fb2.zip"
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("big.fb2", plain.read_bytes())
    cache = MetadataCache(tmp_path / "cache.db")
    for path in (plain, packed):
        expected = hashlib.sha256(read_fb2_bytes(path)[:256 * 1024]).hexdigest()
        assert cache.cache_metadata(path, {}) == expected


def test_cache_batch_writes_on_exit(tmp_path):
    books = []
    for i in range(3):
        book = tmp_path / f"b{i}.fb2"
        book.write_bytes(_fb2(f"Книга {i}"))
        books.append(book)
    cache = MetadataCache(tmp_path / "cache.db")
    with cache.batch():
        for i, book in enumerate(books):
            cache.cache_metadata(book, {"title": f"Книга {i}"})
        assert cache.get_cached_metadata(books[0]) == (None, "")   # ещё не записано
    assert [cache.get_cached_metadata(b)[0] for b in books] == [{"title": f"Книга {i}"} for i in range(3)]
    cache.cache_metadata(books[0], {"title": "снова"})              # вне batch — сразу
    assert cache.get_cached_metadata(books[0])[0] == {"title": "снова"}


def test_cache_rows_without_size_are_misses(tmp_path):
    """Записи старого кэша (до колонки size) не выдаются как попадание."""
    import sqlite3

    book = tmp_path / "book.fb2"
    book.write_bytes(_fb2("Первая"))
    cache = MetadataCache(tmp_path / "cache.db")
    cache.cache_metadata(book, {"title": "Первая"})
    with sqlite3.connect(tmp_path / "cache.db") as conn:
        conn.execute("UPDATE file_metadata SET size = NULL")
    assert cache.get_cached_metadata(book) == (None, "")


def test_sax_metadata_stops_at_description_end(tmp_path):
    # Битый текст после description не мешает и не разбирается.
    book = tmp_path / "book.fb2"
    book.write_bytes(_fb2("Название", body_paras=2000, body_tail="<p>не закрыт<b></p>"))
    meta = FB2SAXExtractor()._extract_all_metadata_at_once(book)
    assert meta == {"title": "Название", "authors": "Иван Петров", "series": "Серия",
                    "series_number": "2", "genre": "sf"}


def test_description_head_is_prefix_of_full_xml(tmp_path):
    """read_fb2_description — начало того же XML, что read_fb2_bytes, до
    </description>; у .fb2.zip — из архива; нет description — весь файл."""
    import zipfile

    from fb2parser_core.fb2_utils import read_fb2_bytes, read_fb2_description

    plain = tmp_path / "big.fb2"
    plain.write_bytes(_fb2("Большая", body_paras=6000))
    packed = tmp_path / "big.fb2.zip"
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("big.fb2", plain.read_bytes())
    for path in (plain, packed):
        head, full = read_fb2_description(path), read_fb2_bytes(path)
        assert b"</description>" in head and full.startswith(head) and len(head) < len(full)
    bare = tmp_path / "bare.fb2"
    bare.write_bytes(b"<FictionBook><body><p>text</p></body></FictionBook>")
    assert read_fb2_description(bare) == bare.read_bytes()
    meta = FB2SAXExtractor()._extract_all_metadata_at_once(packed)
    assert meta["title"] == "Большая" and meta["authors"] == "Иван Петров"


def test_index_parallel_read_keeps_order(tmp_path, monkeypatch):
    """Обычные .fb2 и .fb2.zip вперемешку (как на серверах) — в порядке списка."""
    import zipfile

    rels = []
    for i in range(12):
        content = _fb2(f"Книга {i}", body_paras=40 + i * 30)
        rel = f"Жанр/Автор/Книга {i}.fb2" + (".zip" if i % 2 else "")
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if i % 2:
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(f"Книга {i}.fb2", content)
        else:
            path.write_bytes(content)
        rels.append(rel)
    sequential = [tp for _ev, tp in (library_memory.read_evidence_and_print(tmp_path / r) for r in rels)]
    monkeypatch.setattr(library_memory, "PARALLEL_MIN_FILES", 2)
    parallel = [tp for _ev, tp in library_memory.read_many(tmp_path, rels)]
    assert parallel == sequential and all(tp is not None and tp.paras for tp in parallel)
    assert [tp.paras for tp in parallel] == sorted(tp.paras for tp in parallel)


def test_collection_keywords_follow_settings_file(tmp_path, monkeypatch):
    monkeypatch.setattr(folder_author_parser, "_SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(folder_author_parser, "_keywords_cache", {})
    config = tmp_path / "config.json"
    config.write_text('{"collection_keywords": ["Подборка"]}', encoding="utf-8")
    assert folder_author_parser._collection_keywords() == ["Подборка"]
    config.write_text('{"collection_keywords": ["Подборка", "Лучшее"]}', encoding="utf-8")
    assert folder_author_parser._collection_keywords() == ["Подборка", "Лучшее"]


def test_pattern_tokens_shared_between_matchers():
    from fb2parser_core.block_level_pattern_matcher import BlockLevelPatternMatcher

    a, b = BlockLevelPatternMatcher(), BlockLevelPatternMatcher()
    pattern = "Author - Title (Series. service_words)"
    assert a.tokenize_pattern(pattern) is b.tokenize_pattern(pattern)
    assert [blk["type"] for blk in a.tokenize_pattern(pattern)] == ["Author", "Title", "Series"]
    assert a.tokenize_filename("Петров Иван - Книга (Серия)") == \
        b._tokenize_filename("Петров Иван - Книга (Серия)")
