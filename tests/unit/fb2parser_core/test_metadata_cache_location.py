"""Кэш метаданных Pass 1 (metadata_cache.MetadataCache) — по умолчанию рядом с
пакетом fb2parser_core, а не в текущей папке процесса: раньше файл
metadata_cache.db появлялся там, откуда запущен процесс (корень проекта,
src/, рабочая папка службы), и у каждого способа запуска был свой кэш."""
from pathlib import Path

import fb2parser_core
from fb2parser_core import metadata_cache
from fb2parser_core.metadata_cache import MetadataCache


def test_default_cache_is_next_to_the_package(monkeypatch, tmp_path):
    created = []
    monkeypatch.setattr(MetadataCache, "_init_db", lambda self: created.append(self.cache_path))
    monkeypatch.setattr(MetadataCache, "_check_parser_version", lambda self: None)
    monkeypatch.chdir(tmp_path)
    MetadataCache()
    assert created == [Path(fb2parser_core.__file__).parent / "metadata_cache.db"]
    assert created[0] == metadata_cache.DEFAULT_CACHE_PATH
    assert not (tmp_path / "metadata_cache.db").exists()


def test_explicit_path_is_kept(monkeypatch, tmp_path):
    created = []
    monkeypatch.setattr(MetadataCache, "_init_db", lambda self: created.append(self.cache_path))
    monkeypatch.setattr(MetadataCache, "_check_parser_version", lambda self: None)
    MetadataCache(tmp_path / "x.db")
    assert created == [tmp_path / "x.db"]
