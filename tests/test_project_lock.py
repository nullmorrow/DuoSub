"""Per-project locking across real processes and autosave checks."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
import errno
import gc
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from subkit import duosub_cli
from subkit.core import delivery, instance
from subkit.core.editor_text import editing_text
from subkit.core.workspace import DOCUMENT_FILE, PROJECT_FILE, Project
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import load_document
from subkit.proc import hidden


_SRC = Path(__file__).resolve().parents[1] / "src"
_LOCK_ENV = "DUOSUB_PROJECT_LOCKS"
_CHILD = """\
from pathlib import Path
import sys
from subkit.core.instance import lock_project

root, kind, program, ready, corrupt = sys.argv[1:]
with lock_project(root, kind=kind, program=program) as lock:
    if corrupt:
        lock.path.write_bytes(b'{')
    Path(ready).write_bytes(b'')
    sys.stdin.read()
"""


class ProjectLockTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(TemporaryDirectory(dir=os.environ.get("TEMP"))))
        self.root = self.make_project("试验工程")
        self.lock_path = self.root / "cache" / "duosub.lock"

    def make_project(self, name, episodes=("S01E01",)):
        root = self.scratch / name
        root.mkdir()
        entries = [{"id": eid, "path": f"episodes/{eid}"} for eid in episodes]
        (root / PROJECT_FILE).write_text(
            json.dumps({"name": name, "episodes": entries}, ensure_ascii=False), encoding="utf-8")
        for entry in entries:
            folder = root / entry["path"]
            folder.mkdir(parents=True)
            (folder / DOCUMENT_FILE).write_text('{"saved": 1}', encoding="utf-8")
        return root

    def child_env(self):
        return {**os.environ, "PYTHONPATH": str(_SRC), "PYTHONIOENCODING": "utf-8"}

    def run_child(self, *args, env=None):
        return subprocess.run([sys.executable, "-B", "-X", "faulthandler", *args],
                              env=self.child_env() if env is None else env,
                              capture_output=True, text=True, encoding="utf-8", timeout=20, **hidden())

    @contextmanager
    def holder(self, root=None, *, kind="duosub", program="DuoSub", corrupt=False):
        ready = self.scratch / "ready"
        ready.unlink(missing_ok=True)
        env = self.child_env()
        args = [sys.executable, "-X", "faulthandler", "-c", _CHILD, str(root or self.root),
                kind, program, str(ready), "1" if corrupt else ""]
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, encoding="utf-8", env=env,
                              **hidden()) as child:
            try:
                deadline = time.monotonic() + 10
                while not ready.exists():
                    if child.poll() is not None:
                        output, _ = child.communicate()
                        self.fail(f"Lock holder exited with {child.returncode}: {output}")
                    if time.monotonic() >= deadline:
                        self.fail("Lock holder did not signal readiness")
                    time.sleep(.01)
                yield child
            finally:
                if child.poll() is None:
                    try:
                        output, _ = child.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.communicate()
                        raise
                    self.assertEqual(child.returncode, 0, output)

    def autosave(self, root, eid="S01E01", *, text='{"saved": 2}', delta=3):
        folder = root / "episodes" / eid
        saved = folder / DOCUMENT_FILE
        path = folder / "journal" / "autosave.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        stamp = saved.stat().st_mtime_ns + delta * 10**9
        os.utime(path, ns=(stamp, stamp))
        return path

    def test_duosub_holder_and_different_project(self):
        other = self.make_project("另一个工程")
        with self.holder() as child:
            with self.assertRaises(instance.ProjectBusy) as caught:
                instance.require_project_closed(self.root)
            error = caught.exception
            self.assertEqual(error.root, self.root.resolve())
            self.assertEqual(error.name, "试验工程")
            self.assertEqual(error.holder["pid"], child.pid)
            self.assertEqual(str(error), "《试验工程》正在 DuoSub 里打开。先在 DuoSub 里打开别的工程，"
                             "或者用「文件 → 关闭工程」，再写入。")
            with patch.object(instance, "duosub_running", return_value=True), \
                    patch.object(instance, "duosub_marker_running", return_value=True), \
                    instance.require_project_closed(other) as lock:
                self.assertEqual(lock.name, "另一个工程")

    def make_apply_project(self):
        project = Project.create(self.scratch / "目标.DuoSub", "写入目标")
        episode = project.add_episode("S01E01")
        member = Member("m", "g", "ja", "original", "dialogue", 1000, 2000,
                        runs=[Run("原文", ins="i", b=2)])
        episode.document = Document(episode.id, groups=[Group("g", members=["m"])], members={"m": member})
        episode.save()
        return project, episode

    def write_text_change(self, expected, replacement):
        changeset = self.scratch / "变更单.json"
        data = {
            "format": "duosub-changeset", "format_version": 1, "label": "试改",
            "changes": [{"id": "edit", "episode": "1", "group": "g", "member": "m",
                         "expect": {"text": expected}, "set": {"text": replacement}}],
        }
        changeset.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return changeset

    def test_apply_cli_writes_other_project_refuses_target_and_retries_after_crash(self):
        project, episode = self.make_apply_project()
        unrelated = project.add_episode("S01E02", number=2)
        unrelated.document = Document(unrelated.id)
        unrelated.save()
        self.autosave(project.root, unrelated.id)
        changeset = self.write_text_change("原文", "第一次")
        lock_path = project.root / "cache" / "duosub.lock"
        document_path = episode.dir / DOCUMENT_FILE

        def apply():
            out, err = StringIO(), StringIO()
            # Only the named-pipe compatibility probes are simulated.
            with patch.object(instance, "duosub_running", return_value=True), \
                    patch.object(instance, "duosub_marker_running", return_value=True), \
                    redirect_stdout(out), redirect_stderr(err):
                try:
                    code = duosub_cli.main(["apply", str(project.root), str(changeset), "--write"])
                except SystemExit as exc:
                    code = exc.code
            return code, out.getvalue(), err.getvalue()

        with self.holder():
            code, out, err = apply()
            self.assertEqual((code, err), (0, ""), out + err)
        self.assertEqual(editing_text(load_document(document_path).members["m"]), "第一次")
        self.assertFalse(lock_path.exists())

        self.write_text_change("第一次", "第二次")
        with self.holder(project.root) as child:
            before = {path: path.read_bytes() for path in project.root.rglob("*") if path.is_file()}
            code, out, err = apply()
            self.assertEqual((code, out), (2, ""), err)
            self.assertEqual(err.splitlines()[-1].split("error: ", 1)[-1],
                             "《写入目标》正在 DuoSub 里打开。先在 DuoSub 里打开别的工程，"
                             "或者用「文件 → 关闭工程」，再写入。")
            self.assertEqual({path: path.read_bytes() for path in project.root.rglob("*") if path.is_file()}, before)
            child.kill()
            child.wait(timeout=5)
        self.assertTrue(lock_path.exists())
        code, out, err = apply()
        self.assertEqual((code, err), (0, ""), out + err)
        self.assertEqual(editing_text(load_document(document_path).members["m"]), "第二次")
        self.assertFalse(lock_path.exists())

        self.write_text_change("第二次", "不应写入")
        self.autosave(project.root, episode.id)
        code, out, err = apply()
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("《写入目标》S01E01 有 DuoSub 没正常关闭时留下的自动保存", err)
        self.assertEqual(editing_text(load_document(document_path).members["m"]), "第二次")
        self.assertFalse(lock_path.exists())

    def test_apply_cli_subprocess_requires_matching_inherited_token(self):
        project, episode = self.make_apply_project()
        changeset = self.write_text_change("原文", "子进程写入")
        args = ("-m", "subkit.duosub_cli", "apply", str(project.root), str(changeset), "--write")
        document_path = episode.dir / DOCUMENT_FILE
        with instance.require_project_closed(project.root) as lock:
            holder_bytes = lock.path.read_bytes()
            child = self.run_child(*args)
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            self.assertEqual(editing_text(load_document(document_path).members["m"]), "子进程写入")
            self.assertFalse(lock.released)
            self.assertEqual(lock.path.read_bytes(), holder_bytes)

            self.write_text_change("子进程写入", "不应写入")
            before = document_path.read_bytes()
            env = self.child_env()
            del env[_LOCK_ENV]
            child = self.run_child(*args, env=env)
            self.assertEqual(child.returncode, 2, child.stdout + child.stderr)
            self.assertIn("《写入目标》正在被另一个脚本写入", child.stderr)
            self.assertEqual(document_path.read_bytes(), before)

    def test_delegated_release_preserves_inherited_environment_and_holder_file(self):
        child_code = """\
