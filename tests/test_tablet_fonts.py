"""Tablet font resolution: local files first, offline network roots skipped quickly and remembered."""
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from subkit.remote.fonts import FontCache, FontResolver


class FontResolverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def font(self, name, size):
        path = self.root / name
        path.write_bytes(b"x" * size)
        return path

    def test_local_file_wins_over_smaller_network_file_without_probing(self):
        local, remote = self.font("local.otf", 50), self.font("remote.otf", 5)
        probes = []
        resolver = FontResolver(remote=lambda p: Path(p) == remote)
        with patch.object(resolver, "reachable", side_effect=lambda p: probes.append(p) or True):
            self.assertEqual(resolver.resolve_one([remote, local]), local)
        self.assertEqual(probes, [])

    def test_smallest_local_file_and_missing_family(self):
        small, large = self.font("small.otf", 3), self.font("large.ttc", 30)
        resolver = FontResolver(remote=lambda p: False)
        result = resolver.resolve(["Family", "Gone"], {"family": [large]},
                                  lambda family: [str(small)] if family == "Family" else [str(self.root / "gone.otf")])
        self.assertEqual(result, {"Family": small, "Gone": None})

    def test_unanswered_network_root_times_out_once_then_is_skipped(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        now = [100.0]
        resolver = FontResolver(probe_timeout=0.05, retry_s=60, clock=lambda: now[0], remote=lambda p: True)
        calls = []
        with patch("subkit.remote.fonts.os.path.isdir", side_effect=lambda root: calls.append(root) or gate.wait(10)):
            started = time.monotonic()
            self.assertIsNone(resolver.resolve_one(["Z:/share/a.otf", "Z:/share/b.otf"]))
            self.assertLess(time.monotonic() - started, 1)
            self.assertEqual(len(calls), 1)               # both candidates share the root: one probe
            now[0] += 59
            self.assertFalse(resolver.reachable("Z:/share/c.otf"))
            self.assertEqual(len(calls), 1)
            now[0] += 2
            resolver.reachable("Z:/share/c.otf")          # retried after the quiet period
            self.assertEqual(len(calls), 2)

    def test_reachable_network_file_is_used_when_no_local_copy(self):
        remote = self.font("remote.otf", 5)
        resolver = FontResolver(remote=lambda p: True)
        self.assertEqual(resolver.resolve_one([remote]), remote)


class FontCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.share = Path(self.tmp.name) / "share"
        self.share.mkdir()
        self.cache = FontCache(Path(self.tmp.name) / "project" / "cache" / "tablet" / "fonts")
        self.online = True
        self.resolver = FontResolver(remote=lambda p: str(p).startswith(str(self.share)))
        self.resolver.reachable = lambda p: self.online

    def resolve(self, family="Heavy", files=()):
        return self.resolver.resolve([family], {}, lambda f: [str(p) for p in files], self.cache)[family]

    def test_network_font_is_copied_then_used_while_drive_is_offline(self):
        source = self.share / "Heavy.OTF"
        source.write_bytes(b"heavy font v1")
        copy = self.resolve(files=[source])
        self.assertEqual(copy.parent, self.cache.root)
        self.assertEqual(copy.read_bytes(), b"heavy font v1")
        self.assertEqual(copy.suffix, ".otf")
        self.online = False
        self.assertEqual(self.resolve(files=[source]), copy)
        self.assertEqual(self.resolve("heavy"), copy)               # family names match case-insensitively
        self.assertIsNone(self.resolve("Other"))

    def test_changed_source_is_copied_again_and_old_copy_removed(self):
        source = self.share / "Heavy.otf"
        source.write_bytes(b"v1")
        first = self.resolve(files=[source])
        self.assertEqual(self.resolve(files=[source]), first)         # unchanged: no new copy
        source.write_bytes(b"version 2")
        second = self.resolve(files=[source])
        self.assertNotEqual(second, first)
        self.assertEqual(second.read_bytes(), b"version 2")
        self.assertFalse(first.exists())
        self.assertEqual(sorted(p.name for p in self.cache.root.iterdir()), sorted([second.name, "index.json"]))

    def test_local_fonts_are_not_copied(self):
        local = Path(self.tmp.name) / "local.otf"
        local.write_bytes(b"local")
        self.assertEqual(self.resolve(files=[local]), local)
        self.assertFalse(self.cache.root.exists())

    def test_failed_copy_keeps_network_file_and_leaves_no_partial(self):
        source = self.share / "Heavy.otf"
        source.write_bytes(b"font")
        with patch("subkit.remote.fonts.os.replace", side_effect=OSError("disk full")):
            self.assertEqual(self.resolve(files=[source]), source)
        self.assertEqual(list(self.cache.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
