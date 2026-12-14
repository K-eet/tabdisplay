"""Tests for host/tabdisplayd.py that need neither a tablet nor mutter."""
import fcntl
import os
import resource
import signal
import socket
import struct
import subprocess
import sys
import threading
import unittest
from contextlib import contextmanager, nullcontext, redirect_stderr
from io import StringIO
from tempfile import TemporaryDirectory, TemporaryFile
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "host"))
import tabdisplayd as td  # noqa: E402
import capturepipe  # noqa: E402


def hello(version=td.VERSION, width=2560, height=1600, dpi=244, codecs=3,
          magic=b"TABD"):
    return magic + struct.pack("<HIIII", version, width, height, dpi, codecs)


class WireTest(unittest.TestCase):
    def test_messages_round_trip_over_a_socket(self):
        a, b = socket.socketpair()
        try:
            a.sendall(td.pack_msg("A", b"\x01\x02") + td.pack_msg("T"))
            self.assertEqual(td.read_msg(b), ("A", b"\x01\x02"))
            self.assertEqual(td.read_msg(b), ("T", b""))
        finally:
            a.close()
            b.close()

    def test_peer_closing_mid_message_is_an_error(self):
        a, b = socket.socketpair()
        try:
            a.sendall(td.pack_msg("A", b"abcdef")[:7])
            a.close()
            with self.assertRaises(ConnectionError):
                td.read_msg(b)
        finally:
            b.close()

    def test_oversized_length_is_rejected_before_reading_it(self):
        a, b = socket.socketpair()
        try:
            a.sendall(b"V" + struct.pack("<I", (64 << 20) + 1))
            a.shutdown(socket.SHUT_WR)
            with self.assertRaises(ConnectionError):
                td.read_msg(b)
        finally:
            a.close()
            b.close()


class HelloTest(unittest.TestCase):
    def test_accepts_a_current_client(self):
        self.assertEqual(td.parse_hello(hello()), (2560, 1600, 244, 3))

    def test_rejects_other_protocols_and_versions(self):
        for bad in (hello(magic=b"HTTP"), hello(version=td.VERSION - 1),
                    hello()[:10], hello()[:-4]):
            with self.assertRaises(ConnectionError):
                td.parse_hello(bad)

    def test_rejects_sizes_no_encoder_would_take(self):
        for w, h in ((0, 0), (64, 64), (8000, 1600)):
            with self.assertRaises(ConnectionError):
                td.parse_hello(hello(width=w, height=h))

    def test_codec_selection_prefers_requested_codec_and_falls_back(self):
        for requested, mask, expected in (
                ("h264", 3, "h264"), ("hevc", 3, "hevc"),
                ("h264", 2, "hevc"), ("hevc", 1, "h264")):
            with self.subTest(requested=requested, mask=mask):
                self.assertEqual(td.select_codec(requested, mask), expected)

    def test_codec_selection_rejects_zero_or_unknown_only_mask(self):
        for mask in (0, 4):
            with self.subTest(mask=mask), self.assertRaisesRegex(
                    ConnectionError, "no common video codec"):
                td.select_codec("h264", mask)


class LayoutKeyTest(unittest.TestCase):
    @staticmethod
    def logical(*connectors):
        return [(0, 0, 1.0, 0, False, [(c, "v", "p", "s")], {})
                for c in connectors]

    def test_key_names_the_real_monitors_in_any_order(self):
        a = td.Layout._key(self.logical("eDP-1", "Meta-0", "DP-3"))
        b = td.Layout._key(self.logical("DP-3", "eDP-1", "Meta-7"))
        self.assertEqual(a, b)
        self.assertEqual(a, "DP-3,eDP-1")

    def test_incomplete_current_modes_are_not_applied(self):
        bus = Mock()
        layout = td.Layout(bus, None, 1.75)
        layout._load = Mock(return_value={})
        monitors = [(("Meta-0", "v", "p", "s"), [], {})]
        self.assertFalse(layout._apply(1, monitors, self.logical("Meta-0")))
        bus.call_sync.assert_not_called()
        self.assertFalse(layout.settled)

    def test_startup_refreshes_virtual_rect_after_applying(self):
        layout = td.Layout(Mock(), None, 1.75)
        layout._load = Mock(return_value={})
        spec = ("Meta-0", "vendor", "product", "new-serial")
        modes = [("mode", 1280, 800, 60, 1.0, [1.0, 2.0], {"is-current": True})]
        monitors = [(spec, modes, {})]
        layout._state = Mock(side_effect=[
            (1, monitors, [(0, 0, 1.0, 0, True, [spec], {})], {}),
            (2, monitors, [(0, 0, 2.0, 0, True, [spec], {})], {}),
        ])
        self.assertTrue(layout.wait_and_apply())
        self.assertEqual(layout.virtual_spec, ["vendor", "product", "new-serial"])
        self.assertEqual(layout.virtual_rect, (0, 0, 640, 400))

    def test_startup_keeps_virtual_identity_if_modes_never_settle(self):
        layout = td.Layout(Mock(), None, 1.75)
        layout._load = Mock(return_value={})
        layout.virtual_spec = ["vendor", "product", "old-serial"]
        spec = ("Meta-0", "vendor", "product", "new-serial")
        layout._state = Mock(return_value=(
            1, [(spec, [], {})], [(0, 0, 1.0, 0, True, [spec], {})], {}))
        with patch.object(td.time, "monotonic", side_effect=[0, 0, 6]), \
                patch.object(td.time, "sleep"):
            self.assertFalse(layout.wait_and_apply())
        self.assertEqual(layout.virtual_spec, ["vendor", "product", "new-serial"])
        self.assertFalse(layout.settled)

    def test_monitor_notification_retries_restore_after_timeout(self):
        bus = Mock()
        layout = td.Layout(bus, None, 1.75)
        saved = {"scale": 2.0, "pos": {"virtual": [120, 60]}}
        layout._load = Mock(return_value={"": saved})
        layout._save = Mock()
        spec = ("Meta-0", "vendor", "product", "serial")
        logical = self.logical("Meta-0")
        incomplete = (1, [(spec, [], {})], logical, {})
        mode = ("mode", 1280, 800, 60, 1.0, [1.0, 2.0], {"is-current": True})
        complete = (2, [(spec, [mode], {})], logical, {})
        layout._state = Mock(side_effect=[incomplete, incomplete, complete, complete])
        with patch.object(td.time, "monotonic", side_effect=[0, 0, 6]), \
                patch.object(td.time, "sleep"), self.assertLogs(td.log, "WARNING") as logs:
            self.assertFalse(layout.wait_and_apply())
        self.assertIn("initial layout is still pending", logs.output[0])
        layout.remember()
        self.assertFalse(layout.settled)
        layout._save.assert_not_called()
        bus.call_sync.assert_not_called()
        layout.remember()
        self.assertTrue(layout.settled)
        self.assertFalse(layout.restore_pending)
        request = bus.call_sync.call_args.args[4].unpack()
        self.assertEqual(request[0], 2)
        self.assertEqual(request[2][0][:3], (120, 60, 2.0))
        layout._save.assert_not_called()

    def test_failed_apply_leaves_restore_pending(self):
        bus = Mock()
        bus.call_sync.side_effect = td.GLib.Error("stale snapshot")
        layout = td.Layout(bus, None, 1.75)
        layout._load = Mock(return_value={})
        spec = ("Meta-0", "vendor", "product", "serial")
        mode = ("mode", 1280, 800, 60, 1.0, [1.0, 2.0], {"is-current": True})
        layout._state = Mock(return_value=(1, [(spec, [mode], {})],
                                          self.logical("Meta-0"), {}))
        with patch.object(td.time, "monotonic", side_effect=[0, 0, 6]), \
                patch.object(td.time, "sleep"), self.assertLogs(td.log, "WARNING"):
            self.assertFalse(layout.wait_and_apply())
        self.assertTrue(layout.restore_pending)
        self.assertFalse(layout.settled)

    def test_deferred_restore_keeps_saved_layout_after_stale_serial(self):
        bus = Mock()
        stale = td.Gio.DBusError.new_for_dbus_error(
            "org.freedesktop.DBus.Error.AccessDenied",
            "The requested configuration is based on stale information")
        bus.call_sync.side_effect = [stale, None]
        with TemporaryDirectory() as work:
            layout = td.Layout(bus, os.path.join(work, "layout.json"), 1.75)
            saved = {"": {"scale": 1.0, "pos": {"virtual": [120, 60]}}}
            layout._save(saved)
            spec = ("Meta-0", "vendor", "product", "serial")
            mode = ("mode", 1280, 800, 60, 1.0, [1.0, 2.0], {"is-current": True})
            logical = self.logical("Meta-0")
            incomplete = (1, [(spec, [], {})], logical, {})
            monitors = [(spec, [mode], {})]
            layout._state = Mock(side_effect=[
                incomplete, (2, monitors, logical, {}),
                (3, monitors, logical, {}), (3, monitors, logical, {}),
            ])
            with patch.object(td.time, "monotonic", side_effect=[0, 0, 6]), \
                    patch.object(td.time, "sleep"), self.assertLogs(td.log, "WARNING"):
                self.assertFalse(layout.wait_and_apply())
            with self.assertLogs(td.log, "WARNING"):
                layout.remember()
            self.assertTrue(layout.restore_pending)
            self.assertEqual(layout._load(), saved)

            layout.remember()
            self.assertTrue(layout.settled)
            self.assertFalse(layout.restore_pending)
            request = bus.call_sync.call_args.args[4].unpack()
            self.assertEqual(request[0], 3)
            self.assertEqual(request[2][0][:3], (120, 60, 1.0))


