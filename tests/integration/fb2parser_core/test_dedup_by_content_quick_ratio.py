"""_dedup_by_content: точное сравнение начал (SequenceMatcher.ratio) — только
если верхние оценки (real_quick_ratio, quick_ratio) не ниже порога (2026-12-04).

На авторе с 278 файлами ratio() — основное время поиска групп компилятора
(автокомпиляция после каждой синхронизации, пробный прогон чистки): 1 313
сравнений, ни одной пары выше порога, половину отсекает quick_ratio. Оценки —
верхние, решения те же (группы по всей локальной библиотеке совпали).
"""
import difflib

from fb2parser_core.fb2_compiler import FB2CompilerService
from tests.integration.fb2parser_core.test_dedup_by_content_counts_characters import (
    _NOVEL,
    _OPENING,
    _book,
    _write,
)

_DIGITS = "0123456789 " * 400          # другое начало: общих символов с русским текстом нет


def test_different_openings_skip_exact_ratio(tmp_path, monkeypatch):
    a = _write(tmp_path / "01. Первая.fb2", "utf-8", "Первая", _OPENING + _NOVEL)
    b = _write(tmp_path / "02. Цифры.fb2", "utf-8", "Цифры", _DIGITS * 3)
    calls = []
    real = difflib.SequenceMatcher.ratio
    monkeypatch.setattr(difflib.SequenceMatcher, "ratio", lambda self: calls.append(1) or real(self))
    duplicate_paths: list = []
    kept = FB2CompilerService()._dedup_by_content([_book(a, (0, 1, 0, 0)), _book(b, (0, 1, 0, 0))], duplicate_paths)
    assert calls == [] and duplicate_paths == [] and len(kept) == 2


def test_same_opening_still_compared_exactly(tmp_path, monkeypatch):
    a = _write(tmp_path / "01. Закон меча.fb2", "utf-8", "Закон меча", _OPENING + _NOVEL)
    b = _write(tmp_path / "01. Меч.fb2", "utf-8", "Меч", "Пролог. " + _OPENING + _NOVEL)   # то же начало, хэш другой
    calls = []
    real = difflib.SequenceMatcher.ratio
    monkeypatch.setattr(difflib.SequenceMatcher, "ratio", lambda self: calls.append(1) or real(self))
    duplicate_paths: list = []
    kept = FB2CompilerService()._dedup_by_content([_book(a, (0, 1, 0, 0)), _book(b, (0, 1, 0, 0))], duplicate_paths)
    assert calls == [1] and len(kept) == 1 and len(duplicate_paths) == 1
