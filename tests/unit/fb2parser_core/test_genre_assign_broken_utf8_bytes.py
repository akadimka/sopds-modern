"""Жанр в UTF-8-файле с единичными битыми байтами (2026-12-04).

Реальный случай: «Книжная полка Дозора» на основном сервере — «Артемьев
Роман. Отец Народа.fb2» (1 МБ) и «Newton is not bald…» (10 МБ), объявлены
encoding="utf-8", в тексте по 2 обрывка символов. Строгий UTF-8 падал,
перебор кодировок доходил до latin-1, кириллический жанр не записывался
(баг №139 правильно не давал испортить файл) — книги навсегда оставались в
папке наблюдения: «kept by the synchronization».
"""
from fb2parser_core.genre_assign import (
    MAX_BROKEN_UTF8_BYTES,
    GenreAssignmentService,
    _utf8_with_few_broken_bytes,
)

_HEAD = (
    '<?xml version="1.0" encoding="utf-8"?>\r\n'
    '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
    "<description><title-info><genre>sf</genre><book-title>Отец Народа</book-title>"
    "</title-info></description><body><section><p>"
).encode("utf-8")
_TAIL = "</p></section></body></FictionBook>\r\n".encode("utf-8")


def _book(tmp_path, broken: int):
    # обрывок символа: \x91 без ведущего байта, как в «…у нас \x91три…»
    text = b"".join("Театров у нас ".encode("utf-8") + b"\x91" + "три, но".encode("utf-8")
                    for _ in range(broken))
    path = tmp_path / "book.fb2"
    path.write_bytes(_HEAD + text + _TAIL)
    return path, text


def test_genre_written_and_broken_bytes_kept_as_they_were(tmp_path):
    path, text = _book(tmp_path, 2)

    assert GenreAssignmentService()._assign_genre_to_file(path, "Фантастика") is True

    data = path.read_bytes()
    assert "<genre>Фантастика</genre>".encode("utf-8") in data and b"<genre>sf</genre>" not in data
    assert text in data                                   # битые байты и текст — байт в байт
    assert data.startswith(b'<?xml version="1.0" encoding="utf-8"?>\r\n')
    assert "Отец Народа".encode("utf-8") in data          # не перекодирован в latin-1


def test_only_a_few_broken_bytes_in_a_utf8_file_count_as_utf8(tmp_path):
    few, _ = _book(tmp_path, MAX_BROKEN_UTF8_BYTES)
    assert _utf8_with_few_broken_bytes(few.read_bytes(), "utf-8") is not None
    assert _utf8_with_few_broken_bytes(few.read_bytes(), None) is not None        # без декларации
    # много битых байтов — файл, скорее всего, не в UTF-8: прежний перебор кодировок
    many, _ = _book(tmp_path, MAX_BROKEN_UTF8_BYTES + 1)
    assert _utf8_with_few_broken_bytes(many.read_bytes(), "utf-8") is None
    # объявлен в другой кодировке — не наше дело
    assert _utf8_with_few_broken_bytes(few.read_bytes(), "windows-1251") is None
    # целый UTF-8 — не сюда (читается обычным путём)
    assert _utf8_with_few_broken_bytes(_HEAD + _TAIL, "utf-8") is None
