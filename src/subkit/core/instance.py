"""Coordinate DuoSub and script writes with a lock inside each project.

Call require_project_closed(root) at script start to hold the lock until
process exit. Use with require_project_closed(root): to release it sooner.
Child commands inherit permission to write while the caller holds the lock.
"""

from collections.abc import Callable, Iterable
from datetime import datetime
import errno
import getpass
import json
import os
from pathlib import Path
import secrets
import stat
import sys
from threading import Lock
from weakref import WeakSet

from ..model.serialize import read_json
from .workspace import DOCUMENT_FILE, PROJECT_FILE


# Lock beyond EOF so normal reads and copies never overlap the locked range.
_LOCK_OFFSET = 0x7FFFFFF0


def _pipe_running(name: str) -> bool | None:
    import ctypes
    from ctypes import wintypes

    try:
        wait = ctypes.WinDLL("kernel32", use_last_error=True).WaitNamedPipeW
        wait.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
        wait.restype = wintypes.BOOL
        # A busy pipe belongs to a live instance. Waiting does not connect.
        if wait(rf"\\.\pipe\{name}", 1):
            return True
        error = ctypes.get_last_error()
    except (AttributeError, OSError):
        return None
    if error == 2:  # ERROR_FILE_NOT_FOUND
        return False
    if error in (121, 231):  # ERROR_SEM_TIMEOUT, ERROR_PIPE_BUSY
        return True
    return None


def duosub_running() -> bool | None:
    if sys.platform != "win32":
        return None
    # Match subkit_app.single_instance.server_name().
    try:
        return _pipe_running("DuoSub-" + getpass.getuser())
    except (AttributeError, OSError):
        return None


def marker_name() -> str:
    return "DuoSub-" + getpass.getuser() + "-projects"


def duosub_marker_running() -> bool | None:
    if sys.platform != "win32":
        return None
    try:
        return _pipe_running(marker_name())
    except (AttributeError, OSError):
        return None


class FileLockBusy(BlockingIOError):
    """Another holder has the lock."""


def _windows_lock(fd: int, *, acquire: bool) -> None:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    region = Overlapped(Offset=_LOCK_OFFSET)
    handle = msvcrt.get_osfhandle(fd)
    if acquire:
        change = kernel.LockFileEx
        change.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                           wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped))
        change.restype = wintypes.BOOL
        exclusive_nonblocking = 0x0002 | 0x0001  # LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY
        result = change(handle, exclusive_nonblocking, 0, 1, 0, ctypes.byref(region))
    else:
        change = kernel.UnlockFileEx
        change.argtypes = (wintypes.HANDLE, wintypes.DWORD,
                           wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped))
        change.restype = wintypes.BOOL
        result = change(handle, 0, 1, 0, ctypes.byref(region))
    if not result:
        error = ctypes.get_last_error()
        if acquire and error == 33:  # ERROR_LOCK_VIOLATION
            raise FileLockBusy(errno.EAGAIN, os.strerror(errno.EAGAIN))
        raise ctypes.WinError(error)


def _posix_lock(stream, path: Path, opened) -> bool:
    import fcntl

    # Reading or copying in this process can drop its process-scoped lockf
    # lock. flock keeps exclusion and protects the pathname during release.
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise FileLockBusy(exc.errno, exc.strerror, str(path)) from exc
    try:
        current = path.stat()
    except FileNotFoundError:
        return False
    if not os.path.samestat(opened, current):
        return False
    try:
        fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, _LOCK_OFFSET)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN):
            raise
        raise FileLockBusy(exc.errno, exc.strerror, str(path)) from exc
    return True


class LockFileUnsafe(OSError):
    """A lock path that could lead to another file. Still EINVAL; str() is the reason shown to people."""

    def __init__(self, path, reason: str):
        super().__init__(errno.EINVAL, reason, str(path))

    def __str__(self) -> str:
        return f"锁文件 {self.filename} {self.strerror}"


def _open_locked_file(path: Path):
    if path.resolve() != path:
        raise LockFileUnsafe(path, "的路径经过链接或重定向，为免改到别的文件，没有使用它")
    while True:
        # The Windows CRT shares reads and writes, but denies deletion while
        # any contender has this file open.
        stream = path.open("a+b", buffering=0)
        acquired = False
        try:
            opened = os.fstat(stream.fileno())
            # Truncating a hard link could overwrite a user's real file.
            if not stat.S_ISREG(opened.st_mode):
                raise LockFileUnsafe(path, "不是普通文件，为免改到别的文件，没有使用它")
            if opened.st_nlink > 1:
                raise LockFileUnsafe(path, "有多个硬链接，可能被其他程序占用，几秒后重试")
            if os.name == "nt":
                _windows_lock(stream.fileno(), acquire=True)
            elif not _posix_lock(stream, path, opened):
                continue
            acquired = True
            return stream
        finally:
            if not acquired:
                stream.close()


