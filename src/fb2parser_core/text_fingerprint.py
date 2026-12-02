"""Отпечаток текста книги — для поиска одной и той же книги под разными
названиями, авторами, в разных папках и изданиях, внутри сборника
(docs/text-duplicates-design.md).

Отпечаток — абзацы текста (длиннее MIN_LEN букв, без регистра и знаков), из
которых берётся примерно каждый SAMPLE-й — одинаково для всех файлов (по
значению хэша абзаца), так что выборки разных файлов сравнимы. Доля выборки
одной книги, которая есть в другой, и решает:

  тот же текст — каждая почти целиком (от SAME) в другой: другое оформление,
                 обложка, издание, другое имя;
  входит в     — меньшая почти целиком (от INSIDE) в большей: том внутри
                 сборника, неполное издание внутри полного;
  пересекаются — от OVERLAP: часть общего текста, только для просмотра.

Только стандартная библиотека: модуль использует и scripts/find_library_duplicates.py.
"""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass
from typing import FrozenSet, Optional, Tuple

# Номер способа подсчёта: при изменении констант или разбора ниже — увеличить,
# индекс библиотеки (library_memory) тогда пересчитает отпечатки всех книг.
VERSION = 1

SAMPLE = 32            # берём абзац, если хэш делится на SAMPLE
MIN_LEN = 30           # короче — не абзац текста (заголовки, «* * *», реплики)
MIN_SAMPLED = 8        # меньше абзацев в выборке — по тексту не сравниваем
MIN_SHARED = 3         # общих абзацев выборки меньше — не кандидат
MAX_SHARED = 25        # абзац в стольких книгах и больше — шаблонный, не учитываем
SAME, INSIDE, OVERLAP = 0.9, 0.9, 0.5

KIND_SAME = "same"
KIND_INSIDE = "inside"
KIND_OVERLAP = "overlap"

_P_RE = re.compile(r'<p(?:\s[^>]*?)?(?<!/)>(.*?)</p>', re.S)
_TAG_RE = re.compile(r'<[^>]+>')
_NONWORD_RE = re.compile(r'\W+')
_BIN_RE = re.compile(r'<binary\b.*?</binary>', re.S)
_DECL_RE = re.compile(rb'<\?xml[^>]*encoding=["\']([\w-]+)')
_TITLE_RE = re.compile(r'<book-title>(.*?)</book-title>', re.S)


@dataclass(frozen=True)
class TextPrint:
    paras: int                   # абзацев текста
    sample: FrozenSet[int]       # выборка хэшей абзацев (знаковые 64-битные — для SQLite)
    title: str = ""

    @property
    def comparable(self) -> bool:
        return len(self.sample) >= MIN_SAMPLED


def decode(raw: bytes) -> str:
    m = _DECL_RE.search(raw[:300])
    try:
        return raw.decode(m.group(1).decode() if m else 'utf-8', 'replace')
    except LookupError:
        return raw.decode('utf-8', 'replace')


def paragraph_hash(norm: str) -> int:
    return int.from_bytes(hashlib.blake2b(norm.encode('utf-8'), digest_size=8).digest(), 'big', signed=True)


def text_print(raw: bytes) -> TextPrint:
    """Отпечаток содержимого FB2 (XML, уже распакованного)."""
    text = _BIN_RE.sub('', decode(raw))
    t = _TITLE_RE.search(text[:20000])
    title = ' '.join(html.unescape(_TAG_RE.sub(' ', t.group(1))).split())[:120] if t else ''
    sample, paras = set(), 0
    for p in _P_RE.findall(text):
        norm = _NONWORD_RE.sub('', html.unescape(_TAG_RE.sub(' ', p)).lower())
        if len(norm) < MIN_LEN:
            continue
        paras += 1
        h = paragraph_hash(norm)
        if h % SAMPLE == 0:
            sample.add(h)
    return TextPrint(paras, frozenset(sample), title)


def classify(shared: int, a_sampled: int, b_sampled: int) -> Optional[Tuple[str, float, float]]:
    """Вид связи двух книг по числу общих абзацев выборки и размерам выборок:
    (вид, доля a в b, доля b в a) или None — не связаны."""
    if shared < MIN_SHARED or not a_sampled or not b_sampled:
        return None
    a_in_b, b_in_a = shared / a_sampled, shared / b_sampled
    if min(a_in_b, b_in_a) >= SAME:
        return KIND_SAME, a_in_b, b_in_a
    if max(a_in_b, b_in_a) >= INSIDE:
        return KIND_INSIDE, a_in_b, b_in_a
    if max(a_in_b, b_in_a) >= OVERLAP:
        return KIND_OVERLAP, a_in_b, b_in_a
    return None
