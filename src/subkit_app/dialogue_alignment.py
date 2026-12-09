"""Dialogue cache projection and re-alignment from cached emissions."""
from __future__ import annotations

import json
from math import isfinite
from pathlib import Path
from zipfile import BadZipFile

import numpy as np

from subkit.audio import ffmpeg_audio_index
from subkit.core.readings import visible_map
from subkit.kalign import cache, dialogue, tokens

# Particle offsets per visible text. Validating a line's signature needs them, and computing them one line
# at a time creates a Sudachi dictionary each time (~70 ms); prefetch() fills this in one batch.
_PARTICLES: dict[str, frozenset] = {}


def _prefetch_particles(members):
    texts = (visible_map(member)[0].text for member in members)
    missing = list(dict.fromkeys(text for text in texts if text not in _PARTICLES))
    if missing:
        for text, found in zip(missing, tokens.particle_positions_many(missing)):
            _PARTICLES[text] = frozenset(found)


def prefetch(doc, records) -> None:
    """Compute particle offsets for every aligned original line in one dictionary load."""
    _prefetch_particles(m for m in doc.members.values() if m.id in records and m.lane == "original")


def kana_and_signature(doc, member) -> tuple[str, str]:
    text = visible_map(member)[0].text
    if text not in _PARTICLES:
        _PARTICLES[text] = frozenset(tokens.particle_positions_many([text])[0])
    return dialogue.spoken_kana(doc, member, particles=_PARTICLES[text])


def signature(doc, member) -> str:
    return kana_and_signature(doc, member)[1]


def eligible(member) -> bool:
    return (member.lane == "original" and member.lang == "ja" and member.role != "comment"
            and member.source_kind != "Comment" and bool(visible_map(member)[0].text.strip()))


def _cache_directory(video, audio_track, cache_dir):
    return cache.cache_directory(Path(cache_dir) / "kalign", video, ffmpeg_audio_index(audio_track), None)


def load_records(video, audio_track, cache_dir):
    if not video:
        return {}
    try:
        path = _cache_directory(video, audio_track, cache_dir) / "dialogue.json"
        return records_from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def _load_array(path):
    array = np.load(path, allow_pickle=False)
    if isinstance(array, np.lib.npyio.NpzFile):
        array.close()
        raise ValueError("expected a single NPY array")
    return array


def load_aligner(video, audio_track, cache_dir) -> dialogue.DialogueAligner | None:
    try:
        if not video or not Path(video).is_file():
            return None
        directory = _cache_directory(video, audio_track, cache_dir)
        emissions = []
        for name in ("mms", "kana"):
            emission = cache.load_emission(directory, name)
            if emission is None:
                return None
            if isinstance(emission.log_probs, np.lib.npyio.NpzFile):
                emission.log_probs.close()
                return None
            emissions.append(emission)
        rms = _load_array(directory / "rms.npy")
        path = directory / "activity.npy"
        activity = _load_array(path) if path.exists() else None
        return dialogue.DialogueAligner(emissions, rms, activity)
    except (OSError, ValueError, TypeError, KeyError, EOFError, BadZipFile):
        return None


def cache_complete(video, audio_track, cache_dir) -> bool:
    if not video:
        return False
    try:
        return cache.dialogue_cache_complete(_cache_directory(video, audio_track, cache_dir))
    except (OSError, ValueError, TypeError):
        return False


def save_records(video, audio_track, cache_dir, records) -> None:
    if not video:
        return
    directory = _cache_directory(video, audio_track, cache_dir)
    if directory.is_dir():
        fields = ("mid", "speech_start", "speech_end", "conf", "flags", "signature", "rule", "at", "near")
        cache.write_json(directory / "dialogue.json",
                         [{key: row.get(key) for key in fields} for row in records.values()])


