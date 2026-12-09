
"""Compare burned-in text transitions with the saved edges of visible signs."""

from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from fractions import Fraction
import json
from pathlib import Path
import random
import re
from statistics import median
from subprocess import CalledProcessError, TimeoutExpired
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from subkit.core.changeset import member_time_sources
from subkit.core.hardsub import (
    DEFAULT_BAND, GroupTiming, analysis_windows, ffmpeg_path, pair_edges, scan_windows, visible_sign,
)
from subkit.core.readonly import ReadOnlyEpisode, ReadOnlyProject
from subkit.core.workspace import FORMAT_PROJECT, PROJECT_FILE, episode_key, select_episode_entries
from subkit.model.serialize import read_json
from subkit.proc import KillableRun

DEFAULT_EPISODES = ("S01E01", "S01E02", "S01E03", "S01E04")
EVENT_KINDS = ("appear", "disappear", "change")


def _scan_episode(episode, season, runner):
    doc = episode.document
    if doc is None:
        raise ValueError(f"{episode.id} 没有字幕文档")
    groups = {}
    manual_edges = 0
    for row, group in enumerate(doc.groups, 1):
        if not visible_sign(doc, group):
            continue
        start, end = doc.group_time(group)
        groups[row] = GroupTiming(group.id, start, end)
        sources = [member_time_sources(member) for member in doc.members_of(group)]
        manual_edges += sum(any(source[edge] == "manual" for source in sources) for edge in ("start", "end"))
    windows = analysis_windows(groups.values())
    stats = {"region": DEFAULT_BAND, "windows": len(windows), "manual_edges": manual_edges,
             "events": dict.fromkeys(EVENT_KINDS, 0)}
    if not windows:
        return [], [], stats
    if episode.video is None or not episode.video.is_file():
        raise ValueError(f"{episode.id} 的视频不存在：{episode.video}")
    evidence, coverage, _spans, region = scan_windows(
        episode.video, list(groups.values()), ffmpeg=ffmpeg_path(episode.project.root, season),
        runner=runner, crop_confidences=("high", "medium", "low"),
    )
    events = [proof.event for proof in evidence.values()]
    matches = pair_edges(groups.values(), events, coverage=coverage)
    records, candidates = [], []
    for row, group in groups.items():
        for edge, current in (("start", group.start_ms), ("end", group.end_ms)):
            match = matches[group.group, edge]
            record = {
                "episode": episode.id, "row": row, "group": group.group, "edge": edge,
                "current_ms": current, "detected_ms": None, "delta_ms": None, "delta_frames": None,
                "kind": None, "confidence": None, "scene_cut": None, "reason": match.reason,
            }
            if event := match.event:
                proof = evidence[event.pts]
                current_pts = Fraction(current, 1000)
                # The saved ASS edge likewise affects the first frame at or after it.
                # An edge outside decoded evidence has no reliable frame error.
                delta_frames = None
                if proof.pts[0] <= current_pts <= proof.pts[-1]:
                    delta_frames = event.frame - bisect_left(proof.pts, current_pts)
                record.update(detected_ms=round(float(event.pts * 1000), 6),
                              delta_ms=round(float(event.pts * 1000 - current), 6),
                              delta_frames=delta_frames, kind=event.kind, scene_cut=event.scene_cut,
                              confidence=event.confidence, reason="，".join(event.reasons))
                candidates.append((record, proof))
            records.append(record)
    counts = Counter(event.kind for event in events)
    stats.update(region=region, events={kind: counts[kind] for kind in EVENT_KINDS})
    return records, candidates, stats


