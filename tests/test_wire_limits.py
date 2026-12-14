"""Host wire-limit checks independent of Mutter and the encoder."""
from pathlib import Path
import socket
import struct
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import tabdisplayd as td  # noqa: E402


class WireLimitTest(unittest.TestCase):
    def new_daemon(self):
        args = td.build_parser().parse_args(["--no-input"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), \
                patch.object(td, "Scrubber"):
            daemon = td.Daemon(args, record_limit=td.MAX_MSG)
        daemon._load_sprite = Mock(return_value=None)
        return daemon

    def test_accepts_exact_wire_limit(self):
        payload = bytes(8 << 20)
        conn = Mock()
        conn.recv.side_effect = [b"V" + struct.pack("<I", len(payload)), payload]
        self.assertEqual(td.read_msg(conn), ("V", payload))

    def test_oversized_length_is_rejected_before_reading_it(self):
        conn = Mock()
        conn.recv.side_effect = [b"V" + struct.pack("<I", (8 << 20) + 1),
                                 AssertionError("attempted to read oversized body")]
        with self.assertRaisesRegex(ConnectionError, "oversized message"):
            td.read_msg(conn)
        conn.recv.assert_called_once_with(5)

    def test_only_active_oversized_encoder_record_shuts_down_connection(self):
        daemon = self.new_daemon()
        active, retired = object(), object()
        daemon.capture, daemon.client = active, Mock()
        body = struct.pack("<QIB", 0, 0, 1) + bytes((8 << 20) + 1 - 13)
        head = b"V" + struct.pack("<I", len(body))

        daemon.on_record(retired, head, body)
        daemon.client.shutdown.assert_not_called()
        daemon.client.sendall.assert_not_called()
        daemon.on_record(active, head, body)
        daemon.client.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        daemon.client.sendall.assert_not_called()
        self.assertEqual(daemon.sent, 0)
        self.assertFalse(daemon.client_synced)

    def test_same_size_reconnect_discards_oversized_p_frame_until_synced(self):
        daemon = self.new_daemon()
        source = Mock(size=(1280, 800), codec="h264")
        daemon.capture, daemon.client = source, Mock()
        daemon.client_synced = True  # the previous connection was decoding
        body = bytes((8 << 20) + 1)
        head = b"V" + struct.pack("<I", len(body))
        keyframe = td.pack_msg("V", struct.pack("<QIB", 0, 0, 1))
        hello = b"TABD" + struct.pack("<HIIII", td.VERSION, *source.size, 244, 3)
        replacement = Mock()

        def read(conn):
            if conn.settimeout.call_count == 1:
                return "H", hello
            self.assertIs(daemon.capture, source)
            source.command.assert_called_once_with("idr")
            daemon.on_record(source, head, body)
            conn.shutdown.assert_not_called()
            self.assertEqual(conn.sendall.call_count, 1)  # only configuration
            self.assertFalse(daemon.client_synced)
            self.assertEqual((daemon.sent, daemon.acked, daemon.stats.frames), (0, 0, 0))

            daemon.on_record(source, keyframe[:5], keyframe[5:])
            conn.sendall.assert_called_with(keyframe)
            self.assertTrue(daemon.client_synced)
            daemon.on_record(source, head, body)
            conn.shutdown.assert_called_once_with(socket.SHUT_RDWR)
            self.assertEqual(conn.sendall.call_count, 2)
            self.assertEqual((daemon.sent, daemon.acked, daemon.stats.frames), (1, 0, 1))
            raise ConnectionError

        with patch.object(td, "read_msg", side_effect=read), \
                patch.object(td.threading, "Timer"):
            daemon.handle_client(replacement)
