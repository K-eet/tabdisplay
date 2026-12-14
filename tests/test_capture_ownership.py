"""Record ownership across capture replacement and same-capture reconnect."""
from pathlib import Path
import struct
import sys
import threading
import unittest
from tempfile import TemporaryFile
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import tabdisplayd as td  # noqa: E402


class CaptureOwnershipTest(unittest.TestCase):
    def setUp(self):
        args = td.build_parser().parse_args(["--no-input"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), \
                patch.object(td, "Scrubber"):
            self.daemon = td.Daemon(args)
        self.daemon._load_sprite = Mock(return_value=None)

    def reconnect(self, size, after_connect):
        def read(conn):
            if conn.settimeout.call_count == 1:
                return "H", b"TABD" + struct.pack("<HIIII", td.VERSION, *size, 244, 3)
            after_connect(conn)
            raise ConnectionError

        with patch.object(td, "read_msg", side_effect=read), \
                patch.object(td.Capture, "start"), patch.object(td.threading, "Timer"):
            self.daemon.handle_client(Mock())

    def test_paused_retired_pump_cannot_send_to_different_size_client(self):
        daemon = self.daemon
        paused, resume = threading.Event(), threading.Event()

        def dispatch(*record, **kwargs):
            if record[1][:1] == b"V":
                paused.set()
                resume.wait()
            daemon.on_record(*record, **kwargs)

        retired = td.Capture(daemon.bus, daemon.args, 1280, 800, daemon.layout,
                             dispatch, daemon.on_capture_exit, codec="h264")
        keyframe = td.pack_msg("V", struct.pack("<QIBQ", 0, 0, 1, 0))
        stdout = TemporaryFile(buffering=0)
        self.addCleanup(stdout.close)
        stdout.write(td.pack_msg("E", b"2:x264") + keyframe)
        stdout.seek(0)
        retired.proc = Mock(stdout=stdout)
        daemon.capture, daemon.client = retired, Mock()
        pump = threading.Thread(target=retired._pump, daemon=True)
        pump.start()
        self.addCleanup(pump.join, 3)
        self.addCleanup(resume.set)
        self.assertTrue(paused.wait(2))

        def check_replacement(conn):
            self.assertIsNot(daemon.capture, retired)
            self.assertTrue(retired.stopped)
            resume.set()
            pump.join(3)
            self.assertFalse(pump.is_alive())
            self.assertEqual(conn.sendall.call_count, 1)  # only configuration
            self.assertFalse(daemon.client_synced)
            self.assertEqual((daemon.sent, daemon.acked), (0, 0))
            self.assertEqual(daemon.stats.frames, 0)

        self.reconnect((1920, 1080), check_replacement)

    def test_same_capture_reconnect_requests_and_accepts_a_keyframe(self):
        daemon = self.daemon
        source = Mock(size=(1280, 800), codec="h264")
        daemon.capture, daemon.client = source, Mock()
        body = struct.pack("<QIB", 0, 0, 1)
        record = td.pack_msg("V", body)

        def check_replacement(conn):
            source.command.assert_called_once_with("idr")
            source.stop.assert_not_called()
            deadline = daemon.keyframe_timer
            self.assertIsNotNone(deadline)

            def send_keyframe(data):
                self.assertEqual(data, record)
                self.assertFalse(daemon.client_synced, "must wait for the write to finish")
                self.assertIs(daemon.keyframe_timer, deadline)

            conn.sendall.side_effect = send_keyframe
            daemon.on_record(source, record[:5], body)
            conn.sendall.assert_called_with(record)
            self.assertTrue(daemon.client_synced)
            self.assertIsNone(daemon.keyframe_timer)
            daemon._keyframe_expired(source, conn)
            source.stop.assert_not_called()
            self.assertEqual(daemon.sent, 1)

        self.reconnect(source.size, check_replacement)
