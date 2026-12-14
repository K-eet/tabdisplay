"""Capture helper checks that do not need a live PipeWire node or VAAPI."""
import fcntl
import os
import runpy
from pathlib import Path
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from io import BytesIO, StringIO
from unittest.mock import patch

from host import capturepipe


ROOT = Path(__file__).resolve().parents[1]
PKGS = ("libpipewire-0.3", "libavcodec", "libavfilter", "libavutil", "libdrm")


class ReadCaptureTest(unittest.TestCase):
    def test_readcap_uses_shared_video_layout_for_dump_and_keyframe_length(self):
        layout = struct.Struct("<QIBQ4x")
        payload = b"annex-b"
        body = layout.pack(1, 2, 1, 3) + payload
        records = struct.pack("<cI", b"V", len(body)) + body
        with tempfile.TemporaryDirectory() as root:
            dump = Path(root) / "capture.h264"
            stdout = StringIO()
            with dump.open("wb") as handle, \
                    patch("builtins.open", return_value=handle) as open_dump, \
                    patch.dict(sys.modules, {"capturepipe": capturepipe}), \
                    patch.object(capturepipe, "VIDEO_HEADER", layout), \
                    patch.object(capturepipe, "read_capture_backend"), \
                    patch.object(sys, "argv", ["readcap.py", str(dump)]), \
                    patch.object(sys, "path", sys.path.copy()), \
                    patch.object(sys, "stdin", type("Input", (), {"buffer": BytesIO(records)})()), \
                    patch.object(sys, "stdout", stdout):
                runpy.run_path(str(ROOT / "bench/readcap.py"))
            open_dump.assert_called_once_with(str(dump), "wb")
            self.assertEqual(dump.read_bytes(), payload)
            self.assertEqual(stdout.getvalue(), "keyframe 7 B\n")

    def test_readcap_reports_truncated_media_instead_of_success(self):
        preamble = b"E\x06\x00\x00\x00" b"2:x264"
        for media, error in ((b"V", b"truncated tdcap record header"),
                             (struct.pack("<cI", b"P", 9) + b"\0", b"truncated tdcap record body"),
                             (struct.pack("<cI", b"V", 1) + b"\0", b"short tdcap video record")):
            with self.subTest(media=media):
                reader = subprocess.run([sys.executable, ROOT / "bench/readcap.py"],
                                        input=preamble + media, capture_output=True, timeout=3)
                self.assertEqual(reader.returncode, 1)
                self.assertEqual(reader.stderr.strip(), error)

    def test_readcap_times_out_before_opening_dump_on_silent_or_partial_handshake(self):
        preamble = b"E\x06\x00\x00\x00" b"2:x264"
        script = ("import runpy, sys; from pathlib import Path; "
                  "sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[1] / 'host')); "
                  "import capturepipe; capturepipe.HANDSHAKE_TIMEOUT_S = 0.25; "
                  "sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name='__main__')")
        for prefix in (b"", preamble[:2], preamble[:-1]):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as root:
                dump = Path(root) / "dump.h264"
                with subprocess.Popen(
                    [sys.executable, "-c", script, ROOT / "bench/readcap.py", dump],
                    stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                ) as reader:
                    try:
                        reader.stdin.write(prefix)
                        reader.stdin.flush()
                        self.assertEqual(reader.wait(timeout=3), 1)
                        self.assertIn(b"timed out waiting for tdcap capture pipe version 2 handshake",
                                      reader.stderr.read())
                        self.assertFalse(dump.exists())
                    finally:
                        if reader.returncode is None:
                            reader.kill()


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
        cls.stream = Path(work.name) / "stream"
        cls.missing_device = Path(work.name) / "missing-device"
        for src, out in ((ROOT / "host/tdcap.c", cls.capture),
                         (ROOT / "tests/tdcap_checks.c", cls.checks),
                         (ROOT / "tests/tdcap_stream.c", cls.stream)):
            subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-o", out, src,
                            *flags, "-pthread"], check=True)

    def test_invalid_options_are_rejected_before_pipewire(self):
        for flag, value in (("fps", "0"), ("fps", "60junk"), ("fps", "-1"),
                            ("fps", "1000001"), ("rc", "unknown"),
                            ("codec", "unknown"), ("encoder", "unknown")):
            with self.subTest(flag=flag, value=value):
                result = subprocess.run(
                    [self.capture, "--pipe-version", "2", "--node", "1", "--size", "1280x800",
                     "--" + flag, value], capture_output=True, text=True,
                    timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn("bad --" + flag, result.stderr)

    def test_requires_explicit_supported_pipe_version_before_starting_capture(self):
        for flags in ([], ["--pipe-version", "1"], ["--pipe-version", "3"]):
            with self.subTest(flags=flags):
                result = subprocess.run(
                    [self.capture, "--node", "1", "--size", "1280x800", "--encoder", "x264", *flags],
                    capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"incompatible capture pipe: expected --pipe-version 2", result.stderr)
                self.assertNotIn(b"using x264 encoder", result.stderr)

    def test_cursor_bounds_video_layout_and_shutdown_wakeup(self):
        subprocess.run([self.checks], check=True, timeout=5)

    def test_stdin_eof_joins_encoder_before_releasing_device(self):
        for state in ("negotiated", "never-negotiated"):
            with self.subTest(state=state):
                result = subprocess.run(
                    [self.stream, state], input=b"", capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"using x264 encoder", result.stderr)
                self.assertNotIn(b"VAAPI unavailable", result.stderr)

    def test_auto_falls_back_to_x264_and_encodes_decodable_frames(self):
        result = subprocess.run([self.stream, "stream", self.missing_device],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("VAAPI unavailable", result.stderr)
        self.assertIn("using x264 encoder", result.stderr)

    def test_stdin_eof_exits_even_when_stdout_is_full_before_capture(self):
        read_fd, write_fd = os.pipe()
        try:
            size = fcntl.fcntl(write_fd, fcntl.F_GETPIPE_SZ)
            self.assertEqual(os.write(write_fd, bytes(size)), size)
            result = subprocess.run([self.stream, "never-negotiated"], input=b"",
                                    stdout=write_fd, stderr=subprocess.PIPE, timeout=3)
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            os.close(write_fd)
            os.close(read_fd)

    def test_vaapi_only_requests_do_not_fall_back(self):
        for args in (["--encoder", "vaapi"], ["--codec", "hevc"]):
            with self.subTest(args=args):
                result = subprocess.run(
                    [self.capture, "--pipe-version", "2", "--node", "1", "--size", "1280x800",
                     "--device", self.missing_device, *args],
                    capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn("VAAPI unavailable", result.stderr)
                self.assertNotIn("trying x264", result.stderr)

    def test_x264_rejects_hevc(self):
        result = subprocess.run(
            [self.capture, "--pipe-version", "2", "--node", "1", "--size", "1280x800",
             "--encoder", "x264", "--codec", "hevc"],
            capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("x264 requires --codec h264", result.stderr)

    def test_x264_rejects_odd_dimensions_after_encoder_selection(self):
        for mode in ("auto", "x264"):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [self.capture, "--pipe-version", "2", "--node", "1", "--size", "129x128",
                     "--device", self.missing_device, "--encoder", mode],
                    capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn("x264 requires even dimensions", result.stderr)
                self.assertNotIn("x264 unavailable", result.stderr)
                self.assertEqual("trying x264" in result.stderr, mode == "auto")

    def test_x264_option_failures_name_the_option(self):
        for mode, message in (
                ("option-oom", "cannot set encoder option 'preset'"),
                ("option-unknown", "unrecognized x264 encoder option 'unknown-preset'")):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [self.stream, mode], capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(message, result.stderr)
