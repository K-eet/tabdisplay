"""Host wire-limit checks independent of Mutter and the encoder."""
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import tabdisplayd as td  # noqa: E402


class WireLimitTest(unittest.TestCase):
    def test_oversized_encoder_record_disconnects_instead_of_breaking_gop(self):
        daemon = td.Daemon.__new__(td.Daemon)
        daemon.lock = threading.RLock()
        daemon.client = object()
        daemon.drop_client = Mock()
        daemon.send = Mock()
        daemon.on_record(b"V", bytes(td.MAX_MSG + 1))
        daemon.drop_client.assert_called_once_with(
            daemon.client, "encoder record exceeds the wire limit")
        daemon.send.assert_not_called()
