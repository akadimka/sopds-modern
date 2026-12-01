"""Генераторы FB2 для тестов: книга по параметрам (fb2_book_fabric) и
синтетическая библиотека с контролируемым размером файлов
(build_compile_completeness)."""

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Author:
    """Объект Автор для включения в состав книги.

    Атрибуты:
        first_name: Имя автора
        middle_name: Среднее имя (отчество)
        last_name: Фамилия автора
    """

    first_name: str | None = None
    middle_name: str | None = None
    last_name: str = ""


def fb2_book_fabric(
    title: str | None = None,
    authors: list[Author] | None = None,
    namespace: str | None = None,
    **kwargs,
) -> bytes:
    """Создаёт минимальный FB2-файл для тестов.

    Параметры:
        title: заголовок книги (если не указан, элемент <book-title> будет пустым)
        authors: список авторов (если не указан, элемент <author> не создаётся)
        namespace: пространство имён (по умолчанию FictionBook 2.0)

    Возвращает:
        байтовое представление XML-документа в кодировке UTF-8
    """
    ns = namespace or "http://www.gribuser.ru/xml/fictionbook/2.0"
    root = ET.Element("FictionBook", attrib={"xmlns": ns})

    description = ET.SubElement(root, "description")
    title_info = ET.SubElement(description, "title-info")

    # book-title
    book_title = ET.SubElement(title_info, "book-title")
    if title:
        book_title.text = title

    # authors
    if authors:
        for author in authors:
            author_el = ET.SubElement(title_info, "author")
            if author.first_name:
                first_name_el = ET.SubElement(author_el, "first-name")
                first_name_el.text = author.first_name
            if author.middle_name:
                middle_name_el = ET.SubElement(author_el, "middle-name")
                middle_name_el.text = author.middle_name
            if author.last_name:
                last_name_el = ET.SubElement(author_el, "last-name")
                last_name_el.text = author.last_name

    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(
        root, encoding="utf-8"
    )


# ---------- синтетическая библиотека для тестов выбора предкомпиляции ----------
# Три FB2 одного автора с контролируемым объёмом текста: широкий номинальный
# диапазон («Пенталогия», 1-5) — но текста меньше, чем в двух узких
# переизданиях «1-3» + «4-5» (fb2_compiler.compile_group, выбор best_pre;
# test_compile_completeness*.py). Раньше лежала в tests/data (1,4 МБ),
# теперь строится во временной папке теста.

COMPLETENESS_AUTHOR = "Автор Тест"

COMPLETENESS_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">
<description>
<title-info>
<genre>sf</genre>
<author><first-name>Тест</first-name><last-name>Автор</last-name></author>
<book-title>{title}</book-title>
<sequence name="Серия Тест" number="{num}"/>
</title-info>
</description>
<body>
<title><p>{title}</p></title>
<section><p>{filler}</p></section>
</body>
</FictionBook>
"""

COMPLETENESS_FILES = [
    # (имя файла, заголовок, номер/диапазон, "объём" — сколько раз повторить строку-заполнитель)
    ("Автор Тест - Серия Тест (Серия Тест. Пенталогия).fb2", "Серия Тест. Пенталогия", "1", 2000),
    ("Автор Тест - Серия Тест (Серия Тест 1-3).fb2", "Серия Тест 1-3", "1-3", 6000),
    ("Автор Тест - Серия Тест (Серия Тест 4-5).fb2", "Серия Тест 4-5", "4-5", 6000),
]


def build_compile_completeness(root: Path) -> Path:
    """Записать набор в ``root/Автор Тест/`` и вернуть ``root``."""
    author_dir = Path(root) / COMPLETENESS_AUTHOR
    author_dir.mkdir(parents=True, exist_ok=True)
    for name, title, num, filler_repeat in COMPLETENESS_FILES:
        filler = "Тестовый текст fixture для проверки полноты содержимого. " * filler_repeat
        content = COMPLETENESS_TEMPLATE.format(title=title, num=num, filler=filler)
        (author_dir / name).write_text(content, encoding="utf-8")
    return Path(root)