def _realign_mode(doc, group, records, rows, cur, *, follow_user, force_near):
    """Return whether to refind the whole group and which sides to search nearby."""
    if force_near:
        return True, (True, True)

    sources = tuple("other" if source == "tool" else source for source in edge_sources(doc, group))
    near_times = [[row.get("at") for row in rows
                   if row is not None and (row.get("near") or (False, False))[side]]
                  for side in (0, 1)]
    near_old = tuple(bool(times) for times in near_times)
    at_differs = [any(at is None or at[side] != cur[side] for at in times)
                  for side, times in enumerate(near_times)]

    follow_near = tuple(source == "manual" or (was_near and source == "adopted")
                        for source, was_near in zip(sources, near_old))
    moved_manual = [side for side in (0, 1) if sources[side] == "manual"
                    and (len(near_times[side]) != len(rows) or at_differs[side])]
    if follow_user and moved_manual:
        if any(near_old[side] for side in moved_manual):
            follow = True
        else:
            edge = group_edge(doc, group, records)
            follow = edge is None or _mostly_outside(edge, cur)
        if follow:
            return True, follow_near

    if any(differs and source == "other" for differs, source in zip(at_differs, sources)):
        return True, tuple(was_near and source != "other"
                           for source, was_near in zip(sources, near_old))

    # Undo can restore an adopted time while the record still holds an edge found at a later position.
    # Right after C the adopted time contains the edge it came from, so only an edge mostly outside it is stale.
    if not moved_manual and any(differs and source == "adopted" for differs, source in zip(at_differs, sources)):
        edge = group_edge(doc, group, records)
        if edge is not None and _mostly_outside(edge, cur):
            return True, follow_near
    return False, near_old


def _mostly_outside(edge, cur) -> bool:
    """Less than half of the aligned speech lies inside the group's current time."""
    a, b = edge.speech_start, edge.speech_end
    overlap = max(0, min(b, cur[1]) - max(a, cur[0]))
    return overlap * 2 < max(1, b - a)


def realign_group(doc, group, records, aligner, *, follow_user=True, force_near=False) -> int:
    if aligner is None or group.kind != "dialogue" or "hidden" in group.flags:
        return 0
    members = [member for member in doc.members_of(group) if eligible(member)]
    if not members:
        return 0
    _prefetch_particles(members)
    cur = doc.group_time(group)
    rows = [records.get(member.id) for member in members]
    refind, near = _realign_mode(doc, group, records, rows, cur,
                                 follow_user=follow_user, force_near=force_near)
    written = 0
    for member, old in zip(members, rows):
        kana, current_signature = kana_and_signature(doc, member)
        mid = member.id
        signature_changed = old is not None and old["signature"] != current_signature
        rule = old.get("rule") if old is not None else None
        if not refind and not signature_changed and type(rule) is int and rule == dialogue.FUSION_RULE:
            continue
        edge = None
        if kana:
            line = dialogue.DialogueLine(group.id, mid, *cur, kana, current_signature)
            edge, = aligner.align([line], near=near) if any(near) else aligner.align([line])
        row = dict(mid=mid, signature=current_signature, speech_start=None, speech_end=None,
                   conf=0.0, flags=[] if kana else ["no_text"], rule=dialogue.FUSION_RULE,
                   at=list(cur), near=list(near))
        if edge is not None:
            row.update(speech_start=edge.speech_start, speech_end=edge.speech_end,
                       conf=float(edge.conf), flags=list(edge.flags))
        # No row: the line was added, split off or unhidden after the analysis, so its text is new too.
        if old is None or signature_changed or "realigned" in old.get("flags", ()):
            row["flags"].append("realigned")
        records[mid] = row
        written += 1
    return written


def prefetch_groups(doc, groups) -> None:
    """Resolve missing particle offsets in one dictionary load across the groups."""
    _prefetch_particles(m for g in groups if g.kind == "dialogue" and "hidden" not in g.flags
                        for m in doc.members_of(g) if eligible(m))


def realign_all(doc, records, aligner, *, follow_user=True) -> int:
    prefetch_groups(doc, doc.groups)
    return sum(realign_group(doc, group, records, aligner, follow_user=follow_user) for group in doc.groups)