def _summary(records, episodes):
    errors = defaultdict(list)
    found = 0
    for record in records:
        if record["kind"] is not None:
            found += 1
        if record["delta_frames"] is not None:
            errors[record["kind"], record["confidence"]].append(record["delta_frames"])
    distribution = [
        {"kind": kind, "confidence": confidence, "count": len(values),
         "histogram": dict(sorted(Counter(values).items())), "median": median(values),
         "within_1": sum(abs(v) <= 1 for v in values) / len(values),
         "within_3": sum(abs(v) <= 3 for v in values) / len(values)}
        for (kind, confidence), values in sorted(errors.items())
    ]
    return {"episodes": episodes, "edges": len(records), "found": found,
            "not_found": sum(row["reason"] == "没找到" for row in records),
            "inside_hardsub": sum(row["reason"] == "同一硬字幕内的切分点" for row in records),
            "unmeasured_frames": found - sum(len(values) for values in errors.values()),
            "distribution": distribution}


def _samples(strata, size, seed):
    rng = random.Random(seed)
    active = [list(items) for items in strata if items]
    for items in active:
        rng.shuffle(items)
    rng.shuffle(active)
    while active and size:
        for items in active:
            yield items.pop()
            size -= 1
            if not size:
                return
        active = [items for items in active if items]


def _output_path(out, name):
    path = out / name
    if path.resolve().parent != out or path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
        raise ValueError(f"输出文件不能链接到其他位置：{name}")
    return path


def _save_sample(out, record, proof):
    from PySide6.QtGui import QImage

    for offset, pixels in enumerate(proof.frames):
        frame = proof.event.frame - 1 + offset
        phase = ("before", "after")[offset]
        episode = re.sub(r"[^\w.-]", "_", record["episode"])
        name = f"{episode}-row{record['row']}-{record['edge']}-frame{frame:04}-{phase}.png"
        height, width = pixels.shape
        image = QImage(pixels.data, width, height, pixels.strides[0], QImage.Format.Format_Grayscale8)
        if not image.scaled(width * 2, height * 2).save(str(_output_path(out, name)), "PNG"):
            raise OSError(f"无法写入图片：{name}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="DuoSub 工程目录")
    parser.add_argument("--episode", action="append", help="集号，可重复；默认 S01E01–S01E04")
    parser.add_argument("--out", required=True, type=Path, help="工程外的输出目录")
    parser.add_argument("--sample-size", type=int, default=20, help="按集分层的抽样条数")
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    if args.sample_size < 0:
        parser.error("抽样条数不能为负数")
    root, out = args.project.resolve(), args.out.resolve()
    if out.is_relative_to(root):
        parser.error("输出目录须在工程外")
    runner = KillableRun()
    try:
        # Load only the metadata needed for detection. Project.open also
        # initializes a character book, which may need a temporary migration.
        data = read_json(root / PROJECT_FILE)
        if data.get("format") != FORMAT_PROJECT or int(data.get("format_version", 0)) > 1:
            raise ValueError("不是受支持的 DuoSub 工程")
        project = ReadOnlyProject(root, data)
        entries = {entry["id"]: entry for selector in (args.episode or DEFAULT_EPISODES)
                   for entry in select_episode_entries(project, selector)}
        records, strata, stats = [], [], {}
        for episode_id, entry in entries.items():
            episode = ReadOnlyEpisode.open(project, root / entry["path"])
            rows, pool, episode_stats = _scan_episode(episode, episode_key(entry)[0], runner)
            records.extend(rows)
            strata.append(pool)
            stats[episode_id] = episode_stats
        summary = _summary(records, stats)
        out.mkdir(parents=True, exist_ok=True)
        samples = list(_samples(strata, args.sample_size, args.seed))
        for record, proof in samples:
            _save_sample(out, record, proof)
        summary.update(sample_count=len(samples), seed=args.seed,
                       reference="工程现存画面字边；抽样图供人工核对检测")
        with _output_path(out, "edges.jsonl").open("w", encoding="utf-8", newline="\n") as handle:
            for record in records:
                line = json.dumps(record, ensure_ascii=False)
                handle.write(line + "\n")
                print(line)
        _output_path(out, "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                          encoding="utf-8", newline="\n")
        print("# " + json.dumps(summary, ensure_ascii=False))
        return 0
    except CalledProcessError as error:
        print(error.stderr.decode("utf-8", errors="replace").strip(), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        runner.cancel()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
