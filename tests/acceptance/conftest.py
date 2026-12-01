"""Acceptance-тесты: HTTP-клиент, полный стек Django, фиды, сериализация."""

from pathlib import Path

import pytest

_HERE = Path(__file__).parent


def pytest_collection_modifyitems(config, items):
    # Хук conftest видит все собранные тесты, а не только свои: маркер — только
    # тестам этой папки (иначе каждый тест получал все три маркера слоёв).
    for item in items:
        if _HERE in Path(item.path).parents:
            item.add_marker(pytest.mark.acceptance)
