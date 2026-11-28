"""Reading popup candidates shared by desktop and tablet, without Qt."""
from __future__ import annotations

from .readings import visible_map
from ..reading.dictionary import ReadingDict
from ..textutil import kata_to_hira


def reading_candidates(member, rng, candidates, dictionary_path, engine_factory):
    if rng is None or member.lang.lower().split("-")[0] != "ja":
        return candidates
    text = visible_map(member)[0].text
    a, b = rng
    history = ReadingDict.load(dictionary_path).typed_readings(text[a:b])
    return list(dict.fromkeys(candidates + history + engine_factory().dictionary_readings(text, a, b)))


def merged_reading_candidates(member, text, a, b, dictionary_path, engine_factory):
    lexicon = [kata_to_hira(r) for r in engine_factory().analyzer.lookup_readings(text[a:b])]
    return reading_candidates(member, (a, b), lexicon, dictionary_path, engine_factory)
