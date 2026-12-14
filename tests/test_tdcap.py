"""Capture helper checks that do not need a live PipeWire node or VAAPI."""
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PKGS = ("libpipewire-0.3", "libavcodec", "libavfilter", "libavutil", "libdrm")


class CaptureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("cc") or not shutil.which("pkg-config"):
            raise unittest.SkipTest("C compiler and pkg-config required")
        if subprocess.run(["pkg-config", "--exists", *PKGS]).returncode:
            raise unittest.SkipTest("PipeWire, FFmpeg and DRM dev packages required")
        flags = shlex.split(subprocess.check_output(
            ["pkg-config", "--cflags", "--libs", *PKGS], text=True))
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.capture = Path(work.name) / "tdcap"
        cls.checks = Path(work.name) / "checks"
        cls.shutdown = Path(work.name) / "shutdown"
        cls.x264 = Path(work.name) / "x264"
        cls.missing_device = Path(work.name) / "missing-device"
        for src, out in ((ROOT / "host/tdcap.c", cls.capture),
                         (ROOT / "tests/tdcap_checks.c", cls.checks),
                         (ROOT / "tests/tdcap_shutdown.c", cls.shutdown),
                         (ROOT / "tests/tdcap_x264.c", cls.x264)):
            subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-o", out, src,
                            *flags, "-pthread"], check=True)

    def test_invalid_options_are_rejected_before_pipewire(self):
        for flag, value in (("fps", "0"), ("fps", "60junk"), ("fps", "-1"),
                            ("fps", "1000001"), ("rc", "unknown"),
                            ("codec", "unknown"), ("encoder", "unknown")):
            with self.subTest(flag=flag, value=value):
                result = subprocess.run(
                    [self.capture, "--node", "1", "--size", "1280x800",
                     "--" + flag, value], capture_output=True, text=True,
                    timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn("bad --" + flag, result.stderr)

    def test_cursor_bounds_video_layout_and_shutdown_wakeup(self):
        subprocess.run([self.checks], check=True, timeout=5)

    def test_stdin_eof_joins_encoder_before_releasing_device(self):
        for state in ("negotiated", "never-negotiated"):
            with self.subTest(state=state):
                result = subprocess.run(
                    [self.shutdown, state], input=b"", capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"using x264 encoder", result.stderr)
                self.assertNotIn(b"VAAPI unavailable", result.stderr)

    def test_auto_falls_back_to_x264_and_encodes_decodable_frames(self):
        result = subprocess.run([self.x264, self.missing_device],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("VAAPI unavailable", result.stderr)
        self.assertIn("using x264 encoder", result.stderr)

    def test_vaapi_only_requests_do_not_fall_back(self):
        for args in (["--encoder", "vaapi"], ["--codec", "hevc"]):
            with self.subTest(args=args):
                result = subprocess.run(
                    [self.capture, "--node", "1", "--size", "1280x800",
                     "--device", self.missing_device, *args],
                    capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn("VAAPI unavailable", result.stderr)
                self.assertNotIn("trying x264", result.stderr)

    def test_x264_rejects_hevc(self):
        result = subprocess.run(
            [self.capture, "--node", "1", "--size", "1280x800",
             "--encoder", "x264", "--codec", "hevc"],
            capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("x264 requires --codec h264", result.stderr)
