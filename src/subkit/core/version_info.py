"""Version metadata for tools that run without Qt."""

from __future__ import annotations

import hashlib
from pathlib import Path
from subprocess import SubprocessError

from subkit_app import APP_VERSION

from ..proc import run


def _git(root: Path, *args: str) -> str | None:
    try:
        return run(["git", "--no-optional-locks", "-C", str(root), *args],
                   capture_output=True, check=True, encoding="utf-8",
                   errors="replace", timeout=10).stdout.strip()
    except (OSError, SubprocessError):
        return None


def version_info() -> dict[str, str | bool | None]:
    src = Path(__file__).resolve().parents[2]
    root = src.parent
    commit = dirty = None
    if (root / ".git").exists():
        commit = _git(root, "rev-parse", "--short", "HEAD")
        # Tracked changes anywhere, plus new files under src/ that the source fingerprint already covers.
        status = _git(root, "status", "--porcelain", "--untracked-files=all")
        dirty = (any(not line.startswith("??") or line[3:].startswith("src/") for line in status.splitlines())
                 if status is not None else None)

    digest = hashlib.sha256()
    paths = sorted((path.relative_to(src).as_posix(), path) for path in src.rglob("*.py") if path.is_file())
    for relative, path in paths:
        # NUL separates the path and contents of each Python source file.
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return {"app": APP_VERSION, "commit": commit, "dirty": dirty, "source_sha": digest.hexdigest()[:12]}