class DaemonTest(unittest.TestCase):
    def capture_stdout(self, data):
        stream = TemporaryFile(buffering=0)
        self.addCleanup(stream.close)
        stream.write(data)
        stream.seek(0)
        return stream

    @contextmanager
    def capture_handshake(self, args, *procs, real_workers=False):
        bus = Mock()

        def subscribe(_sender, _iface, signal, _path, _arg, _flags, callback):
            if signal == "PipeWireStreamAdded":
                callback(None, None, None, None, None, (42,))

        bus.signal_subscribe.side_effect = subscribe
        with patch.object(td.Gio, "bus_get_sync", return_value=bus), \
                patch.object(td, "Scrubber"):
            daemon = td.Daemon(args)
        daemon._load_sprite = Mock(return_value=None)
        daemon.layout.wait_and_apply = Mock()
        replies = {"CreateSession": ("/session",), "RecordVirtual": ("/stream",)}

        def connect(mask, codec_id):
            conn = Mock()
            with patch.object(td, "read_msg", side_effect=[("H", hello(codecs=mask)),
                                                           ConnectionError]):
                daemon.handle_client(conn)
            conn.sendall.assert_called_once_with(td.pack_msg(
                "C", struct.pack("<HIIB", td.VERSION, 2560, 1600, codec_id)))

        with patch.object(td.Capture, "_call",
                          side_effect=lambda _path, _iface, method, *_: replies.get(method)), \
                patch.object(td.subprocess, "Popen", side_effect=procs) as popen, \
                patch.object(td.os, "set_blocking"), \
                patch.object(td.Layout, "wait_and_apply"), \
                (nullcontext() if real_workers else patch.object(td.threading, "Thread")), \
                (nullcontext() if real_workers else patch.object(td.threading, "Timer")):
            yield daemon, connect, popen

    def test_codec_change_restarts_capture_and_same_codec_reuses_it(self):
        args = td.build_parser().parse_args(["--no-input", "--codec", "hevc"])
        hevc_proc, avc_proc = Mock(), Mock()
        with self.capture_handshake(args, hevc_proc, avc_proc) as (daemon, connect, popen):
            connect(3, 1)
            retired = daemon.capture
            with self.assertLogs("tabdisplay", "INFO") as logs:
                connect(1, 0)
            self.assertIn(
                "INFO:tabdisplay:tablet connected: 2560x1600, 244 dpi; "
                "selected codec h264 (requested hevc, tablet mask 0x1)",
                logs.output)
            self.assertTrue(retired.stopped)
            hevc_proc.stdin.close.assert_called_once()
            active = daemon.capture
            self.assertIsNot(active, retired)
            connect(1, 0)
            self.assertIs(daemon.capture, active)
            avc_proc.stdin.write.assert_called_once_with(b"idr\n")
        self.assertEqual(popen.call_count, 2)
        for call, expected in zip(popen.call_args_list, ("hevc", "h264")):
            command = call.args[0]
            self.assertEqual(command[command.index("--codec") + 1], expected)
            self.assertEqual(command[command.index("--encoder") + 1], "auto")

    def test_daemon_requires_a_versioned_capture_helper_and_reports_early_exit(self):
        args = td.build_parser().parse_args(["--no-input"])
        proc = Mock(stdout=self.capture_stdout(b""), **{"wait.return_value": 1})
        with self.capture_handshake(args, proc) as (daemon, connect, popen):
            connect(3, 0)
            self.assertEqual(popen.call_args.args[0][-2:], ["--pipe-version", "2"])
            with self.assertLogs("tabdisplay", "WARNING") as logs:
                daemon.capture._pump()
        self.assertIn("tdcap closed before negotiating capture pipe version 2", "\n".join(logs.output))

    def test_capture_pump_rejects_legacy_or_mismatched_records_before_forwarding(self):
        old_video = td.pack_msg("V", struct.pack("<QIB", 1, 0, 1) + b"\0\0\0\1old video")
        streams = (old_video, td.pack_msg("E", b"x264") + old_video,
                   td.pack_msg("E", b"1:x264") + old_video,
                   b"V" + struct.pack("<I", 100_000))
        for stream in streams:
            with self.subTest(stream=stream):
                capture = td.Capture(None, None, 128, 96, None, Mock(), Mock(), codec="h264")
                child = Mock(stdout=self.capture_stdout(stream))
                child.wait.side_effect = lambda *, timeout: -9 if child.kill.called else self.fail("waited for a live helper")
                capture.proc = child
                with self.assertLogs("tabdisplay", "ERROR") as logs:
                    capture._pump()
                self.assertIn("expected capture pipe version 2", "\n".join(logs.output))
                child.kill.assert_called_once_with()
                capture.on_record.assert_not_called()
                capture.on_exit.assert_called_once_with(capture)

    def test_capture_pump_times_out_kills_and_reaps_silent_or_partial_helper(self):
        preamble = td.pack_msg("E", b"2:x264")
        for prefix in (b"", preamble[:2], preamble[:-1]):
            with self.subTest(prefix=prefix), subprocess.Popen(
                [sys.executable, "-c", "import os, sys; os.write(1, bytes.fromhex(sys.argv[1])); sys.stdin.buffer.read()",
                 prefix.hex()], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
            ) as child:
                capture = td.Capture(None, None, 128, 96, None, Mock(), Mock(), codec="h264")
                capture.proc = child
                worker = threading.Thread(target=capture._pump, daemon=True)
                try:
                    with patch.object(capturepipe, "HANDSHAKE_TIMEOUT_S", 0.25), \
                            self.assertLogs("tabdisplay", "ERROR") as logs:
                        worker.start()
                        worker.join(3)
                        self.assertFalse(worker.is_alive(), "capture pump did not enforce a handshake deadline")
                    self.assertIn("timed out waiting for tdcap capture pipe version 2 handshake", "\n".join(logs.output))
                    self.assertEqual(child.returncode, -signal.SIGKILL)
                    capture.on_record.assert_not_called()
                    capture.on_exit.assert_called_once_with(capture)
                finally:
                    if child.returncode is None:
                        child.kill()
                    worker.join(3)

    def test_capture_handshake_shares_one_deadline_across_header_and_body(self):
        stream = Mock()
        stream.fileno.return_value = 3
        poller = Mock()
        poller.poll.side_effect = [[(3, capturepipe.select.POLLIN)], [(3, capturepipe.select.POLLIN)], []]
        with patch.object(capturepipe, "HANDSHAKE_TIMEOUT_S", 10), \
                patch.object(capturepipe.time, "monotonic", side_effect=[100, 100, 104, 107]), \
                patch.object(capturepipe.select, "poll", return_value=poller), \
                patch.object(capturepipe.os, "read", side_effect=[b"E\x06", b"\0\0\0"]):
            with self.assertRaises(TimeoutError):
                capturepipe.read_capture_backend(stream)
        poller.register.assert_called_once_with(3, capturepipe.select.POLLIN)
        self.assertEqual(poller.poll.call_args_list, [call(10000), call(6000), call(3000)])

    def test_capture_handshake_accepts_a_real_high_fd(self):
        if 0 <= resource.getrlimit(resource.RLIMIT_NOFILE)[0] <= 1024:
            self.skipTest("descriptor limit does not allow a descriptor above select's range")
        read_fd, write_fd = os.pipe()
        try:
            with os.fdopen(fcntl.fcntl(read_fd, fcntl.F_DUPFD, 1024), "rb", buffering=0) as pipe:
                os.write(write_fd, td.pack_msg("E", b"2:vaapi") + b"next record")
                self.assertEqual(capturepipe.read_capture_backend(pipe), b"vaapi")
                self.assertEqual(pipe.read(11), b"next record")
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_capture_handshake_rejects_oversized_encoder_header_without_reading_body(self):
        read_fd, write_fd = os.pipe()
        try:
            with os.fdopen(read_fd, "rb", buffering=0) as pipe, \
                    patch.object(capturepipe, "HANDSHAKE_TIMEOUT_S", 0.25):
                os.write(write_fd, struct.pack("<cI", b"E", 100_000))
                with patch.object(capturepipe.os, "read", wraps=os.read) as read:
                    with self.assertRaises(ValueError):
                        capturepipe.read_capture_backend(pipe)
                read.assert_called_once_with(read_fd, 5)
        finally:
            os.close(write_fd)

    def test_capture_pump_kills_helper_that_closes_stdout_but_stays_alive(self):
        preamble = td.pack_msg("E", b"2:x264")
        for prefix, diagnostic, records in (
            (b"", "closed before negotiating capture pipe version 2", 0),
            (preamble[:-1], "closed before negotiating capture pipe version 2", 0),
            (preamble + b"V", "truncated record", 1),
            (preamble, "did not exit promptly; killing it", 1),
        ):
            with self.subTest(prefix=prefix), subprocess.Popen(
                [sys.executable, "-c", "import os, sys, time; os.write(1, bytes.fromhex(sys.argv[1])); "
                 "os.close(1); time.sleep(60)", prefix.hex()],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
            ) as child:
                capture = td.Capture(None, None, 128, 96, None, Mock(), Mock(), codec="h264")
                capture.proc = child
                worker = threading.Thread(target=capture._pump, daemon=True)
                try:
                    with patch.object(capture, "EXIT_TIMEOUT_S", 0.25), \
                            self.assertLogs("tabdisplay", "WARNING") as logs:
                        worker.start()
                        worker.join(3)
                        self.assertFalse(worker.is_alive(), "capture pump waited for a live helper with no stdout")
                    self.assertIn(diagnostic, "\n".join(logs.output))
                    self.assertEqual(child.returncode, -signal.SIGKILL)
                    self.assertTrue(child.stdout.closed)
                    self.assertEqual(capture.on_record.call_count, records)
                    capture.on_exit.assert_called_once_with(capture)
                finally:
                    if child.returncode is None:
                        child.kill()
                    worker.join(3)

    def test_capture_stop_reaps_helper_even_without_output_pump(self):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, bufsize=0) as child:
            capture = td.Capture(None, None, 128, 96, None, Mock(), Mock(), codec="h264")
            capture.proc = child
            try:
                with patch.object(capture, "EXIT_TIMEOUT_S", 0.25), self.assertLogs("tabdisplay", "WARNING"):
                    capture.stop()
                self.assertTrue(child.stdin.closed)
                self.assertEqual(child.returncode, -signal.SIGKILL)
            finally:
                if child.returncode is None:
                    child.kill()

    def test_capture_command_retries_idr_after_full_pipe_drains(self):
        args = td.build_parser().parse_args(["--no-input"])
        set_blocking = os.set_blocking
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as child:
            try:
                timer = Mock()
                with self.capture_handshake(args, child) as (daemon, connect, _), \
                        patch.object(td.os, "set_blocking", wraps=set_blocking), \
                        patch.object(td.threading, "Timer", timer), \
                        open(f"/proc/self/fd/{child.stdin.fileno()}", "rb", buffering=0) as pipe:
                    connect(3, 0)
                    fd = child.stdin.fileno()
                    self.assertFalse(os.get_blocking(fd))
                    size = fcntl.fcntl(fd, fcntl.F_GETPIPE_SZ)
                    os.write(fd, b" " * size)
                    os.set_blocking(pipe.fileno(), False)
                    timer.reset_mock()
                    daemon.capture.command("idr")
                    self.assertEqual(pipe.read(size), b" " * size)
                    timer.assert_called_once()
                    callback = timer.call_args.args[1]
                    retry_args = timer.call_args.kwargs["args"]
                    callback(*retry_args)
                    self.assertEqual(pipe.read(4), b"idr\n")
                    self.assertIsNone(daemon.capture._pending_idr)
            finally:
                child.kill()

    def test_capture_idr_retry_does_not_outlive_disconnect_or_deadline(self):
        capture = td.Capture(None, None, 128, 96, None, Mock(), Mock(), codec="h264")
        capture.proc = Mock()
        capture.proc.stdin.write.return_value = None
        with patch.object(td.threading, "Timer") as timer:
            capture.command("idr")
            callback = timer.call_args.args[1]
            ticket, _ = timer.call_args.kwargs["args"]
            capture.cancel_idr()
            callback(ticket, 0)
            capture.proc.kill.assert_not_called()
            capture.proc.stdin.write.assert_called_once_with(b"idr\n")
            capture.command("idr")
            ticket, _ = timer.call_args.kwargs["args"]
            callback(ticket, 0)
            self.assertIsNone(capture._pending_idr)
            capture.proc.kill.assert_not_called()

    def assert_reconnect_timeout_cleans_up(self, helper, denied=False):
        args = td.build_parser().parse_args(["--no-input"])
        with self.capture_handshake(args, helper) as (daemon, connect, _), \
                patch.object(td.threading, "Timer") as timer:
            connect(3, 0)
            timer.reset_mock()
            capture = daemon.capture
            capture.ready = True
            with daemon.ack_cond:
                self.assertIsNone(daemon.client)
            client = Mock()
            verified_cleanup = False

            def read(conn):
                nonlocal verified_cleanup
                if conn.settimeout.call_count == 1:
                    return "H", hello()
                keyframe_timer = daemon.keyframe_timer
                self.assertIsNotNone(keyframe_timer, "reconnect must monitor keyframe delivery")
                self.assertFalse(daemon.client_synced)
                deadline = [call for call in timer.call_args_list if call.args[1] == daemon._keyframe_expired]
                self.assertEqual(len(deadline), 1)
                client.close.assert_not_called()
                with self.assertLogs("tabdisplay", "ERROR") as logs:
                    deadline[0].args[1](*deadline[0].kwargs["args"])
                self.assertIn("did not deliver a keyframe", "\n".join(logs.output))
                if denied:
                    self.assertIn("PermissionError", "\n".join(logs.output))
                client.shutdown.assert_called_once_with(td.socket.SHUT_RDWR)
                client.close.assert_called_once()
                self.assertTrue(capture.stopped)
                self.assertIsNone(capture.session)
                self.assertIsNone(daemon.capture)
                self.assertIsNone(daemon.client)
                verified_cleanup = True
                raise ConnectionError

            with patch.object(td, "read_msg", side_effect=read):
                daemon.handle_client(client)
            self.assertTrue(verified_cleanup, "timeout did not finish reconnect cleanup")

    def test_reconnect_times_out_even_when_helper_accepts_idr_write(self):
        with subprocess.Popen(
            [sys.executable, "-c", "import os,time; os.write(1, b'E\\x06\\x00\\x00\\x00' b'2:x264'); time.sleep(60)"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
        ) as helper, open(f"/proc/self/fd/{helper.stdin.fileno()}", "rb", buffering=0) as reader:
            try:
                os.set_blocking(reader.fileno(), False)
                self.assert_reconnect_timeout_cleans_up(helper)
                self.assertEqual(helper.returncode, -signal.SIGKILL)
                self.assertEqual(reader.read(4), b"idr\n")
            finally:
                if helper.returncode is None:
                    helper.kill()

    def test_reconnect_timeout_cleans_up_even_when_helper_kill_fails(self):
        helper = Mock()
        helper.kill.side_effect = PermissionError("helper kill denied")
        self.assert_reconnect_timeout_cleans_up(helper, denied=True)
        helper.stdin.write.assert_called_once_with(b"idr\n")
        helper.kill.assert_called_once_with()

    def keyframe_race(self, peer):
        args = td.build_parser().parse_args(["--no-input"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), patch.object(td, "Scrubber"):
            daemon = td.Daemon(args)
        daemon.capture = Mock(backend="x264")
        daemon.client = peer
        daemon.keyframe_timer = Mock()
        return daemon, daemon.capture

    def test_keyframe_success_is_visible_when_send_returns(self):
        for boundary in ("sendall", "send"):
            conn, peer = socket.socketpair()
            with self.subTest(boundary=boundary), conn, peer:
                peer.settimeout(1)
                client = Mock(wraps=conn)
                daemon, source = self.keyframe_race(client)
                record = td.pack_msg("V", struct.pack("<QIB", 0, 0, 1))
                owner = client if boundary == "sendall" else daemon
                write = getattr(owner, boundary)

                def send_then_expire(*args, **kwargs):
                    result = write(*args, **kwargs)
                    self.assertEqual(td.read_msg(peer), ("V", record[5:]))
                    daemon._keyframe_expired(source, client)
                    return result

                with patch.object(owner, boundary, side_effect=send_then_expire):
                    daemon.on_record(source, record[:5], record[5:])
                self.assertIs(daemon.client, client)
                self.assertTrue(daemon.client_synced)
                source.stop.assert_not_called()

    def test_keyframe_sent_before_expiry_claim_prevents_retirement(self):
        conn, peer = socket.socketpair()
        with conn, peer:
            peer.settimeout(1)
            daemon, source = self.keyframe_race(conn)
            record = td.pack_msg("V", struct.pack("<QIB", 0, 0, 1))
            teardown = daemon.teardown

            def deliver_before_teardown(*args, **kwargs):
                daemon.on_record(source, record[:5], record[5:])
                self.assertEqual(td.read_msg(peer), ("V", record[5:]))
                teardown(*args, **kwargs)

            with patch.object(daemon, "teardown", side_effect=deliver_before_teardown) as retire:
                daemon._keyframe_expired(source, conn)
            retire.assert_called_once()
            self.assertIs(daemon.client, conn)
            self.assertTrue(daemon.client_synced)
            source.stop.assert_not_called()

    def test_expiry_during_stalled_keyframe_send_retires_capture(self):
        conn, peer = socket.socketpair()
        with conn, peer:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("@ll", 0, 250000))
            entered = threading.Event()

            def stalled_write(data):
                entered.set()
                conn.sendall(data)

            client = Mock(wraps=conn, sendall=stalled_write)
            daemon, source = self.keyframe_race(client)
            record = td.pack_msg("V", struct.pack("<QIB", 0, 0, 1) + bytes(1 << 20))
            worker = threading.Thread(target=daemon.on_record, args=(source, record[:5], record[5:]), daemon=True)
            with self.assertLogs("tabdisplay", "ERROR") as logs:
                worker.start()
                self.assertTrue(entered.wait(1))
                daemon._keyframe_expired(source, client)
                worker.join(2)
                self.assertFalse(worker.is_alive())
            self.assertIn("keyframe send failed", "\n".join(logs.output))
            self.assertIsNone(daemon.capture)
            self.assertIsNone(daemon.client)
            self.assertFalse(daemon.client_synced)
            self.assertEqual(conn.fileno(), -1)
            source.stop.assert_called_once_with(kill=True)

    def test_keyframe_deadline_follows_capture_phase_across_replacements(self):
        args = td.build_parser().parse_args(["--no-input"])
        with self.capture_handshake(args, Mock()) as (daemon, _, _), \
                patch.object(td.threading, "Timer") as timer, \
                patch.object(td.time, "monotonic") as clock:
            first, negotiating, starting, reconnect = [Mock() for _ in range(4)]
            clock.return_value = 100
            capture = daemon._attach_client(first, 2560, 1600, 244, "h264")
            self.assertIsNone(daemon.keyframe_timer)
            self.assertIsNone(capture.first_keyframe_deadline)
            daemon._attach_client(negotiating, 2560, 1600, 244, "h264")
            self.assertIsNone(daemon.keyframe_timer)

            clock.return_value = 110
            daemon.on_record(capture, b"E", b"x264")
            self.assertEqual(capture.first_keyframe_deadline, 125)
            timer.assert_called_with(15, daemon._keyframe_expired, args=(capture, negotiating))

            clock.return_value = 113
            daemon._attach_client(starting, 2560, 1600, 244, "h264")
            timer.assert_called_with(12, daemon._keyframe_expired, args=(capture, starting))
            daemon._keyframe_expired(capture, negotiating)
            self.assertIs(daemon.client, starting)

            clock.return_value = 117   # Beyond a normal reconnect deadline.
            body = struct.pack("<QIB", 0, 0, 1)
            video = td.pack_msg("V", body)
            daemon.on_record(capture, video[:5], body)
            starting.sendall.assert_called_with(video)
            self.assertTrue(capture.ready)
            self.assertIsNone(daemon.keyframe_timer)

            daemon._attach_client(reconnect, 2560, 1600, 244, "h264")
            timer.assert_called_with(2, daemon._keyframe_expired, args=(capture, reconnect))
            with self.assertLogs("tabdisplay", "ERROR") as logs:
                daemon._keyframe_expired(capture, reconnect)
            self.assertIn("reconnect-keyframe timeout", logs.output[0])
            self.assertIsNone(daemon.capture)

    def test_first_keyframe_deadline_survives_successful_encoder_handshake(self):
        preamble = td.pack_msg("E", b"2:x264")
        args = td.build_parser().parse_args(["--no-input"])
        with subprocess.Popen(
            [sys.executable, "-c", "import os, sys, time; os.write(1, bytes.fromhex(sys.argv[1])); time.sleep(60)",
             preamble.hex()], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
        ) as helper:
            try:
                with self.capture_handshake(args, helper, real_workers=True) as (daemon, _, _), \
                        patch.object(td.Daemon, "FIRST_KEYFRAME_TIMEOUT_S", 0.5), \
                        socket.socket() as listener:
                    listener.bind(("127.0.0.1", 0))
                    listener.listen()
                    layout_started, release_layout = threading.Event(), threading.Event()

                    def wait_for_layout():
                        layout_started.set()
                        release_layout.wait(5)

                    daemon.layout.wait_and_apply.side_effect = wait_for_layout
                    with socket.create_connection(listener.getsockname(), timeout=2) as peer, \
                            socket.create_connection(listener.getsockname(), timeout=2) as replacement:
                        conn, _ = listener.accept()
                        second, _ = listener.accept()
                        with conn, second, self.assertLogs("tabdisplay", "ERROR") as logs:
                            worker = threading.Thread(target=daemon.handle_client, args=(conn,), daemon=True)
                            reconnect = threading.Thread(target=daemon.handle_client, args=(second,), daemon=True)
                            worker.start()
                            try:
                                peer.sendall(td.pack_msg("H", hello()))
                                self.assertEqual(td.read_msg(peer)[0], "C")
                                self.assertTrue(layout_started.wait(2))
                                replacement.sendall(td.pack_msg("H", hello()))
                                reconnect.start()
                                self.assertEqual(td.read_msg(replacement)[0], "C")
                                self.assertEqual(peer.recv(1), b"")
                                self.assertEqual(replacement.recv(1), b"")
                                self.assertEqual(helper.wait(timeout=2), -signal.SIGKILL)
                                self.assertIsNone(daemon.capture)
                                self.assertIsNone(daemon.client)
                            finally:
                                release_layout.set()
                                worker.join(3)
                                if reconnect.ident is not None:
                                    reconnect.join(3)
                        self.assertFalse(worker.is_alive())
                        self.assertFalse(reconnect.is_alive())
                    self.assertIn("first-keyframe timeout", "\n".join(logs.output))
            finally:
                if helper.returncode is None:
                    helper.kill()

    def test_expired_startup_capture_is_retired_before_same_size_replacement(self):
        args = td.build_parser().parse_args(["--no-input"])
        old_helper, new_helper = Mock(), Mock()
        with self.capture_handshake(args, old_helper, new_helper) as (daemon, connect, _), \
                patch.object(td.time, "monotonic") as clock:
            clock.return_value = 100
            connect(3, 0)
            retired = daemon.capture
            daemon.on_record(retired, b"E", b"x264")
            self.assertIsNone(daemon.client)
            clock.return_value = retired.first_keyframe_deadline - 1
            replacement = Mock()
            replacement.sendall.side_effect = lambda _: setattr(clock, "return_value", retired.first_keyframe_deadline)
            with self.assertLogs("tabdisplay", "ERROR") as logs:
                active = daemon._attach_client(replacement, 2560, 1600, 244, "h264")
            self.assertIn("first-keyframe timeout", logs.output[0])
            self.assertIs(daemon.capture, active)
            self.assertIsNot(active, retired)
            self.assertTrue(retired.stopped)
            old_helper.kill.assert_called_once()
            self.assertIsNone(daemon.keyframe_timer)

            body = struct.pack("<QIB", 0, 0, 1)
            video = td.pack_msg("V", body)
            daemon.on_record(retired, video[:5], body)
            self.assertEqual(replacement.sendall.call_count, 1)
            daemon.on_record(active, b"E", b"x264")
            daemon.on_record(active, video[:5], body)
            replacement.sendall.assert_called_with(video)
            self.assertTrue(active.ready)

    def test_obsolete_layout_cannot_hold_up_a_different_size_peer(self):
        args = td.build_parser().parse_args(["--no-input"])
        encoder = td.pack_msg("E", b"2:x264")
        annex_b = b"\0\0\0\1synthetic keyframe"
        record = td.pack_msg("V", struct.pack("<QIBQ", 0, 0, 1, 0) + annex_b)

        def helper(data):
            return subprocess.Popen(
                [sys.executable, "-c", "import os,sys; os.write(1, bytes.fromhex(sys.argv[1])); sys.stdin.read()",
                 data.hex()], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)

        with helper(encoder) as original, helper(encoder + record) as replacement, \
                self.capture_handshake(args, original, replacement, real_workers=True) as (daemon, _, _), \
                socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            entered, release = threading.Event(), threading.Event()
            retired_layout = daemon.layout

            def wait_for_layout():
                entered.set()
                release.wait(6)

            retired_layout.wait_and_apply.side_effect = wait_for_layout
            with socket.create_connection(listener.getsockname(), timeout=2) as peer, \
                    socket.create_connection(listener.getsockname(), timeout=2) as next_peer:
                conn, _ = listener.accept()
                next_conn, _ = listener.accept()
                with conn, next_conn:
                    workers = [threading.Thread(target=daemon.handle_client, args=(client,), daemon=True)
                               for client in (conn, next_conn)]
                    workers[0].start()
                    try:
                        peer.sendall(td.pack_msg("H", hello()))
                        self.assertEqual(td.read_msg(peer)[0], "C")
                        self.assertTrue(entered.wait(2))
                        next_peer.sendall(td.pack_msg("H", hello(width=1280, height=800)))
                        workers[1].start()
                        self.assertEqual(td.read_msg(next_peer), ("C", struct.pack("<HIIB", td.VERSION, 1280, 800, 0)))
                        self.assertEqual(td.read_msg(next_peer), ("V", struct.pack("<QIB", 0, 0, 1) + annex_b))
                        self.assertEqual(peer.recv(1), b"")
                        self.assertEqual(original.wait(timeout=2), 0)
                        self.assertIsNot(daemon.layout, retired_layout)
                        self.assertTrue(retired_layout._cancellable.is_cancelled())
                    finally:
                        release.set()
                        daemon.teardown("test cleanup")
                        for proc in (original, replacement):
                            if proc.poll() is None:
                                proc.kill()
                        for worker in workers:
                            if worker.ident is not None:
                                worker.join(3)
                    self.assertTrue(all(not worker.is_alive() for worker in workers))

    def test_pump_cleanup_runs_when_stdout_close_or_reap_raises(self):
        args = td.build_parser().parse_args(["--no-input"])
        for operation in ("stdout", "reap"):
            with self.subTest(operation=operation), \
                    patch.object(td.Gio, "bus_get_sync", return_value=Mock()), patch.object(td, "Scrubber"):
                daemon = td.Daemon(args)
                client = daemon.client = Mock()
                capture = daemon.capture = td.Capture(
                    None, args, 128, 96, None, daemon.on_record, daemon.on_capture_exit, codec="h264")
                capture.session = "/session"
                capture._call = Mock()
                stdout = self.capture_stdout(td.pack_msg("E", b"2:x264"))
                out = Mock(wraps=stdout)
                capture.proc = Mock(stdout=out, **{"wait.return_value": 0})
                if operation == "stdout":
                    out.close.side_effect = OSError("close failed")
                else:
                    capture.proc.wait.side_effect = [OSError("wait failed"), 0]
                with self.assertLogs("tabdisplay", "ERROR") as logs:
                    capture._pump()
                self.assertIn("could not " + ("close tdcap stdout" if operation == "stdout" else "reap tdcap"),
                              "\n".join(logs.output))
                out.close.assert_called_once()
                client.close.assert_called_once()
                capture._call.assert_called_once_with("/session", td.SC + ".Session", "Stop")
                self.assertIsNone(daemon.capture)
                self.assertIsNone(daemon.client)
                self.assertIsNone(capture.session)

    def test_drop_client_arms_linger_even_when_cleanup_raises(self):
        args = td.build_parser().parse_args(["--no-input"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), patch.object(td, "Scrubber"):
            daemon = td.Daemon(args)
        client = daemon.client = Mock()
        client.close.side_effect = OSError("close failed")
        daemon.input = Mock()
        daemon.input.release_all.side_effect = OSError("release failed")
        daemon.capture = Mock()
        with patch.object(td.threading, "Timer") as timer, self.assertLogs("tabdisplay", "ERROR"):
            daemon.drop_client(client, "test")
        daemon.capture.cancel_idr.assert_called_once_with()
        self.assertIsNone(daemon.client)
        timer.assert_called_once_with(daemon.LINGER, daemon._linger_expired)
        timer.return_value.start.assert_called_once_with()

    def test_devices_close_pen_even_when_touchscreen_close_raises(self):
        devices = td.inputdev.Devices.__new__(td.inputdev.Devices)
        devices.touch, devices.pen = Mock(), Mock()
        devices.touch.close.side_effect = OSError("close failed")
        with self.assertLogs("tabdisplay", "ERROR"):
            devices.close()
        devices.touch.close.assert_called_once_with()
        devices.pen.close.assert_called_once_with()

    def test_pump_kills_helper_on_unexpected_record_callback_error(self):
        preamble = td.pack_msg("E", b"2:x264")
        with subprocess.Popen(
            [sys.executable, "-c", "import os, sys; os.write(1, bytes.fromhex(sys.argv[1])); sys.stdin.read()",
             preamble.hex()], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
        ) as child:
            capture = td.Capture(None, None, 128, 96, None,
                                 Mock(side_effect=RuntimeError("dispatch failed")), Mock(), codec="h264")
            capture.proc = child
            try:
                with self.assertLogs("tabdisplay", "ERROR") as logs:
                    capture._pump()
                self.assertIn("tdcap output pump failed", "\n".join(logs.output))
                self.assertTrue(child.stdout.closed)
                self.assertEqual(child.returncode, -signal.SIGKILL)
                capture.on_exit.assert_called_once_with(capture)
            finally:
                if child.returncode is None:
                    child.kill()

    def test_teardown_stops_helper_when_client_or_input_close_fails(self):
        args = td.build_parser().parse_args(["--no-input"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), patch.object(td, "Scrubber"):
            daemon = td.Daemon(args)
        daemon.input = Mock()
        daemon.input.close.side_effect = OSError("uinput close failed")
        daemon.client = Mock()
        daemon.client.close.side_effect = OSError("socket close failed")
        capture = daemon.capture = Mock()
        with self.assertLogs("tabdisplay", "ERROR") as logs:
            daemon.teardown("test")
        self.assertIn("could not close virtual input devices", "\n".join(logs.output))
        self.assertIn("could not close tablet connection", "\n".join(logs.output))
        capture.stop.assert_called_once_with()
        self.assertIsNone(daemon.capture)
        self.assertIsNone(daemon.client)

    def test_forced_x264_starts_h264_when_tablet_offers_both_codecs(self):
        args = td.build_parser().parse_args(["--no-input", "--encoder", "x264"])
        args.codec = "hevc"
        with self.capture_handshake(args, Mock()) as (_, connect, popen):
            connect(0x3, 0)
        popen.assert_called_once()
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("--codec") + 1], "h264")
        self.assertEqual(command[command.index("--encoder") + 1], "x264")

    def test_no_common_codec_does_not_replace_current_client_or_capture(self):
        args = td.build_parser().parse_args(["--no-input"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), \
                patch.object(td, "Scrubber"):
            daemon = td.Daemon(args)
        active, capture, rejected = Mock(), Mock(), Mock()
        daemon.client, daemon.capture = active, capture
        with patch.object(td, "read_msg", return_value=("H", hello(codecs=0))), \
                self.assertLogs(td.log, "WARNING") as logs:
            daemon.handle_client(rejected)
        self.assertIn("rejected connection: no common video codec", logs.output[0])
        rejected.close.assert_called_once()
        rejected.sendall.assert_not_called()
        active.close.assert_not_called()
        capture.stop.assert_not_called()
        self.assertIs(daemon.client, active)
        self.assertIs(daemon.capture, capture)

    def test_forced_x264_rejects_hevc_only_tablet(self):
        args = td.build_parser().parse_args(["--no-input", "--encoder", "x264"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), \
                patch.object(td, "Scrubber"):
            daemon = td.Daemon(args)
        conn = Mock()
        with patch.object(td, "read_msg", return_value=("H", hello(codecs=2))), \
                self.assertLogs(td.log, "WARNING") as logs:
            daemon.handle_client(conn)
        self.assertIn("no common video codec (tablet mask 0x2; x264: h264)", logs.output[0])
        conn.close.assert_called_once()
        conn.sendall.assert_not_called()
        self.assertIsNone(daemon.capture)

    def test_monitor_notification_only_opens_input_for_the_active_capture(self):
        spec = ("Meta-0", "vendor", "product", "serial")
        mode = ("mode", 2560, 1600, 60, 1.0, [1.0, 2.0], {"is-current": True})
        complete = (2, [(spec, [mode], {})],
                    [(0, 0, 1.0, 0, True, [spec], {})], {})

        for timing in ("early", "late", "retired"):
            with self.subTest(timing=timing):
                bus = Mock()
                args = td.build_parser().parse_args([])
                with patch.object(td.Gio, "bus_get_sync", return_value=bus), \
                        patch.object(td, "Scrubber"):
                    daemon = td.Daemon(args)
                daemon._load_sprite = Mock(return_value=None)
                daemon.layout._load = Mock(return_value={})
                daemon.layout._save = Mock()
                daemon.layout._state = Mock(side_effect=[
                    complete if timing == "early" else (1, [], [], {}),
                    complete, complete, complete,
                ])
                signal_callback = bus.signal_subscribe.call_args.args[-1]
                open_args = (2560, 1600, 244, list(spec[1:]))

                with patch.object(td.Capture, "start"), \
                        patch.object(td.time, "monotonic", side_effect=[0, 0, 6]), \
                        patch.object(td.time, "sleep"), patch.object(td.threading, "Timer"), \
                        patch.object(td, "read_msg", side_effect=[("H", hello()), ConnectionError]), \
                        patch.object(td.inputdev, "open_devices") as open_devices:
                    daemon.handle_client(Mock())
                    if timing == "early":
                        open_devices.assert_called_once_with(*open_args)
                    else:
                        open_devices.assert_not_called()
                    with patch.object(td.threading, "Thread") as thread:
                        signal_callback()
                    worker = thread.call_args.kwargs
                    if timing == "retired":
                        retired_layout = daemon.layout
                        daemon.teardown("test retirement")
                        reads = retired_layout._state.call_count
                        worker["target"](*worker["args"])
                        self.assertEqual(retired_layout._state.call_count, reads)
                        open_devices.assert_not_called()
                    else:
                        worker["target"](*worker["args"])
                        open_devices.assert_called_once_with(*open_args)
                        self.assertIs(daemon.input, open_devices.return_value)

    def test_size_override_must_match_client_dimension_limits(self):
        self.assertEqual(td.parse_size("1280x800"), (1280, 800))
        parser = td.build_parser()
        self.assertEqual(parser.parse_args(["--size", "1280x800"]).size, (1280, 800))
        for value in ("1280", "1280x800x60", "0x800", "1280x4097", "xx"):
            with self.subTest(value=value), redirect_stderr(StringIO()), \
                    self.assertRaises(SystemExit):
                parser.parse_args(["--size", value])

    def test_forced_x264_rejects_odd_capture_size_before_mutter(self):
        args = td.build_parser().parse_args(["--encoder", "x264"])
        capture = td.Capture(None, args, 128, 129, None, None, None, codec="h264")
        with self.assertRaisesRegex(ValueError, "x264 requires even dimensions"):
            capture.start()
        td.validate_encoder_size("auto", (128, 129))

    def test_frame_waiting_for_ack_is_discarded_on_reconnect(self):
        daemon = td.Daemon.__new__(td.Daemon)
        daemon.ack_cond = threading.Condition()
        daemon.capture = object()
        daemon.record_limit = None
        daemon.client, daemon.client_synced = object(), True
        daemon.sent, daemon.acked = daemon.MAX_IN_FLIGHT, 0
        daemon.send = Mock()
        daemon.stats = td.Stats()

        def replace_client(_timeout):
            daemon.client, daemon.client_synced = object(), False
            daemon.sent = daemon.acked = 0

        with patch.object(daemon.ack_cond, "wait", side_effect=replace_client):
            daemon.on_record(daemon.capture, b"V", struct.pack("<QIB", 0, 0, 1))
        daemon.send.assert_not_called()
        self.assertFalse(daemon.client_synced)
        self.assertEqual((daemon.sent, daemon.acked), (0, 0))
        self.assertEqual(daemon.stats.frames, 0)

    def test_unread_startup_records_time_out(self):
        daemon = td.Daemon.__new__(td.Daemon)
        daemon.args = SimpleNamespace(size=None, codec="h264", encoder="auto")
        daemon.lock = threading.RLock()
        daemon.ack_cond = threading.Condition()
        daemon.client = daemon.linger = daemon.capture = daemon.pointer = None
        daemon.sprite = bytes(4 << 20)
        daemon.SEND_TIMEOUT = 1
        daemon.teardown = Mock()

        with socket.socket() as listener, socket.socket() as peer:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            peer.connect(listener.getsockname())
            conn, _ = listener.accept()
            with conn:
                peer.sendall(td.pack_msg("H", hello()))
                worker = threading.Thread(target=daemon.handle_client,
                                          args=(conn,), daemon=True)
                worker.start()
                worker.join(4)
                self.assertFalse(worker.is_alive())
        daemon.teardown.assert_called_once_with("startup failed")

    def test_ack_from_replaced_client_does_not_touch_replacement_state(self):
        args = td.build_parser().parse_args(["--no-input"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), \
                patch.object(td, "Scrubber"):
            daemon = td.Daemon(args)
        old, replacement = Mock(), Mock()
        daemon.capture = Mock(size=(2560, 1600), codec="h264")
        daemon._load_sprite = Mock(return_value=None)

        def read(_conn):
            if daemon.client is None:
                return "H", hello()
            if daemon.client is old:
                daemon.client = replacement
                daemon.sent, daemon.acked = 3, 1
                return "A", struct.pack("<QI", 0, 7)
            raise ConnectionError

        with patch.object(td, "read_msg", side_effect=read):
            daemon.handle_client(old)
        self.assertIs(daemon.client, replacement)
        self.assertEqual((daemon.sent, daemon.acked), (3, 1))
        self.assertEqual(daemon.stats.latency, [])
        self.assertEqual(daemon.stats.held, [])
        replacement.close.assert_not_called()

    def test_capture_provenance_is_matched_to_ack_once_without_changing_wire_video(self):
        self.assertIs(td.VIDEO_HEADER, capturepipe.VIDEO_HEADER)
        args = td.build_parser().parse_args(["--no-input"])
        with patch.object(td.Gio, "bus_get_sync", return_value=Mock()), \
                patch.object(td, "Scrubber"):
            daemon = td.Daemon(args)
        daemon._load_sprite = Mock(return_value=None)
        daemon.on_video_ack = Mock()
        records = [(201, 99), (202, 0), (203, 101)]
        frames = [td.pack_msg("V", struct.pack("<QIBQ", ts, 5, 1, origin) + b"annex-b")
                  for ts, origin in records]
        acks = iter([203, 202, 201, 203, 101, 200])
        daemon.capture_times[200] = 150
        capture = td.Capture(daemon.bus, args, 2560, 1600, daemon.layout,
                             daemon.on_record, Mock(), codec="h264")
        capture.proc = Mock(stdout=self.capture_stdout(td.pack_msg("E", b"2:x264") + b"".join(frames)))
        capture.proc.wait.return_value = 0
        daemon.capture = capture

        pumped = False

        def read(conn):
            nonlocal pumped
            if conn.settimeout.call_count == 1:
                return "H", hello()
            if not pumped:
                pumped = True
                capture._pump()
            ts = next(acks, None)
            if ts is None:
                raise ConnectionError
            return "A", struct.pack("<QI", ts, 0)

        client = Mock()
        with patch.object(td, "read_msg", side_effect=read), patch.object(td.threading, "Timer"):
            daemon.handle_client(client)
        self.assertEqual([call.args[0] for call in client.sendall.call_args_list[1:]], [
            td.pack_msg("V", struct.pack("<QIB", ts, 5, 1) + b"annex-b") for ts, _ in records
        ])
        self.assertEqual([call.args[0] for call in daemon.on_video_ack.call_args_list], [101, 0, 99, 0, 0, 0])
        self.assertEqual(capture.backend, "x264")

    def test_idle_refinement_resumes_only_after_new_motion(self):
        daemon = td.Daemon.__new__(td.Daemon)
        daemon.args = SimpleNamespace(rc="vbr")
        daemon.ack_cond = threading.Condition()
        daemon.sent, daemon.client = 0, object()
        daemon.capture = Mock()

        def ticks():
            for tick in range(25):
                if tick in (3, 5, 7, 21):
                    daemon.sent += 1
                if tick == 20:
                    self.assertEqual(daemon.capture.command.call_count, 3)
                yield
            raise InterruptedError

        with patch.object(td.time, "sleep", side_effect=ticks()):
            with self.assertRaises(InterruptedError):
                daemon.idle_loop()
        self.assertEqual(daemon.capture.command.call_count, 4)


class AdbTest(unittest.TestCase):
    def test_reverse_list_timeout_does_not_stop_polling(self):
        adb = td.Adb(SimpleNamespace(port=7070), Mock())
        adb._state = Mock(side_effect=["device"] * 3 + [InterruptedError])
        adb.bring_up = Mock(return_value=True)
        adb._adb = Mock(side_effect=[
            subprocess.TimeoutExpired("adb", 10),
            SimpleNamespace(returncode=0, stdout="usb tcp:7070 tcp:7070"),
        ])
        with patch.object(td.time, "sleep"), patch.object(td.log, "warning") as warn:
            with self.assertRaises(InterruptedError):
                adb.loop()
        warn.assert_called_once()
        self.assertEqual(adb._adb.call_count, 2)
        adb.bring_up.assert_called_once()

    def test_reverse_list_requires_the_tabdisplay_rule_and_limits_warnings(self):
        adb = td.Adb(SimpleNamespace(port=7000), Mock())
        adb._state = Mock(side_effect=["device"] * 5 + [InterruptedError])
        adb.bring_up = Mock(return_value=True)
        failed = SimpleNamespace(returncode=1, stdout="", stderr="offline")
        adb._adb = Mock(side_effect=[
            failed, failed, SimpleNamespace(returncode=0, stdout="usb tcp:7071 tcp:7000"),
        ])
        with patch.object(td.time, "sleep"), \
                patch.object(td.time, "monotonic", side_effect=[0, 1]), \
                patch.object(td.log, "warning") as warn, self.assertRaises(InterruptedError):
            adb.loop()
        warn.assert_called_once_with("adb reverse --list failed (exit %d): %s", 1, "offline")
        self.assertEqual(adb.bring_up.call_count, 2)


class StatsTest(unittest.TestCase):
    def test_reports_encoder_provenance_from_records_in_the_snapshot(self):
        daemon = td.Daemon.__new__(td.Daemon)
        daemon.stats = td.Stats()
        daemon.ack_cond = threading.Condition()
        daemon.record_limit = None
        daemon.client = object()
        daemon._reserve_video_frame = Mock(return_value=True)
        daemon.send = Mock()
        frame = struct.pack("<QIB", 0, 1, 1)
        daemon.keyframe_timer = None

        def capture(backend):
            daemon.capture = SimpleNamespace(backend="unknown", ready=True, first_keyframe_deadline=None)
            daemon.on_record(daemon.capture, b"E", backend)
            return daemon.capture

        vaapi = capture(b"vaapi")
        daemon.on_record(vaapi, b"V", frame)
        old_report = daemon.stats.report()
        daemon.on_record(vaapi, b"V", frame)
        x264 = capture(b"x264")
        daemon.on_record(x264, b"V", frame)
        self.assertIn("| backend vaapi", old_report)
        self.assertIn("| backend mixed", daemon.stats.report())
        daemon.on_record(x264, b"V", frame)
        self.assertIn("| backend x264", daemon.stats.report())
        self.assertEqual(daemon.send.call_args_list, [
            unittest.mock.call(daemon.client, b"V" + frame, keyframe_source=source)
            for source in (vaapi, vaapi, x264, x264)])

    def test_reports_nothing_without_frames_and_resets_after_reporting(self):
        s = td.Stats()
        self.assertIsNone(s.report())
        s.frames, s.bytes = 10, 1000
        s.latency = [30000, 40000, 50000]
        s.held, s.encode, s.relay, s.rtt = [15000], [12000], [100], [3000]
        line = s.report()
        self.assertIn("dequeue->ack ms: p50 40.0", line)
        self.assertIn("link rtt 3.0", line)
        self.assertIsNone(s.report())


import inputdev as idev  # noqa: E402


class FakeDevice:
    """Records reports instead of writing to uinput."""

    def __init__(self):
        self.reports, self._cur = [], []

    def put(self, etype, code, value):
        self._cur.append((etype, code, value))

    def sync(self):
        self.reports.append(self._cur)
        self._cur = []

    def close(self):
        pass


def touchscreen():
    t = idev.Touchscreen.__new__(idev.Touchscreen)
    t.dev, t.active, t.next_id = FakeDevice(), {}, 0
    return t


def pen():
    p = idev.Pen.__new__(idev.Pen)
    p.dev, p.tool = FakeDevice(), None
    return p


class TouchscreenTest(unittest.TestCase):
    def test_down_move_up_uses_one_tracking_id(self):
        t = touchscreen()
        t.update([(0, 1, 100, 200)])
        t.update([(0, 1, 110, 210)])
        t.update([(0, 0, 110, 210)])
        ids = [v for r in t.dev.reports for e, c, v in r
               if c == idev.ABS_MT_TRACKING_ID]
        self.assertEqual(ids, [0, -1])
        self.assertIn((idev.EV_KEY, idev.BTN_TOUCH, 1), t.dev.reports[0])
        self.assertIn((idev.EV_KEY, idev.BTN_TOUCH, 0), t.dev.reports[2])

    def test_a_finger_missing_from_a_report_is_lifted(self):
        t = touchscreen()
        t.update([(0, 1, 1, 1), (1, 1, 2, 2)])
        t.update([(1, 1, 3, 3)])            # the "up" for finger 0 was lost
        self.assertEqual(set(t.active), {1})
        self.assertIn((idev.EV_ABS, idev.ABS_MT_TRACKING_ID, -1),
                      t.dev.reports[1])

    def test_out_of_range_slots_are_ignored(self):
        t = touchscreen()
        t.update([(200, 1, 1, 1)])
        self.assertEqual(t.active, {})


class PenTest(unittest.TestCase):
    def test_pressure_is_reported_only_while_touching(self):
        p = pen()
        p.update(idev.PEN_IN_RANGE, 5, 6, 65535, 0, 0)
        p.update(idev.PEN_IN_RANGE | idev.PEN_TOUCHING, 5, 6, 0, 0, 0)
        hover, touch = p.dev.reports
        self.assertIn((idev.EV_ABS, idev.ABS_PRESSURE, 0), hover)
        self.assertIn((idev.EV_KEY, idev.BTN_TOUCH, 0), hover)
        # touching with a reported pressure of zero still registers
        self.assertIn((idev.EV_ABS, idev.ABS_PRESSURE, 1), touch)
        self.assertIn((idev.EV_KEY, idev.BTN_TOUCH, 1), touch)

    def test_flipping_to_the_eraser_ends_the_pen_first(self):
        p = pen()
        p.update(idev.PEN_IN_RANGE | idev.PEN_TOUCHING, 1, 1, 30000, 0, 0)
        p.update(idev.PEN_IN_RANGE | idev.PEN_ERASER, 1, 1, 0, 0, 0)
        self.assertIn((idev.EV_KEY, idev.BTN_TOOL_PEN, 0), p.dev.reports[1])
        self.assertIn((idev.EV_KEY, idev.BTN_TOOL_RUBBER, 1), p.dev.reports[2])

    def test_leaving_range_releases_everything_once(self):
        p = pen()
        p.update(idev.PEN_IN_RANGE | idev.PEN_TOUCHING, 1, 1, 30000, 0, 0)
        p.update(0, 0, 0, 0, 0, 0)
        p.update(0, 0, 0, 0, 0, 0)
        self.assertEqual(len(p.dev.reports), 2)
        self.assertIn((idev.EV_KEY, idev.BTN_TOUCH, 0), p.dev.reports[1])


if __name__ == "__main__":
    unittest.main()