import os
import sys
from subkit.core import instance

root = sys.argv[1]
token_map = os.environ["DUOSUB_PROJECT_LOCKS"]
try:
    instance.lock_project(root, kind="duosub")
except instance.ProjectBusy:
    pass
else:
    raise AssertionError("DuoSub must wait while the parent script writes")

with instance.lock_project(root) as lock:
    assert instance.held_project_lock(root) is lock
    before = lock.path.read_bytes()
assert lock.released and instance.held_project_lock(root) is None
assert os.environ["DUOSUB_PROJECT_LOCKS"] == token_map
assert lock.path.read_bytes() == before
"""
        with instance.lock_project(self.root) as lock:
            child = self.run_child("-c", child_code, str(self.root))
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            self.assertFalse(lock.released)

    def test_apply_cli_in_process_preserves_caller_lock_on_success_and_refusal(self):
        project, episode = self.make_apply_project()
        changeset = self.write_text_change("原文", "同进程写入")
        args = ["apply", str(project.root), str(changeset), "--write"]
        out, err = StringIO(), StringIO()
        with patch.object(instance, "duosub_running", return_value=False), \
                instance.require_project_closed(project.root) as lock, \
                redirect_stdout(out), redirect_stderr(err):
            holder_bytes = lock.path.read_bytes()
            self.assertEqual(duosub_cli.main(args), 0, err.getvalue())
            document_path = episode.dir / DOCUMENT_FILE
            self.assertEqual(editing_text(load_document(document_path).members["m"]), "同进程写入")
            self.assertIs(instance.held_project_lock(project.root), lock)
            self.assertEqual(lock.path.read_bytes(), holder_bytes)

            self.write_text_change("同进程写入", "不应写入")
            self.autosave(project.root, episode.id)
            with self.assertRaises(SystemExit) as caught:
                duosub_cli.main(args)
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("有 DuoSub 没正常关闭时留下的自动保存", err.getvalue())
            self.assertEqual(editing_text(load_document(document_path).members["m"]), "同进程写入")
            self.assertIs(instance.held_project_lock(project.root), lock)
            self.assertEqual(lock.path.read_bytes(), holder_bytes)
        self.assertTrue(lock.released)
        self.assertIsNone(instance.held_project_lock(project.root))

    def test_script_tokens_merge_and_release_independently(self):
        other = self.make_project("另一个工程")
        key, other_key = (os.path.normcase(root.resolve()) for root in (self.root, other))
        with patch.dict(os.environ):
            os.environ.pop(_LOCK_ENV, None)
            with instance.lock_project(self.root) as lock:
                token = instance.read_lock_info(lock.path)["token"]
                self.assertRegex(token, r"^[0-9a-f]{32}$")
                self.assertEqual(json.loads(os.environ[_LOCK_ENV]), {key: token})
                with instance.lock_project(other) as other_lock:
                    other_token = instance.read_lock_info(other_lock.path)["token"]
                    self.assertNotEqual(other_token, token)
                    self.assertEqual(json.loads(os.environ[_LOCK_ENV]), {key: token, other_key: other_token})
                    lock.release()
                    self.assertEqual(json.loads(os.environ[_LOCK_ENV]), {other_key: other_token})
            self.assertNotIn(_LOCK_ENV, os.environ)

    def test_duosub_lock_never_changes_script_tokens(self):
        with patch.dict(os.environ, {_LOCK_ENV: '{"existing": "token"}'}):
            with instance.lock_project(self.root, kind="duosub") as lock:
                self.assertNotIn("token", instance.read_lock_info(lock.path))
                self.assertEqual(os.environ[_LOCK_ENV], '{"existing": "token"}')
            self.assertEqual(os.environ[_LOCK_ENV], '{"existing": "token"}')

    def test_script_holder_reports_program_pid_and_start_time(self):
        with self.holder(kind="script", program="写字幕.py") as child:
            with self.assertRaises(instance.ProjectBusy) as caught:
                instance.lock_project(self.root)
            info = caught.exception.holder
            self.assertEqual(info["kind"], "script")
            self.assertEqual(info["project"], "试验工程")
            started = datetime.fromisoformat(info["since"])
            self.assertIsNotNone(started.utcoffset())
            self.assertEqual(str(caught.exception), f"《试验工程》正在被另一个脚本写入（写字幕.py，进程 {child.pid}，"
                             f"{started:%H:%M} 开始）。等它写完再试。")

    def test_crash_leaves_metadata_but_immediately_frees_lock(self):
        with self.holder() as child:
            child.kill()
            child.wait(timeout=5)
            self.assertEqual(instance.read_lock_info(self.lock_path)["pid"], child.pid)
            with instance.lock_project(self.root) as lock:
                self.assertEqual(instance.read_lock_info(lock.path)["pid"], os.getpid())
        self.assertFalse(self.lock_path.exists())

    def test_resolved_root_reentry_and_release(self):
        with instance.lock_project(self.root, program="first.py") as lock:
            alias = self.root / ".." / self.root.name
            if os.name == "nt":
                alias = Path(str(alias).swapcase())
            self.assertIs(instance.lock_project(alias, program="second.py"), lock)
            self.assertEqual(instance.read_lock_info(lock.path)["program"], "first.py")
        self.assertTrue(lock.released)
        self.assertFalse(self.lock_path.exists())
        with instance.lock_project(self.root) as new_lock:
            lock.release()
            self.assertFalse(new_lock.released)

    def test_plain_call_keeps_lock_after_copy_and_discarding_return_value(self):
        with patch.object(instance, "duosub_running", return_value=False):
            instance.require_project_closed(self.root)
        self.addCleanup(lambda: instance.lock_project(self.root).release())
        gc.collect()
        shutil.copytree(self.root, self.scratch / "持锁进程内复制")
        env = self.child_env()
        env.pop(_LOCK_ENV, None)
        child = self.run_child("-c", "from subkit.core.instance import lock_project; "
                               "import sys; lock_project(sys.argv[1])", str(self.root), env=env)
        self.assertNotEqual(child.returncode, 0)
        self.assertIn("ProjectBusy", child.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_release_with_another_open_handle_leaves_lock_reusable(self):
        with instance.lock_project(self.root) as lock, lock.path.open("rb"):
            lock.release()
            self.assertTrue(lock.released)
            self.assertTrue(self.lock_path.exists())
            with instance.lock_project(self.root) as next_lock:
                self.assertFalse(next_lock.released)
        with instance.lock_project(self.root):
            pass
        self.assertFalse(self.lock_path.exists())

    def test_copy_is_independently_lockable(self):
        with self.holder():
            copy = self.scratch / "工程副本"
            shutil.copytree(self.root, copy)
            self.assertEqual((copy / "cache" / "duosub.lock").read_bytes(), self.lock_path.read_bytes())
            self.assertLess(self.lock_path.stat().st_size, 1024)
            with instance.lock_project(copy):
                with self.assertRaises(instance.ProjectBusy):
                    instance.lock_project(self.root)

    def test_unreadable_holder(self):
        with self.holder(corrupt=True):
            self.assertIsNone(instance.read_lock_info(self.lock_path))
            with self.assertRaises(instance.ProjectBusy) as caught:
                instance.lock_project(self.root)
            self.assertIsNone(caught.exception.holder)
            self.assertEqual(str(caught.exception), "《试验工程》正被别的程序占用，无法确认是谁。")

    def test_uncreatable_lock_is_project_unknown(self):
        self.lock_path.parent.write_bytes(b"user data")
        with self.assertRaises(instance.ProjectUnknown) as caught:
            instance.lock_project(self.root)
        self.assertTrue(str(caught.exception).startswith("无法确认《试验工程》有没有在 DuoSub 里打开："))
        self.assertIsInstance(caught.exception.__cause__, OSError)
        self.assertEqual(self.lock_path.parent.read_bytes(), b"user data")

    def test_hard_linked_lock_file_is_refused_with_readable_reason(self):
        user_file = self.scratch / "用户文件.txt"
        user_file.write_bytes(b"user data")
        self.lock_path.parent.mkdir()
        os.link(user_file, self.lock_path)
        with self.assertRaises(instance.ProjectUnknown) as caught:
            instance.require_project_closed(self.root, episodes=())
        self.assertEqual(str(caught.exception),
                         f"无法确认《试验工程》有没有在 DuoSub 里打开：锁文件 {self.root.resolve() / 'cache' / 'duosub.lock'} "
                         "有多个硬链接，可能被其他程序占用，几秒后重试")
        cause = caught.exception.__cause__
        self.assertIsInstance(cause, OSError)
        self.assertEqual(cause.errno, errno.EINVAL)
        self.assertEqual(user_file.read_bytes(), b"user data")
        self.assertIsNone(instance.held_project_lock(self.root))
        self.lock_path.unlink()
        with patch.object(instance, "duosub_running", return_value=False), \
                instance.require_project_closed(self.root, episodes=()):
            self.assertEqual(user_file.read_bytes(), b"user data")

    def test_missing_project_file_and_name_fallback(self):
        root = self.scratch / "文件夹名"
        root.mkdir()
        with self.assertRaises(ValueError) as caught:
            instance.lock_project(root)
        self.assertEqual(str(caught.exception), f"{root.resolve()} 不是双语字幕工坊工程")
        self.assertFalse((root / "cache").exists())
        (root / PROJECT_FILE).write_text("{}", encoding="utf-8")
        with instance.lock_project(root) as lock:
            self.assertEqual(lock.name, "文件夹名")

    @unittest.skipUnless(os.name == "nt", "Windows named pipe")
    def test_legacy_duosub_refusal_releases_lock(self):
        for marker_state in (False, None):
            with self.subTest(marker_state=marker_state), \
                    patch.object(instance, "duosub_running", return_value=True), \
                    patch.object(instance, "duosub_marker_running", return_value=marker_state):
                with self.assertRaises(instance.ProjectUnknown) as caught:
                    instance.require_project_closed(self.root)
                self.assertEqual(str(caught.exception), "无法确认《试验工程》有没有在 DuoSub 里打开："
                                 "运行中的 DuoSub 是旧版，不会标出打开的工程。重启 DuoSub 后再写入。")
                self.assertFalse(self.lock_path.exists())

    @unittest.skipUnless(os.name == "nt", "Windows named pipe")
    def test_unknown_pipe_refusal_releases_lock(self):
        with patch.object(instance, "duosub_running", return_value=None), \
                patch.object(instance, "duosub_marker_running") as marker:
            with self.assertRaises(instance.ProjectUnknown) as caught:
                instance.require_project_closed(self.root)
            marker.assert_not_called()
        self.assertEqual(str(caught.exception), "无法确认《试验工程》有没有在 DuoSub 里打开："
                         "查不到 DuoSub 是否在运行。")
        self.assertFalse(self.lock_path.exists())

    def test_marker_uses_separate_pipe_name(self):
        with patch.object(instance.getpass, "getuser", return_value="test-user"):
            self.assertEqual(instance.marker_name(), "DuoSub-test-user-projects")
            with patch.object(instance.sys, "platform", "win32"), \
                    patch.object(instance, "_pipe_running", return_value=True) as probe:
                self.assertTrue(instance.duosub_marker_running())
                probe.assert_called_once_with("DuoSub-test-user-projects")
            with patch.object(instance.sys, "platform", "linux"):
                self.assertIsNone(instance.duosub_marker_running())

    def test_only_newer_and_different_autosaves_are_pending(self):
        root = self.make_project("恢复工程", ("E05", "E01", "E02", "E03", "E04"))
        self.autosave(root, "E05")
        self.autosave(root, "E01")
        self.autosave(root, "E02", text='{\n  "saved": 1\n}')
        self.autosave(root, "E03", delta=-3)
        self.autosave(root, "E04", delta=0)
        self.assertEqual(instance.pending_autosaves(root), ["E05", "E01"])
        self.assertEqual(instance.pending_autosaves(root, iter(["E01", "E02"])), ["E01"])
        self.assertEqual(instance.pending_autosaves(root, ()), [])

    def test_autosave_refusal_releases_lock_and_preserves_files(self):
        autosave = self.autosave(self.root)
        saved = autosave.parent.parent / DOCUMENT_FILE
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in (autosave, saved)]
        with patch.object(instance, "duosub_running", return_value=False):
            with self.assertRaises(instance.ProjectUnknown) as caught:
                instance.require_project_closed(self.root)
            self.assertEqual(str(caught.exception), "《试验工程》S01E01 有 DuoSub 没正常关闭时留下的自动保存，"
                             "还没恢复或丢弃。先在 DuoSub 里打开这一集，选「恢复」或「丢弃」，再写入。")
            self.assertFalse(self.lock_path.exists())
            with instance.require_project_closed(self.root, episodes=()) as lock:
                self.assertFalse(lock.released)
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in (autosave, saved)], before)


class PublicationLockTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory(dir=os.environ.get("TEMP")))).resolve()
        self.path = self.out / ".duosub-delivery-lock"
        self.legacy = self.out / ".duosub-delivery.lock"

    def test_empty_legacy_directory_removed_and_lock_released_on_error(self):
        self.legacy.mkdir()
        with self.assertRaisesRegex(RuntimeError, "模拟发布失败"):
            with delivery._publication_lock(self.out):
                self.assertFalse(self.legacy.exists())
                self.assertEqual(instance.read_lock_info(self.path)["pid"], os.getpid())
                raise RuntimeError("模拟发布失败")
        self.assertFalse(self.path.exists())

    def test_busy_reports_holder_and_preserves_nonempty_legacy_directory(self):
        self.legacy.mkdir()
        note = self.legacy / "保留.txt"
        note.write_text("仍有内容", encoding="utf-8")
        with instance.FileLock(self.path, kind="script", program="发布.py"):
            with self.assertRaises(ValueError) as caught:
                with delivery._publication_lock(self.out):
                    self.fail("Concurrent publisher entered the output folder")
            self.assertEqual(str(caught.exception),
                             f"有另一个导出正在写入这个文件夹（发布.py，进程 {os.getpid()}）。")
            self.path.write_bytes(b"{")
            with self.assertRaisesRegex(ValueError, "^有另一个导出正在写入这个文件夹。$"):
                with delivery._publication_lock(self.out):
                    self.fail("Concurrent publisher entered the output folder")
        with delivery._publication_lock(self.out):
            self.assertEqual(note.read_text(encoding="utf-8"), "仍有内容")
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
