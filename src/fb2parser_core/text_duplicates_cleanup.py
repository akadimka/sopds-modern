"""Чистка уже лежащих в библиотеке дублей по тексту
(docs/text-duplicates-design.md, «Чистка»; решения пользователя 2026-12-02).

  входит в     — книга почти целиком (от 90 %) внутри другой книги
                 библиотеки: удаляется, остаётся бо́льшая (компиляция серии,
                 собрание сочинений, полное издание);
  тот же текст — из нескольких копий остаётся одна, по правилам по порядку:
                 1) где текста больше (абзацев больше чем на 1 %);
                 2) в папке автора, где больше книг (основное написание
                    имени: «Ремарк Эрих Мария», а не «Мария Ремарк»);
                 3) в папке серии, а не в корне автора;
                 4) без пометки магазина ([litres], [Литрес]).
                 Ничья по всем правилам — группа спорная: не трогается, пока
                 пользователь не назовёт, какую копию оставить (файл --keep).

Работает по индексу library_memory (обновить перед вызовом). Владельцы и
отзывы удалённой книги переходят к оставленной (ownership_hooks.merge).
"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import ownership_hooks, text_fingerprint
from .library_memory import LibraryMemory, parse_library_path

_STORE_MARK_RE = re.compile(r"\[\s*(litres|литрес)\s*\]", re.I)


@dataclass
class Removal:
    path: str             # удаляемая (относительно библиотеки, через «/»)
    keep: str             # где этот текст остаётся
    kind: str             # text_fingerprint.KIND_SAME / KIND_INSIDE
    share: float          # доля текста удаляемой в оставляемой


@dataclass
class Plan:
    removals: List[Removal]
    disputed: List[List[str]]          # группы «тот же текст» без явной копии для сохранения


@dataclass
class _Book:
    path: str
    paras: int


def read_keep_list(path: Path) -> Set[str]:
    """Файл решений по спорным группам: путь оставляемой копии на строку."""
    return {line.strip().replace("\\", "/") for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")}


def _pick_keeper(members: List[_Book], author_counts) -> Optional[_Book]:
    best = max(m.paras for m in members)
    contenders = [m for m in members if m.paras * 1.01 >= best]
    for score in (
        lambda m: author_counts.get(parse_library_path(m.path)[1], 0),
        lambda m: 1 if parse_library_path(m.path)[2] else 0,
        lambda m: 0 if _STORE_MARK_RE.search(Path(m.path).name) else 1,
    ):
        if len(contenders) == 1:
            break
        top = max(score(m) for m in contenders)
        contenders = [m for m in contenders if score(m) == top]
    return contenders[0] if len(contenders) == 1 else None


def plan_cleanup(memory: LibraryMemory, keep: Iterable[str] = ()) -> Plan:
    """Что удалить (по индексу memory). keep — пути, которые оставить в
    спорных группах (одна на группу)."""
    keep = set(keep)
    books: Dict[str, _Book] = {}
    same_edges: List[Tuple[str, str, float, float]] = []
    inside: Dict[str, List[Tuple[str, float]]] = defaultdict(list)   # книга -> [(бо́льшая, доля книги в ней)]
    for a, b, shared, sa, sb, pa, pb in memory.text_pairs():
        found = text_fingerprint.classify(shared, sa, sb)
        if not found or found[0] == text_fingerprint.KIND_OVERLAP:
            continue
        kind, a_in_b, b_in_a = found
        books.setdefault(a, _Book(a, pa))
        books.setdefault(b, _Book(b, pb))
        if kind == text_fingerprint.KIND_SAME:
            same_edges.append((a, b, a_in_b, b_in_a))
        elif a_in_b >= text_fingerprint.INSIDE:
            inside[a].append((b, a_in_b))
        else:
            inside[b].append((a, b_in_a))

    parent: Dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, _, _ in same_edges:
        parent[find(a)] = find(b)
    groups: Dict[str, List[_Book]] = defaultdict(list)
    for p in list(parent):
        groups[find(p)].append(books[p])
    share_same = {}
    for a, b, a_in_b, b_in_a in same_edges:
        share_same[(a, b)], share_same[(b, a)] = a_in_b, b_in_a

    author_counts = memory.author_book_counts()
    removed: Dict[str, Removal] = {}
    disputed: List[List[str]] = []
    group_of: Dict[str, str] = {}
    for root, members in groups.items():
        for m in members:
            group_of[m.path] = root
        chosen = [m for m in members if m.path in keep]
        keeper = chosen[0] if len(chosen) == 1 else _pick_keeper(members, author_counts)
        if keeper is None:
            disputed.append(sorted(m.path for m in members))
            continue
        for m in members:
            if m is not keeper:
                removed[m.path] = Removal(m.path, keeper.path, text_fingerprint.KIND_SAME,
                                          share_same.get((m.path, keeper.path), 1.0))

    # «Входит в»: от большей книги к меньшей — книга удаляется, если её текст
    # внутри уже оставленной.
    kept: Set[str] = set()
    for book in sorted(books.values(), key=lambda b: (-b.paras, b.path)):
        if book.path in removed:
            continue
        hosts = [(h, s) for h, s in inside.get(book.path, ())
                 if h in kept and group_of.get(h) != group_of.get(book.path, book.path)]
        if hosts:
            host, share = max(hosts, key=lambda hs: hs[1])
            removed[book.path] = Removal(book.path, host, text_fingerprint.KIND_INSIDE, share)
        else:
            kept.add(book.path)

    # Копия, оставленная в группе «тот же текст», сама могла уйти в сборник —
    # тогда текст остаётся в сборнике.
    for r in removed.values():
        seen = {r.path}
        while r.keep in removed and r.keep not in seen:
            seen.add(r.keep)
            r.keep = removed[r.keep].keep
    # Спорная группа целиком внутри сборника — уже не спорная.
    disputed = [g for g in disputed if sum(p not in removed for p in g) >= 2]
    return Plan(sorted(removed.values(), key=lambda r: r.path), sorted(disputed))


def apply_plan(library: Path, plan: Plan, db_delete: Optional[Callable[[Path], None]] = None,
               log: Callable[[str], None] = print) -> Dict[str, int]:
    """Удалить файлы плана. Владельцы и отзывы — к оставленной книге; пустые
    папки серии и автора убираются. Нет прав на запись хотя бы у одной папки —
    ничего не удаляется (stats['no_access'])."""
    stats = {"removed": 0, "bytes": 0, "errors": 0, "missing": 0, "no_access": 0}
    denied = [r for r in plan.removals if not os.access((library / r.path).parent, os.W_OK)]
    if denied:
        stats["no_access"] = len(denied)
        for r in denied[:20]:
            log(f"✗ нет прав на запись: {r.path}")
        return stats
    for r in plan.removals:
        path, target = library / r.path, library / r.keep
        if not path.exists() or not target.exists():
            stats["missing"] += 1
            log(f"✗ нет файла: {r.path if not path.exists() else r.keep}")
            continue
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError as exc:
            stats["errors"] += 1
            log(f"✗ {r.path}: {exc}")
            continue
        ownership_hooks.merge([path], target)
        if db_delete is not None:
            db_delete(path)
        stats["removed"] += 1
        stats["bytes"] += size
        folder = path.parent
        while folder != library and folder.parent != library:      # до папки жанра, не выше
            try:
                folder.rmdir()
            except OSError:
                break
            folder = folder.parent
    return stats