_posix_streams = WeakSet()


class FileLock:
    """An exclusive, non-blocking lock on a dedicated metadata file.

    Construction acquires the lock or raises FileLockBusy. The optional
    project callback reads the name while the caller holds the lock.
    """

    def __init__(self, path, *, kind: str, program: str | None = None,
                 project: Callable[[], str] | None = None, token: str | None = None):
        self.path = Path(os.path.abspath(path))
        self._stream = _open_locked_file(self.path)
        ready = False
        try:
            if os.name != "nt":
                _posix_streams.add(self._stream)
            self.holder = {
                "kind": kind,
                "program": program if program is not None else Path(sys.argv[0]).name or "python",
                "pid": os.getpid(),
                "since": datetime.now().astimezone().isoformat(timespec="seconds"),
                "project": project() if project is not None else None,
            }
            if token is not None:
                self.holder["token"] = token
            data = json.dumps(self.holder, ensure_ascii=False).encode("utf-8")
            self._stream.truncate(0)
            self._stream.seek(0)
            if self._stream.write(data) != len(data):
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(self.path))
            ready = True
        finally:
            if not ready:
                self.release()

    @property
    def released(self) -> bool:
        return self._stream.closed

    def _unlink(self) -> None:
        try:
            os.unlink(self.path)
        except (PermissionError, FileNotFoundError):
            pass

    def release(self) -> None:
        stream = self._stream
        if stream.closed:
            return
        with stream:
            if os.name == "nt":
                _windows_lock(stream.fileno(), acquire=False)
            else:
                import fcntl

                fcntl.lockf(stream, fcntl.LOCK_UN, 1, _LOCK_OFFSET)
                # Hold flock until after unlink. A contender that opened this
                # inode before unlink has to verify it still owns the path.
                self._unlink()
        if os.name == "nt":
            self._unlink()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def read_lock_info(path) -> dict | None:
    """Read diagnostic metadata without acquiring its lock."""
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def project_name(root) -> str:
    root = Path(root)
    data = read_lock_info(root / PROJECT_FILE)
    name = data.get("name") if data is not None else None
    return name if isinstance(name, str) and name else root.name


class ProjectBusy(ValueError):
    def __init__(self, root: Path, name: str, holder: dict | None):
        self.root = root
        self.name = name
        self.holder = holder
        super().__init__(self._message())

    def _message(self) -> str:
        holder = self.holder or {}
        if holder.get("kind") == "duosub":
            return (f"《{self.name}》正在 DuoSub 里打开。先在 DuoSub 里打开别的工程，"
                    "或者用「文件 → 关闭工程」，再写入。")
        if holder.get("kind") == "script":
            program, pid, since = (holder.get(key) for key in ("program", "pid", "since"))
            if isinstance(program, str) and program and type(pid) is int and isinstance(since, str):
                try:
                    started = datetime.fromisoformat(since)
                except ValueError:
                    pass
                else:
                    return (f"《{self.name}》正在被另一个脚本写入（{program}，进程 {pid}，"
                            f"{started:%H:%M} 开始）。等它写完再试。")
        self.holder = None
        return f"《{self.name}》正被别的程序占用，无法确认是谁。"


class ProjectUnknown(ValueError):
    """The project cannot safely be written."""


def _unknown(name: str, reason: str) -> ProjectUnknown:
    return ProjectUnknown(f"无法确认《{name}》有没有在 DuoSub 里打开：{reason}")


_PROJECT_LOCK_ENV = "DUOSUB_PROJECT_LOCKS"


def _project_lock_tokens() -> dict:
    try:
        tokens = json.loads(os.environ.get(_PROJECT_LOCK_ENV, "{}"))
    except json.JSONDecodeError:
        return {}
    return tokens if isinstance(tokens, dict) else {}


def _remove_project_lock_token(key: str, token: str | None) -> None:
    if token is None:
        return
    tokens = _project_lock_tokens()
    if tokens.get(key) != token:
        return
    del tokens[key]
    if tokens:
        os.environ[_PROJECT_LOCK_ENV] = json.dumps(tokens, ensure_ascii=False)
    else:
        os.environ.pop(_PROJECT_LOCK_ENV, None)


class ProjectLock:
    def __init__(self, root: Path, name: str, path: Path, file: FileLock | None = None):
        self.root = root
        self.name = name
        self.path = path
        self._file = file

    @property
    def released(self) -> bool:
        return _project_locks.get(os.path.normcase(self.root)) is not self

    def release(self) -> None:
        key = os.path.normcase(self.root)
        with _project_guard:
            if self.released:
                return
            del _project_locks[key]
            if self._file is None:
                return
            try:
                self._file.release()
            finally:
                _remove_project_lock_token(key, self._file.holder.get("token"))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


