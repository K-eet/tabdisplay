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
        args = td.build_parser().parse_args([])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), \
                patch.object(td, "Scrubber"):
            daemon = td.Daemon(args, record_limit=td.MAX_MSG)
        active, retired = object(), object()
        daemon.capture, daemon.client = active, Mock()
        body = bytes((8 << 20) + 1)
        head = b"V" + struct.pack("<I", len(body))

        daemon.on_record(retired, head, body)
        daemon.client.shutdown.assert_not_called()
        daemon.client.sendall.assert_not_called()
        daemon.on_record(active, head, body)
        daemon.client.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        daemon.client.sendall.assert_not_called()
        self.assertEqual(daemon.sent, 0)
        self.assertFalse(daemon.client_synced)
