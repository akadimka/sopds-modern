"""Unit-тесты: без Django, без БД, без HTTP.

Фикстуры из ``tests/conftest.py`` (BytesIO, ZIP-тесты) доступны.
Фикстуры из ``tests/fixtures/`` не требуются — они для Django.
"""

from pathlib import Path

import pytest

_HERE = Path(__file__).parent


def pytest_collection_modifyitems(config, items):
    # Хук conftest видит все собранные тесты, а не только свои: маркер — только
    # тестам этой папки (иначе каждый тест получал все три маркера слоёв).
    for item in items:
        if _HERE in Path(item.path).parents:
            item.add_marker(pytest.mark.unit)
