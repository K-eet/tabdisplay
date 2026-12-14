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
        for src, out in ((ROOT / "host/tdcap.c", cls.capture),
                         (ROOT / "tests/tdcap_checks.c", cls.checks),
                         (ROOT / "tests/tdcap_shutdown.c", cls.shutdown)):
            subprocess.run(["cc", "-Wall", "-Wextra", "-o", out, src,
                            *flags, "-pthread"], check=True)

    def test_invalid_options_are_rejected_before_pipewire(self):
        for flag, value in (("fps", "0"), ("fps", "60junk"), ("fps", "-1"),
                            ("fps", "1000001"), ("rc", "unknown"),
                            ("codec", "unknown")):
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
                subprocess.run([self.shutdown, state], input=b"", check=True, timeout=5)
