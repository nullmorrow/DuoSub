"""Episode export and project lookup without persisting coordinate or dictionary migrations."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from functools import cached_property
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from .people import CharacterBook
from .workspace import Episode, Project


class ReadOnlyProject(Project):
    @cached_property
    def _characters(self):
        # CharacterBook.load can migrate old JSON or TSV and write defaults.
        path = self.root / self.data.get("dictionaries", {}).get("characters_json", "dict/characters.json")
        tsv = self.dict_path("characters")
        if not tsv.exists():
            tsv = self.root / "dict" / "characters.tsv"
        with TemporaryDirectory(prefix="duosub-characters-") as folder:
            snapshot = Path(folder) / "characters.json"
            if path.exists():
                shutil.copyfile(path, snapshot)
            return CharacterBook.load(snapshot, tsv=tsv if tsv.suffix.lower() == ".tsv" else None,
                                      translation=self.languages.get("translation", "zh-Hant"),
                                      original=self.languages.get("original", ""))

    def character_book(self):
        return self._characters


class ReadOnlyEpisode(Episode):
    @classmethod
    def from_episode(cls, episode: Episode) -> "ReadOnlyEpisode":
        if type(episode) is cls:
            return episode
        project = ReadOnlyProject(episode.project.root, episode.project.data)
        return cls(project, episode.dir, deepcopy(episode.data), episode.sources, episode.document)

    def _sync_coordinates(self) -> None:
        """Keep saved coordinates for inspection. Export syncs its own snapshot."""

    def save_meta(self) -> None:
        """Keep any newly probed video geometry in memory."""

    def build_export(self, **options):
        # The coordinate migration can back up and save the document. Reuse it in
        # scratch when needed, then export against the real source copies.
        recorded = self.document.extra.get("coordinate_playres") or self.settings()["playres"]
        if tuple(recorded) == self.effective_playres():
            return super().build_export(**options)
        with TemporaryDirectory(prefix="duosub-coordinates-") as folder:
            snapshot = replace(self, dir=Path(folder), document=deepcopy(self.document))
            Episode._sync_coordinates(snapshot)
            snapshot.dir = self.dir
            return Episode.build_export(snapshot, **options)
