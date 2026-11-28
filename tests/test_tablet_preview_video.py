"""Real ffmpeg integration checks using only run-local synthetic media."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from subkit import proc
from subkit.remote import preview_video as pv


class TabletPreviewVideo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="tablet-preview-tests-"))
        cls.source = cls.root / "ten-bit.mkv"
        proc.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                  "testsrc2=size=320x180:rate=24:duration=2", "-f", "lavfi", "-i",
                  "sine=frequency=440:duration=2", "-f", "lavfi", "-i",
                  "sine=frequency=880:duration=2", "-map", "0:v", "-map", "1:a", "-map", "2:a",
                  "-c:v", "libx264", "-pix_fmt", "yuv420p10le", "-c:a", "flac", str(cls.source)],
                 check=True, capture_output=True, timeout=30)
        cls.cpu = pv.generate_preview(cls.source, cls.root / "cpu", "EP01", pv.PreviewVideoOptions(mode="cpu"))

    def test_cpu_formats_scale_and_sidecar(self):
        info = pv._probe(self.cpu.path, proc.KillableRun())
        video, audio = info["streams"]
        self.assertEqual((video["codec_name"], video["pix_fmt"], video["profile"]),
                         ("h264", "yuv420p", "High"))
        self.assertLessEqual(video["level"], 41)
        self.assertEqual((video["width"], video["height"]), (320, 180))
        self.assertEqual((audio["codec_name"], audio["profile"], audio["channels"]), ("aac", "LC", 2))
        self.assertIn("mp4", info["format"]["format_name"])
        self.assertTrue(self.cpu.verification.ok)
        self.assertEqual(self.cpu.verification.checked_points, 20)
        self.assertLessEqual(self.cpu.verification.max_error_ms, 0.001)
        self.assertEqual(self.cpu.frame_count, 48)
        self.assertGreater(self.cpu.estimated_size, 0)
        self.assertEqual(self.cpu.actual_size, self.cpu.path.stat().st_size)
        data = json.loads(self.cpu.sidecar.read_text(encoding="utf-8"))
        self.assertEqual(data["options"]["mode"], "cpu")
        self.assertEqual(data["encoder"], "libx264")
        raw = self.cpu.path.read_bytes()
        self.assertLess(raw.index(b"moov"), raw.index(b"mdat"))

    def test_staleness(self):
        options = pv.PreviewVideoOptions(mode="cpu")
        self.assertFalse(pv.is_stale(self.cpu.sidecar, self.source, options))
        self.assertTrue(pv.is_stale(self.cpu.sidecar, self.source, replace(options, size="720p")))
        self.assertTrue(pv.is_stale(self.cpu.sidecar, self.source, replace(options, audio_track=2)))
        copy = self.root / "changed.mkv"
        copy.write_bytes(self.source.read_bytes() + b"changed")
        self.assertTrue(pv.is_stale(self.cpu.sidecar, copy, options))
        copy.write_bytes(self.source.read_bytes())
        os.utime(copy, ns=(self.source.stat().st_atime_ns, self.source.stat().st_mtime_ns + 1_000_000))
        self.assertTrue(pv.is_stale(self.cpu.sidecar, copy, options))
        self.assertTrue(pv.is_stale(self.root / "missing.json", self.source, options))

    def test_nonzero_start_vfr_keeps_all_pts(self):
        source = self.root / "offset-vfr.mkv"
        proc.run(["ffmpeg", "-v", "error", "-y", "-copyts", "-i", str(self.source), "-map", "0:v:0",
                  "-map", "0:a:0", "-vf", "select='not(eq(mod(n,5),1))',setpts=PTS+5/TB",
                  "-af", "asetpts=PTS+5/TB", "-fps_mode", "passthrough", "-c:v", "libx264",
                  "-pix_fmt", "yuv420p10le", "-c:a", "flac", str(source)], check=True, timeout=30)
        result = pv.generate_preview(source, self.root / "vfr", "EP02", pv.PreviewVideoOptions(mode="cpu"))
        before = pv._frame_times(source, 5, proc.KillableRun())
        after = pv._frame_times(result.path, 5, proc.KillableRun())
        self.assertGreaterEqual(before[0], 5)
        self.assertEqual(before, after)
        self.assertGreater(len({round(b-a, 3) for a, b in zip(before, before[1:])}), 1)

    def test_audio_track_and_progress(self):
        values = []
        result = pv.generate_preview(self.source, self.root / "audio", "EP03",
                                     pv.PreviewVideoOptions(mode="cpu", audio_track=2), progress=values.append)
        self.assertEqual(values[0], 0)
        self.assertEqual(values[-1], 1)
        self.assertTrue(any(0 < value < 1 for value in values))
        # Decode the selected tone and count positive zero crossings independently.
        import array
        raw = proc.run(["ffmpeg", "-v", "error", "-i", str(result.path), "-map", "0:a:0",
                        "-t", "1", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                       check=True, capture_output=True).stdout
        samples = array.array("h", raw)
        crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
        self.assertAlmostEqual(crossings, 880, delta=15)

    def test_cancel_during_encoding_removes_part(self):
        runner = proc.KillableRun()
        folder = self.root / "cancel"

        def cancel(value):
            if value > 0:
                runner.cancel()

        with self.assertRaises(proc.CancelledError):
            pv.generate_preview(self.source, folder, "EP04", pv.PreviewVideoOptions(mode="cpu"),
                                runner=runner, progress=cancel)
        self.assertEqual(list((folder / "tablet").glob("*.part")), [])
        self.assertFalse((folder / "tablet/EP04.mp4").exists())

    def test_failed_verification_not_published(self):
        failure = pv.AlignmentResult(False, 42, 4, "Injected alignment failure")
        with patch.object(pv, "verify_alignment", return_value=failure), self.assertRaises(pv.AlignmentError):
            pv.generate_preview(self.source, self.root / "bad", "EP05", pv.PreviewVideoOptions(mode="cpu"))
        folder = self.root / "bad/tablet"
        self.assertFalse((folder / "EP05.mp4").exists())
        self.assertEqual(list(folder.glob("*.part")), [])
        self.assertFalse(json.loads((folder / "EP05.json").read_text(encoding="utf-8"))["verification"]["ok"])

    def test_alignment_rejects_offset(self):
        shifted = self.root / "shifted.mp4"
        proc.run(["ffmpeg", "-v", "error", "-y", "-itsoffset", "1", "-i", str(self.cpu.path),
                  "-c", "copy", str(shifted)], check=True, timeout=30)
        result = pv.verify_alignment(self.source, shifted)
        self.assertFalse(result.ok)
        self.assertIn("start_time", result.reason)

    def test_auto_falls_back_when_nvenc_probe_fails(self):
        with patch.object(pv, "nvenc_available", return_value=False):
            result = pv.generate_preview(self.source, self.root / "fallback", "EP06")
        self.assertEqual(result.encoder, "libx264")

    def test_nvenc_when_available(self):
        if not pv.nvenc_available():
            self.skipTest("h264_nvenc not advertised or one-frame hardware probe failed")
        result = pv.generate_preview(self.source, self.root / "nvenc", "EP07", pv.PreviewVideoOptions(mode="nvenc"))
        self.assertEqual(result.encoder, "h264_nvenc")
        self.assertTrue(result.verification.ok)

    def test_invalid_options_and_episode(self):
        for kwargs in ({"mode": "bad"}, {"size": "4k"}, {"audio_track": 0}, {"audio_track": True}):
            with self.assertRaises(ValueError):
                pv.PreviewVideoOptions(**kwargs)
        with self.assertRaises(ValueError):
            pv.generate_preview(self.source, self.root, "../escape")

    def test_720p_downscales_and_core_is_qt_free(self):
        source = self.root / "large.mkv"
        proc.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                  "color=s=1920x1080:r=24:d=0.1", "-c:v", "libx264", str(source)], check=True, timeout=30)
        result = pv.generate_preview(source, self.root / "small", "EP08",
                                     pv.PreviewVideoOptions(mode="cpu", size="720p"))
        video = pv._video(pv._probe(result.path, proc.KillableRun()))
        self.assertEqual((video["width"], video["height"]), (1280, 720))
        proc.run([sys.executable, "-B", "-c",
                  "import sys; import subkit.remote.preview_video; "
                  "assert not any(m.startswith('PySide6') for m in sys.modules)"],
                 check=True, capture_output=True, timeout=30,
                 env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})

    def test_killable_run_streaming_and_callback_error(self):
        lines = []
        result = proc.KillableRun().run([sys.executable, "-B", "-c",
                                        "import sys; print('progress', flush=True); sys.stderr.write('detail')"],
                                       stdout_callback=lines.append, check=True)
        self.assertEqual(result.stdout, b"progress\r\n" if os.name == "nt" else b"progress\n")
        self.assertEqual(result.stderr, b"detail")
        self.assertEqual(lines, [result.stdout])

        def fail(line):
            raise ValueError("callback failed")

        with self.assertRaisesRegex(ValueError, "callback failed"):
            proc.KillableRun().run([sys.executable, "-B", "-c", "print('progress')"], stdout_callback=fail)
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.KillableRun().run([sys.executable, "-B", "-c", "import time; time.sleep(5)"],
                                   stdout_callback=lines.append, timeout=0.05)


if __name__ == "__main__":
    unittest.main()