_project_guard = Lock()
# Keep locks alive even when a script ignores the return value.
_project_locks: dict[str, ProjectLock] = {}


def _close_inherited_locks() -> None:
    global _project_guard
    # Closing the fork's copies keeps the parent's locks owned by the parent.
    # Explicitly unlocking an inherited flock would release the parent's lock.
    for stream in list(_posix_streams):
        stream.close()
    _posix_streams.clear()
    _project_locks.clear()
    _project_guard = Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_close_inherited_locks)


def held_project_lock(root) -> ProjectLock | None:
    """Return the lock already held in this process for the resolved project."""
    key = os.path.normcase(Path(root).resolve())
    with _project_guard:
        return _project_locks.get(key)


def lock_project(root, *, kind: str = "script", program: str | None = None) -> ProjectLock:
    lock, _ = _lock_project(root, kind=kind, program=program)
    return lock


def _lock_project(root, *, kind: str, program: str | None = None) -> tuple[ProjectLock, bool]:
    root = Path(root).resolve()
    key = os.path.normcase(root)
    with _project_guard:
        held = _project_locks.get(key)
        if held is not None:
            return held, False
        path = root / "cache" / "duosub.lock"
        token = secrets.token_hex(16) if kind == "script" else None
        try:
            if not (root / PROJECT_FILE).is_file():
                raise ValueError(f"{root} 不是双语字幕工坊工程")
            path.parent.mkdir(exist_ok=True)
            file = FileLock(path, kind=kind, program=program, project=lambda: project_name(root), token=token)
        except FileLockBusy as exc:
            name = project_name(root)
            holder = read_lock_info(path)
            inherited = holder.get("token") if holder and holder.get("kind") == "script" else None
            # A GUI started by a script must still wait for that script to finish writing.
            if (kind != "script" or not isinstance(inherited, str) or not inherited
                    or inherited != _project_lock_tokens().get(key)):
                raise ProjectBusy(root, name, holder) from exc
            lock = ProjectLock(root, name, path)
        except OSError as exc:
            raise _unknown(project_name(root), str(exc)) from exc
        else:
            lock = ProjectLock(root, file.holder["project"], file.path, file)
            if token is not None:
                try:
                    tokens = _project_lock_tokens()
                    tokens[key] = token
                    os.environ[_PROJECT_LOCK_ENV] = json.dumps(tokens, ensure_ascii=False)
                except (OSError, ValueError) as exc:
                    file.release()
                    raise _unknown(lock.name, str(exc)) from exc
        _project_locks[key] = lock
        return lock, True


def pending_autosaves(root, episodes: Iterable[str] | None = None) -> list[str]:
    """Find newer, different autosaves without opening or changing episodes."""
    selected = set(episodes) if episodes is not None else None
    if selected is not None and not selected:
        return []
    root = Path(root)
    pending = []
    for entry in read_json(root / PROJECT_FILE).get("episodes", []):
        eid = entry["id"]
        if selected is not None and eid not in selected:
            continue
        folder = root / entry["path"]
        autosave = folder / "journal" / "autosave.json"
        saved = folder / DOCUMENT_FILE
        # Match Episode.autosave_recovery without decoding a Document.
        if (autosave.is_file() and saved.is_file() and autosave.stat().st_mtime > saved.stat().st_mtime
                and read_json(autosave) != read_json(saved)):
            pending.append(eid)
    return pending


def require_project_closed(project_root, *, episodes: Iterable[str] | None = None) -> ProjectLock:
    lock, acquired = _lock_project(project_root, kind="script")
    ready = False
    try:
        if sys.platform == "win32":
            running = duosub_running()
            if running is None:
                raise _unknown(lock.name, "查不到 DuoSub 是否在运行。")
            if running and duosub_marker_running() is not True:
                raise _unknown(lock.name, "运行中的 DuoSub 是旧版，不会标出打开的工程。重启 DuoSub 后再写入。")
        try:
            pending = pending_autosaves(lock.root, episodes)
        except (OSError, ValueError) as exc:
            raise _unknown(lock.name, str(exc)) from exc
        if pending:
            raise ProjectUnknown(f"《{lock.name}》{pending[0]} 有 DuoSub 没正常关闭时留下的自动保存，"
                                 "还没恢复或丢弃。先在 DuoSub 里打开这一集，选「恢复」或「丢弃」，再写入。")
        ready = True
        return lock
    finally:
        if acquired and not ready:
            lock.release()
