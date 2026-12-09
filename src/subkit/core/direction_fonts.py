"""Apply explicitly configured font mappings to a finished ASS export."""

from __future__ import annotations

import os
import re
from functools import lru_cache
from itertools import count
from pathlib import Path
from struct import error as StructError
from time import strftime

from ..ass import AssDocument
from ..ass.tags import parse_block
from ..ass.text import tokenize
from ..config import Config
from . import fontcheck

_FONT_SUFFIXES = {".ttf", ".otf", ".ttc", ".otc"}
_NAME_IDS = {1, 4, 6, 16, 21}


def font_name(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or re.search(r"[,\\{}\x00-\x1f]", value):
        raise ValueError("字体名不能为空，也不能含逗号、反斜杠、花括号或控制字符")
    return value.strip()


def backup_font_settings(path: Path, original: bytes) -> Path:
    """Keep the previous project settings before changing an export font mapping."""
    folder = path.parent / "journal" / "backups"
    if folder.resolve() != folder:
        raise ValueError("工程备份目录经过重定向")
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"subkit-project-{strftime('%Y%m%d-%H%M%S')}-换字体前"
    for index in count():
        suffix = f"-{index}" if index else ""
        backup = folder / f"{stem}{suffix}.json"
        try:
            with backup.open("xb") as stream:
                stream.write(original)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            continue
        return backup


def _font_key(name: str) -> str:
    return name.strip().lstrip("@").casefold()


@lru_cache(maxsize=2048)
def _face_names(path: Path, size: int, mtime_ns: int) -> tuple[bool, tuple[set[str], ...]]:
    from fontTools.ttLib import TTCollection, TTFont

    def names(face):
        return {_font_key(record.toUnicode(errors="replace")) for record in face["name"].names
                if record.nameID in _NAME_IDS}

    with path.open("rb") as stream:
        collection = stream.read(4) == b"ttcf"
        stream.seek(0)
        if collection:
            with TTCollection(stream, lazy=True) as fonts:
                return True, tuple(names(face) for face in fonts.fonts)
        with TTFont(stream, lazy=True) as face:
            return False, (names(face),)


@lru_cache(maxsize=48)
def _cmap(path: Path, size: int, mtime_ns: int, face_index: int) -> frozenset[int]:
    from fontTools.ttLib import TTFont

    with TTFont(path, fontNumber=face_index, lazy=True) as face:
        cmap = face.getBestCmap()
        if not cmap:
            raise ValueError("没有可用的 Unicode cmap")
        return frozenset(cp for cp, glyph in cmap.items() if glyph != ".notdef")


class _Coverage:
    def __init__(self, root: Path, missing: dict[str, str]):
        self.root = root
        self.missing = missing
        self.cache: dict[str, frozenset[int] | None] = {}
        self.library = fontcheck.FontLibrary(fontcheck.DEFAULT_FONT_LIBRARY)
        self.installed = None
        self.directories = None

    def get(self, name: str) -> frozenset[int] | None:
        key = _font_key(name)
        if key not in self.cache:
            coverage, reason = self._lookup(name, key)
            self.cache[key] = coverage
            if coverage is None:
                self.missing[name] = reason
        return self.cache[key]

    def _indexed_paths(self, name: str, key: str):
        yield from self.installed.get(key, ())
        for path in self.library.lookup(name.strip().lstrip("@")):
            yield self.library.path.parent / Path(path)

    def _configured_paths(self, problems: list[str]):
        if self.directories is None:
            config = Config.load(self.root)
            self.directories = [config.path(folder) for folder in config["tools"]["fonts_dirs"]]
        for folder in self.directories:
            try:
                if folder.is_dir():
                    yield from (path for path in sorted(folder.iterdir()) if path.suffix.lower() in _FONT_SUFFIXES)
            except OSError as exc:
                problems.append(f"无法读取字体目录：{exc}")

    def _lookup(self, name: str, key: str) -> tuple[frozenset[int] | None, str]:
        try:
            from fontTools.ttLib import TTLibError
        except ImportError as exc:
            return None, f"无法加载 fontTools：{exc}"
        if self.installed is None:
            self.installed = fontcheck.installed_font_files()
        problems = []
        seen = set()
        for indexed, paths in ((True, self._indexed_paths(name, key)), (False, self._configured_paths(problems))):
            for path in paths:
                if path in seen:
                    continue
                seen.add(path)
                try:
                    stat = path.stat()
                    stamp = (path, stat.st_size, stat.st_mtime_ns)
                    collection, faces = _face_names(*stamp)
                    matching = [index for index, names in enumerate(faces) if key in names]
                    if not matching and indexed and not collection:
                        matching = [0]  # A standalone file can have a registered alias.
                    if matching:
                        return _cmap(*stamp, matching[0]), ""
                    if indexed:
                        problems.append(f"{path.name} 没有同名字体面")
                except (OSError, TTLibError, KeyError, ValueError, StructError) as exc:
                    if indexed:
                        problems.append(f"{path.name}：{exc}")
        reason = "；".join(dict.fromkeys(problems)) if problems else "找不到字体文件"
        if self.library.error:
            reason += f"（字体库：{self.library.error}）"
        return None, reason


def apply_font_swap(ass: AssDocument, setting: dict, root: Path, *, runner=None) -> dict:
    """Change only matching styles and tags. Event order and ownership are unchanged."""
    mappings = {font_name(source).casefold(): font_name(target) for source, target in setting.get("map", {}).items()}
    if not mappings:
        return {}
    fallbacks = [font_name(name) for name in setting.get("fallback", ())]
    report = {"styles": 0, "tags": 0, "fallback_count": 0, "fallback_chars": {}, "missing_fonts": {},
              "missing_glyphs": {}, "fallback_glyphs": {}}
    coverage = _Coverage(root, report["missing_fonts"])
    style_fonts = {}
    for style in ass.styles:
        original = style.get("Fontname")
        replacement = mappings.get(original.strip().casefold())
        if replacement is not None:
            style.set("Fontname", replacement)
            report["styles"] += 1
        style_fonts[style.name.casefold()] = replacement

    for index, event in enumerate(ass.events):
        if runner is not None:
            runner.check_cancelled()
        event_font = style_fonts.get(event.style.casefold(), style_fonts.get("default"))
        reset_font = current_font = event_font
        drawing = False

        def rewrite_tags(body, tags):
            nonlocal reset_font, current_font, drawing
            parts, cursor = [], 0
            for tag in tags:
                start = body.index(tag.raw, cursor)
                parts.append(body[cursor:start])
                raw = tag.raw
                arg = tag.arg.strip()
                if tag.name == "fn":
                    if arg in ("", "0"):
                        current_font = reset_font
                    else:
                        current_font = mappings.get(arg.casefold())
                        if current_font is not None:
                            report["tags"] += 1
                            raw = rf"\fn{current_font}"
                elif tag.name == "r":
                    reset_font = style_fonts.get(arg.casefold(), event_font)
                    current_font = reset_font
                elif tag.name == "p":
                    drawing = (tag.num() or 0) > 0
                elif tag.name == "t" and tag.paren and raw.endswith(")"):
                    opening = raw.index("(") + 1
                    raw = raw[:opening] + rewrite_tags(tag.arg, parse_block(tag.arg)) + ")"
                parts.append(raw)
                cursor = start + len(tag.raw)
            parts.append(body[cursor:])
            return "".join(parts)

        output = []
        event_fallbacks = {}
        inline_font = False
        for token in tokenize(event.text):
            if token.kind == "tags":
                inline_font = inline_font or any(tag.name == "fn" for tag in token.tags)
                output.append("{" + rewrite_tags(token.raw[1:-1], token.tags) + "}")
                continue
            if not event.is_dialogue or drawing or current_font is None or token.kind not in ("text", "drawing"):
                output.append(token.raw)
                continue
            chars = coverage.get(current_font)
            if chars is None:
                output.append(token.raw)
                continue
            for char in token.raw:
                if not char.isprintable() or char in r"{}\ " or ord(char) in chars:
                    output.append(char)
                    continue
                for fallback in fallbacks:
                    if ord(char) in (coverage.get(fallback) or ()):
                        output.append(rf"{{\fn{fallback}}}{char}{{\fn{current_font}}}")
                        report["fallback_count"] += 1
                        report["fallback_chars"].setdefault(fallback, {})[char] = None
                        event_fallbacks.setdefault(current_font, {})[char] = fallback
                        break
                else:
                    output.append(char)
                    report["missing_glyphs"].setdefault(index, {}).setdefault(current_font, {})[char] = None
        event.text = "".join(output)
        if event_fallbacks:
            report["fallback_glyphs"][index] = {"inline_font": inline_font, "fonts": event_fallbacks}
    report["fallback_chars"] = {name: "".join(chars) for name, chars in report["fallback_chars"].items()}
    report["missing_glyphs"] = {index: {name: "".join(chars) for name, chars in fonts.items()}
                                for index, fonts in report["missing_glyphs"].items()}
    return report
