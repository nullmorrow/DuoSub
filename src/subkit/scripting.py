"""Guarded edits to saved DuoSub projects from Python scripts."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
import json
from pathlib import Path

from .core.ops import Editor
from .core.readonly import ReadOnlyEpisode, ReadOnlyProject
from .core.text_history import Writer, _now
from .core.workspace import DOCUMENT_FILE, select_episode_entries
from .duosub_cli import (
    _HISTORY_FILE, _apply_paths, _backup_episode, _check_episode_files, _episode_files,
    _require_project_closed, _rollback_episode_files,
)
from .model.serialize import document_to_json, save_document


@dataclass(frozen=True)
class _ScriptEpisode:
    _episode: ReadOnlyEpisode
    editor: Editor
    _entry: dict
    _original: dict | None

    @property
    def id(self):
        return self._episode.id

    @property
    def dir(self):
        return self._episode.dir

    @property
    def document(self):
        return self.editor.doc

    @property
    def sources(self):
        return self.editor.sources

    @property
    def reading_engine(self):
        return self._episode.reading_engine


class _ScriptSession:
    def __init__(self, project, *, write, tool, author, batch, locks, resources):
        self._project = project
        self._write = write
        self._locks = locks
        self._resources = resources
        self._episodes: dict[str, _ScriptEpisode] = {}
        self._paths: set[Path] = set()
        self._scopes: list[tuple[Writer, ExitStack]] = []
        self._writer = Writer(by="tool", tool=tool, author=author, batch_label=batch, reuse_batch=False)
        self._writer.batch_for(_now())
        self._finished = False

    def _require_open(self):
        if self._finished:
            raise RuntimeError("脚本会话已结束，请重新打开")

    def open(self, eid, **editor_kwargs) -> _ScriptEpisode:
        """Open an episode once. Extra keyword arguments configure its Editor."""
        self._require_open()
        entry, = select_episode_entries(self._project, eid)
        eid = entry["id"]
        if eid in self._episodes:
            if editor_kwargs:
                raise ValueError(f"集已打开，不能重新设置编辑器：{eid}")
            return self._episodes[eid]
        path = _apply_paths(self._project, entry, writing=self._write)
        resolved = path.resolve()
        if resolved in self._paths:
            raise ValueError("多集指向同一目录")
        if self._write:
            _require_project_closed(self._locks, self._project.root, episodes=(eid,))
        if not (path / DOCUMENT_FILE).is_file():
            raise ValueError("该集没有已保存的文档")
        original = _episode_files(path) if self._write else None
        episode = ReadOnlyEpisode.open(self._project, path)
        if episode.id != eid:
            raise ValueError(f"集索引和集文件的 ID 对不上：{episode.id}")
        if episode.document is None:
            raise ValueError("该集没有已保存的文档")
        if original is not None and document_to_json(episode.document) != json.loads(original[DOCUMENT_FILE]):
            raise ValueError(f"打开后保存会改写无关字段：{eid}")

        editor_kwargs.setdefault("reading_engine_factory", episode.reading_engine)
        editor = Editor(episode.document, episode.sources, **editor_kwargs)
        if self._write:
            history = episode.text_history
            _check_episode_files(path, original)
            history.attach(editor)
            self._resources.callback(history.detach)
        for writer, scope in self._scopes:
            scope.enter_context(editor.history.writing(writer))
        opened = _ScriptEpisode(episode, editor, entry, original)
        self._episodes[eid] = opened
        self._paths.add(resolved)
        return opened

    @contextmanager
    def writing(self, reason=None, reasons=None, *, confidences=None, changes=None):
        """Supply a default reason and per-member overrides for the next edits."""
        self._require_open()
        writer = replace(self._writer, reason=reason, reasons=reasons, confidences=confidences, changes=changes)
        writer.batch_record = self._writer.batch_record
        with ExitStack() as scope:
            for episode in self._episodes.values():
                scope.enter_context(episode.editor.history.writing(writer))
            self._scopes.append((writer, scope))
            try:
                yield
            finally:
                self._scopes.pop()

    def save(self) -> dict[str, Path]:
        """Commit the session and return the backup path for each saved episode."""
        self._require_open()
        if not self._write:
            raise ValueError("试跑会话不能保存")
        self._finished = True
        changed = []
        for opened in self._episodes.values():
            if document_to_json(opened.document) != json.loads(opened._original[DOCUMENT_FILE]):
                changed.append(opened)
        if not changed:
            return {}

        _require_project_closed(self._locks, self._project.root, episodes=self._episodes)
        for opened in changed:
            _apply_paths(self._project, opened._entry, writing=True)
            _check_episode_files(opened.dir, opened._original)

        backups, attempted = {}, []
        try:
            for opened in changed:
                episode, original = opened._episode, opened._original

                def remember_backup(path):
                    attempted.append((episode.id, episode.dir, {path.relative_to(episode.dir): None}))

                backups[episode.id] = _backup_episode(
                    episode, original, self._writer.batch_label, before_copy=remember_backup,
                )
                _check_episode_files(episode.dir, original)
                attempted.append((episode.id, episode.dir, {name: original[name]
                                                           for name in (DOCUMENT_FILE, _HISTORY_FILE)}))
                if episode.text_history.pending:
                    episode.text_history.flush()
                save_document(opened.document, episode.dir / DOCUMENT_FILE, before_upgrade_backup=remember_backup)
        except BaseException as exc:
            errors = _rollback_episode_files(attempted)
            if errors:
                raise OSError("写入失败，回滚未完成 · " + " · ".join(errors)) from exc
            raise
        return backups


@contextmanager
def script_session(project_root, *, write: bool, tool: str, author: str | None = None, batch: str):
    """Edit through Editor, with one explicit save per session.

    with script_session(root, write=True, tool="fix_terms.py", batch="译文精修") as s:
        ep = s.open("S01E020")
        with s.writing(reason="统一用词", reasons={mid: "统一人名"}):
            ep.editor.replace_text(mid, "新译文")
        backups = s.save()

    Use write=False to try edits in memory. Exiting never saves implicitly.
    """
    if not isinstance(batch, str) or not batch or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in batch):
        raise ValueError("批次名必须能用在备份文件名里")
    root = Path(project_root).resolve()
    locks = set()
    try:
        if write:
            _require_project_closed(locks, root, episodes=())
        with ExitStack() as resources:
            project = ReadOnlyProject.open(root)
            session = _ScriptSession(project, write=write, tool=tool, author=author, batch=batch,
                                     locks=locks, resources=resources)
            with session.writing():
                try:
                    yield session
                finally:
                    session._finished = True
    finally:
        for lock in locks:
            lock.release()