def records_from_json(rows):
    """Treat malformed cache entries as absent, never as usable boundaries."""
    if not isinstance(rows, list):
        raise ValueError("invalid dialogue results")
    records = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("mid"), str) or not isinstance(row.get("signature"), str):
            continue
        a, b = row.get("speech_start"), row.get("speech_end")
        if a is not None or b is not None:
            if type(a) is not int or type(b) is not int or b < a:
                continue
        flags = row.get("flags", [])
        if not isinstance(flags, list) or any(not isinstance(f, str) for f in flags):
            continue
        try:
            conf = float(row.get("conf", 0))
        except (ValueError, TypeError, OverflowError):
            continue
        if not isfinite(conf):
            continue
        record = dict(row, conf=conf, flags=flags)
        if type(record.get("rule")) is not int:
            record.pop("rule", None)
        at = record.get("at")
        if not (isinstance(at, list) and len(at) == 2 and all(type(t) is int for t in at) and at[0] <= at[1]):
            record.pop("at", None)
        near = record.get("near")
        if not (isinstance(near, list) and len(near) == 2 and all(type(side) is bool for side in near)):
            record.pop("near", None)
        records[record["mid"]] = record
    return records


def valid_edges(doc, group, records):
    edges, stale = [], False
    if group.kind != "dialogue" or "hidden" in group.flags:
        return edges, stale
    for member in doc.members_of(group):
        row = records.get(member.id)
        if row is None or not eligible(member):
            continue
        if signature(doc, member) != row["signature"]:
            stale = True
            continue
        if row.get("speech_start") is not None:
            edges.append(dialogue.DialogueEdge(member.id, row["speech_start"], row["speech_end"], row["conf"], row["flags"]))
    return edges, stale


def group_edge(doc, group, records):
    edges, _ = valid_edges(doc, group, records)
    if not edges:
        return None
    return dialogue.DialogueEdge(edges[0].mid, min(e.speech_start for e in edges),
                                max(e.speech_end for e in edges), max(e.conf for e in edges),
                                list(dict.fromkeys(f for e in edges for f in e.flags)))


def edge_sources(doc, group) -> tuple[str, str]:
    """Classify the group extremes with tie priority manual, adopted, tool, then other."""
    members = doc.members_of(group)
    sources = []
    for name, time in zip(("start", "end"), doc.group_time(group)):
        source = "other"
        for member in members:
            if getattr(member, name) != time:
                continue
            time_src = member.extra.get("time_src", {})
            provenance = time_src.get(name)
            legacy_manual = name not in time_src and (
                group.state == "confirmed" or "time_src" not in member.extra and member.extra.get("time_manual"))
            if provenance == "manual" or legacy_manual:
                source = "manual"
                break
            if provenance == "adopted":
                source = "adopted"
            elif provenance == "tool" and source == "other":
                source = "tool"
        sources.append(source)
    start, end = sources
    return start, end


def manual_edges(doc, group):
    """Manual group-extreme edges used in hint learning."""
    return {name: source if source == "manual" else "other"
            for name, source in zip(("start", "end"), edge_sources(doc, group))}


def habit_samples(doc, records):
    """Group-extreme manual edges, including legacy provenance, as energy calibration.

    Keep all neighbours and explicit next_start so pooling episodes cannot join ends.
    A multi-member group contributes one start/end sample, rather than overweighting it.
    """
    groups = sorted((g for g in doc.groups if g.kind == "dialogue" and g.members), key=doc.group_time)
    prefetch(doc, records)
    edges, rows = [], []
    for i, group in enumerate(groups):
        start, end = doc.group_time(group)
        edge = group_edge(doc, group, records)
        mid = f"{doc.episode}:{group.id}"
        manual = manual_edges(doc, group)
        if edge:
            edges.append(dialogue.DialogueEdge(mid, edge.speech_start, edge.speech_end, edge.conf, edge.flags))
        rows.append(dict(mid=mid, start=start, end=end, time_src=manual,
                         next_start=doc.group_time(groups[i + 1])[0] if i + 1 < len(groups) else None))
    return edges, rows
