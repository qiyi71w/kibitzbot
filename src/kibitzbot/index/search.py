"""Text matching for the issue index: BM25 over the items as they stood at the cutoff.

Scoring runs on reconstructed items only, so text added or changed after the cutoff can
neither match nor shape a score. Latin words and digits are tokens; CJK text is split
into overlapping character pairs, since it has no spaces between words.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from kibitzbot.index.records import ItemView

_WORD = re.compile(r"[0-9a-z_]+|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_TITLE_WEIGHT = 3
_K1 = 1.2
_B = 0.75


def tokens(text: str) -> list[str]:
    result: list[str] = []
    for run in _WORD.findall(text.casefold()):
        if not _CJK.match(run):
            if len(run) > 1:
                result.append(run)
        elif len(run) == 1:
            result.append(run)
        else:
            result.extend(run[i : i + 2] for i in range(len(run) - 1))
    return result


def document(view: ItemView) -> list[str]:
    parts = [view.body or "", *(c.body or "" for c in view.comments)]
    return tokens(view.title) * _TITLE_WEIGHT + tokens("\n".join(parts))


@dataclass(frozen=True, slots=True)
class Hit:
    view: ItemView
    score: float


def rank(query: str, views: Sequence[ItemView], limit: int) -> list[Hit]:
    """The ``limit`` best matches of ``query`` among ``views``, best first."""
    terms = set(tokens(query))
    if not terms or not views:
        return []
    docs = [Counter(document(v)) for v in views]
    lengths = [sum(d.values()) for d in docs]
    average = sum(lengths) / len(docs) or 1.0
    frequency = Counter(t for d in docs for t in terms if t in d)
    hits = []
    for view, doc, length in zip(views, docs, lengths, strict=True):
        score = 0.0
        for term in terms:
            count = doc.get(term, 0)
            if not count:
                continue
            idf = math.log(1 + (len(docs) - frequency[term] + 0.5) / (frequency[term] + 0.5))
            score += idf * count * (_K1 + 1) / (count + _K1 * (1 - _B + _B * length / average))
        if score > 0:
            hits.append(Hit(view, score))
    hits.sort(key=lambda h: (-h.score, -h.view.number))
    return hits[:limit]
