"""Project terminology table and read-only checks of paired subtitle groups."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
import json
from pathlib import Path

from ..ass.text import VisibleText
from ..ass.timefmt import cs_to_ass
from ..model.document import Document
from ..model.serialize import write_json_atomic
from .display import DisplayRules


TERMS_PATH = Path("dict/terms.json")
FORMAT = "duosub-terms"
FORMAT_VERSION = 1


@dataclass(frozen=True)
class Term:
    ja: tuple[str, ...]
    zh: tuple[str, ...]
    note: str = ""


def _without_spaces(text: str) -> str:
    return "".join(text.split())


def _fields(value, allowed, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label}应为 JSON 对象")
    for field in value:
        if field not in allowed:
            raise ValueError(f"{label}有未知字段：{field!r}")


def _check_utf8(value: str, label: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} 含无法用 UTF-8 表示的字符") from exc


def _spellings(value, label):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label}应为非空字符串或非空字符串列表")
    if any(not isinstance(item, str) or not _without_spaces(item) for item in value):
        raise ValueError(f"{label}的每个写法都必须是非空字符串")
    for spelling in value:
        _check_utf8(spelling, label)
    return tuple(value)


def validate_terms(data: object) -> tuple[Term, ...]:
    """Validate a v1 JSON object, preserving the order and spelling of the entries."""
    _fields(data, {"format", "format_version", "terms"}, "术语表")
    if data.get("format") != FORMAT:
        raise ValueError(f"术语表 format 必须为 {FORMAT}")
    version = data.get("format_version")
    if type(version) is not int or version != FORMAT_VERSION:
        raise ValueError(f"术语表 format_version 必须为整数 {FORMAT_VERSION}")
    entries = data.get("terms")
    if not isinstance(entries, list):
        raise ValueError("术语表 terms 应为列表")
    terms = []
    seen = {}
    for index, entry in enumerate(entries, 1):
        label = f"术语表第 {index} 条"
        _fields(entry, {"ja", "zh", "note"}, label)
        ja = _spellings(entry.get("ja"), f"{label}的 ja")
        zh = _spellings(entry.get("zh"), f"{label}的 zh")
        note = entry.get("note", "")
        if not isinstance(note, str):
            raise ValueError(f"{label}的 note 应为字符串")
        _check_utf8(note, f"{label}的 note")
        for spelling in ja:
            key = _without_spaces(spelling)
            previous = seen.setdefault(key, index)
            if previous != index:
                raise ValueError(f"{label}的 ja 写法「{spelling}」与第 {previous} 条重复")
        terms.append(Term(ja, zh, note))
    return tuple(terms)


def load_terms(path: Path) -> tuple[Term, ...] | None:
    """Load the table. A missing file is distinct from a saved empty table."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}：术语表应使用 UTF-8 编码") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}：术语表 JSON 格式有误（第 {exc.lineno} 行，第 {exc.colno} 列）") from exc
    try:
        return validate_terms(data)
    except ValueError as exc:
        raise ValueError(f"{path}：{exc}") from exc


def save_terms(path: Path, terms: Iterable[Term]) -> None:
    """Validate before replacing the file and save spellings as arrays."""
    entries = [{"ja": list(term.ja) if isinstance(term.ja, tuple) else term.ja,
                "zh": list(term.zh) if isinstance(term.zh, tuple) else term.zh, "note": term.note}
               for term in terms]
    data = {"format": FORMAT, "format_version": FORMAT_VERSION, "terms": entries}
    validated = validate_terms(data)
    data["terms"] = [{"ja": list(term.ja), "zh": list(term.zh), **({"note": term.note} if term.note else {})}
                     for term in validated]
    write_json_atomic(path, data)


def _time_text(ms: int) -> str:
    hours, minutes, seconds = cs_to_ass((ms + 5) // 10).split(":")
    return f"{int(minutes)}:{seconds}" if hours == "0" else f"{hours}:{minutes}:{seconds}"


def check_terms(terms: Sequence[Term], episodes: Iterable[tuple[str, Document | None]], *,
                check_cancelled: Callable[[], None] | None = None) -> tuple[list[dict], list[dict]]:
    """Return inconsistencies in episode/group/table order and per-term counts in table order.

    The caller supplies saved or live documents. A term counts at most once per group,
    even when more than one of its Japanese spellings matches. Found alternatives
    use the registered spellings and identify their entries by the ja aliases.
    """
    if not terms:
        return [], []
    simplify = DisplayRules(zh_script="simplified", zh_traditional_variant="std").convert
    ja_forms = [tuple((spelling, _without_spaces(spelling)) for spelling in term.ja) for term in terms]
    zh_forms = [tuple((spelling, simplify(_without_spaces(spelling))) for spelling in term.zh) for term in terms]
    summaries = [dict(ja=list(term.ja), zh=list(term.zh), note=term.note, total=0, consistent=0, inconsistent=0)
                 for term in terms]
    issues = []
    for episode, doc in episodes:
        if check_cancelled:
            check_cancelled()
        if doc is None:
            continue
        for row, group in enumerate(doc.groups, 1):
            if check_cancelled:
                check_cancelled()
            if "hidden" in group.flags:
                continue
            lanes = {"original": [], "translation": []}
            for member in doc.members_of(group):
                if member.role != "comment" and member.lane in lanes:
                    lanes[member.lane].append(member)
            if not lanes["original"] or not lanes["translation"]:
                continue
            original = "\n".join(VisibleText(member.text).text for member in lanes["original"])
            source = _without_spaces(original)
            matched = []
            for index, forms in enumerate(ja_forms):
                spelling = next((form for form, key in forms if key in source), None)
                if spelling is not None:
                    matched.append((index, spelling))
            if not matched:
                continue
            translation = "\n".join(VisibleText(member.text).text for member in lanes["translation"])
            target = simplify(_without_spaces(translation))
            translated = [[form for form, key in forms if key in target] for forms in zh_forms]
            for index, spelling in matched:
                summary = summaries[index]
                summary["total"] += 1
                if translated[index]:
                    summary["consistent"] += 1
                    continue
                summary["inconsistent"] += 1
                found = [{"ja": list(terms[other].ja), "zh": form}
                         for other, forms in enumerate(translated) if other != index
                         for form in dict.fromkeys(forms)]
                issues.append(dict(episode=episode, row=row, group=group.id,
                                   time=_time_text(doc.group_time(group)[0]), ja=spelling,
                                   expected=list(terms[index].zh), found=found,
                                   original=original, translation=translation, note=terms[index].note))
    return issues, summaries


def term_issue_text(issue: dict) -> str:
    def quoted(spellings):
        return "／".join("「" + " ".join(spelling.splitlines()) + "」" for spelling in spellings)

    found = issue["found"]
    current = (f"现在写作{quoted(dict.fromkeys(item['zh'] for item in found))}（另一条术语）"
               if found else "现在没有这个写法")
    return f"原文{quoted([issue['ja']])}，译文应作{quoted(issue['expected'])}，{current}"
