#!/usr/bin/env python3
"""tabdisplay host daemon.

    mutter virtual monitor --PipeWire--> tdcap --pipe--> this daemon
        --TCP over `adb reverse`--> tablet

The daemon owns three things:

  * the link to the tablet: keeps `adb reverse` armed and the receiver app
    in the foreground for as long as the tablet is plugged in;
  * the virtual monitor: created when the app says hello (with the size the
    tablet reports), removed when the tablet goes away;
  * the stream: forwards tdcap's records to the app and reads its
    acknowledgements, which give a live dequeue-to-ACK latency figure
    and bound how many frames may be in flight.

Wire protocol, both directions: [u8 type][u32 LE length][payload].

  tablet -> host
    'H'  "TABD", u16 version, u32 width, u32 height, u32 dpi, u32 codecs
         Codec mask bits: 1 for H.264, 2 for HEVC.
    'A'  u64 capture timestamp of a frame now on screen, u32 us the tablet
         held it (arrival -> handed to the display)
    'T'  echo of a host 'T', payload unchanged
    'F'  fingers: u8 count, then per pointer u8 id, u8 down, u16 x, u16 y
    'N'  pen: u8 flags (1 in range, 2 touching, 4 side button, 8 eraser),
         u16 x, u16 y, u16 pressure, i8 tilt x, i8 tilt y (degrees)
         Positions and pressure are 0..65535 across the picture.
  host -> tablet
    'C'  u16 version, u32 width, u32 height, u8 codec (0 H.264, 1 HEVC)
    'V'  u64 frame timestamp, u32 us spent, u8 flags, Annex B access unit
    'P' 'S'  tdcap cursor records, passed through unchanged (see tdcap.c)
    'T'  u64 host clock; echoed back, which measures the link round trip
"""
import argparse
import glob
import json
import logging
import os
import socket
import struct
import subprocess
import sys
import threading
import time

from gi.repository import Gio, GLib

import inputdev
from capturepipe import CAPTURE_PIPE_VERSION, VIDEO_HEADER, read_capture_backend
from scrub import Scrubber

VERSION = 5
MAX_MSG = 8 << 20
HERE = os.path.dirname(os.path.abspath(__file__))
APP = "com.tabdisplay"
ACTIVITY = APP + "/.DisplayActivity"

SC = "org.gnome.Mutter.ScreenCast"
DC = "org.gnome.Mutter.DisplayConfig"
DC_PATH = "/org/gnome/Mutter/DisplayConfig"

log = logging.getLogger("tabdisplay")
DEBUG = bool(os.environ.get("TABDISPLAY_DEBUG"))
CODEC_IDS = {"h264": 0, "hevc": 1}


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("peer closed")
        buf += chunk
    return bytes(buf)


def read_msg(sock):
    head = recv_exact(sock, 5)
    kind, length = chr(head[0]), struct.unpack("<I", head[1:])[0]
    if length > MAX_MSG:
        raise ConnectionError("oversized message")
    return kind, recv_exact(sock, length) if length else b""


def pack_msg(kind, payload=b""):
    return kind.encode() + struct.pack("<I", len(payload)) + payload


def valid_size(width, height):
    return 128 <= width <= 4096 and 128 <= height <= 4096


def parse_hello(payload):
    if len(payload) < 22 or payload[:4] != b"TABD":
        raise ConnectionError("not a tabdisplay client")
    version, width, height, dpi, codecs = struct.unpack("<HIIII", payload[4:22])
    if version != VERSION:
        raise ConnectionError(f"client speaks v{version}, daemon v{VERSION}")
    if not valid_size(width, height):
        raise ConnectionError(f"implausible size {width}x{height}")
    return width, height, dpi, codecs


def select_codec(preferred, mask, *, encoder="auto"):
    if encoder == "x264":
        if mask & (1 << CODEC_IDS["h264"]):
            return "h264"
        raise ConnectionError(f"no common video codec (tablet mask 0x{mask:x}; x264: h264)")
    if mask & (1 << CODEC_IDS[preferred]):
        return preferred
    for codec, wire_id in CODEC_IDS.items():
        if mask & (1 << wire_id):
            return codec
    raise ConnectionError(f"no common video codec (tablet mask 0x{mask:x}; host: h264, hevc)")


# ---------------------------------------------------------------------------
# Monitor layout
# ---------------------------------------------------------------------------

class Layout:
    """Scale and position of the virtual monitor.

    mutter gives a new virtual monitor scale 1 at the right edge. The first
    time, only the scale is changed (2560x1600 on a 12" panel is unreadable
    at 1). After that, whatever arrangement the user makes in Settings is
    remembered per set of connected monitors and restored on the next plug.
    """

    def __init__(self, bus, path, default_scale):
        self.bus = bus
        self.path = path
        self.default_scale = default_scale
        self.lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._cancellable = Gio.Cancellable()
        self.applying = False
        self.restore_pending = False
        self.settled = False    # set once the initial layout is in place
        self.virtual_rect = None    # logical x, y, w, h of our monitor
        self.virtual_spec = None    # its [vendor, product, serial]

    def _state(self):
        return self.bus.call_sync(DC, DC_PATH, DC, "GetCurrentState", None,
                                  None, Gio.DBusCallFlags.NONE, 5000,
                                  self._cancellable).unpack()

    def cancel(self):
        with self._save_lock:
            self._cancellable.cancel()

    def _note_rect(self, monitors, logical):
        sizes = {}
        for spec, mode_list, _props in monitors:
            for mode in mode_list:
                if mode[6].get("is-current"):
                    sizes[spec[0]] = (mode[1], mode[2])
            if self._virtual(spec[0]):
                self.virtual_spec = list(spec[1:4])
        for lm in logical:
            conn = lm[5][0][0]
            if self._virtual(conn) and conn in sizes:
                w, h = sizes[conn]
                self.virtual_rect = (lm[0], lm[1], round(w / lm[2]),
                                     round(h / lm[2]))

    def refresh_rect(self):
        try:
            _serial, monitors, logical, _ = self._state()
        except GLib.Error:
            return
        self._note_rect(monitors, logical)

    @staticmethod
    def _virtual(connector):
        return connector.startswith("Meta-")

    def _load(self):
        try:
            with open(self.path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _key(logical):
        return ",".join(sorted(m[0] for lm in logical for m in lm[5]
                               if not Layout._virtual(m[0])))

    def wait_and_apply(self, timeout=5.0):
        self.restore_pending = True
        self.settled = False
        self.virtual_spec = self.virtual_rect = None
        saw_virtual = False
        deadline = time.monotonic() + timeout
        while not self._cancellable.is_cancelled() and time.monotonic() < deadline:
            serial, monitors, logical, _ = self._state()
            if any(self._virtual(m[0]) for lm in logical for m in lm[5]):
                saw_virtual = True
                self._note_rect(monitors, logical)
                if self._apply(serial, monitors, logical):
                    return True
            time.sleep(0.1)
        if self._cancellable.is_cancelled():
            return False
        if saw_virtual:
            log.warning("initial layout is still pending for the virtual monitor")
        else:
            log.warning("virtual monitor did not appear in the layout")
        return False

    def _apply(self, serial, monitors, logical):
        modes = {}          # connector -> (current mode id, supported scales)
        for spec, mode_list, _props in monitors:
            for mode in mode_list:
                if mode[6].get("is-current"):
                    modes[spec[0]] = (mode[0], mode[5])
        saved = self._load().get(self._key(logical))
        out = []
        for x, y, scale, transform, primary, mons, _props in logical:
            if any(m[0] not in modes for m in mons):
                return False
            conn = mons[0][0]
            if self._virtual(conn):
                want = saved["scale"] if saved else self.default_scale
                scales = modes[conn][1] or [1.0]
                scale = min(scales, key=lambda s: abs(s - want))
            if saved and conn in saved["pos"] or (saved and self._virtual(conn)):
                px = saved["pos"].get("virtual" if self._virtual(conn) else conn)
                if px:
                    x, y = px
            out.append((x, y, scale, transform, primary,
                        [(m[0], modes[m[0]][0], {}) for m in mons]))
        self.applying = True
        try:
            self.bus.call_sync(
                DC, DC_PATH, DC, "ApplyMonitorsConfig",
                GLib.Variant("(uua(iiduba(ssa{sv}))a{sv})",
                             (serial, 1, out, {})),
                None, Gio.DBusCallFlags.NONE, 5000, self._cancellable)
            log.info("layout applied: %s",
                     [(lm[5][0][0], lm[0], lm[1], round(lm[2], 3)) for lm in out])
        except GLib.Error as exc:
            if self._cancellable.is_cancelled():
                return False
            log.warning("could not apply layout (%s)", exc.message)
            if saved and exc.matches(Gio.dbus_error_quark(), Gio.DBusError.INVALID_ARGS):
                # A stale arrangement (e.g. overlapping) must not block the
                # scale from being applied next time.
                data = self._load()
                data.pop(self._key(logical), None)
                self._save(data)
            return False
        finally:
            self.applying = False
        self.restore_pending = False
        self.settled = True
        self.refresh_rect()
        return True

    def _save(self, data):
        with self._save_lock:
            if self._cancellable.is_cancelled():
                return
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(data, fh, indent=1)
            os.replace(tmp, self.path)

    def remember(self):
        """Record the current arrangement (called on MonitorsChanged)."""
        if self.applying or not (self.restore_pending or self.settled):
            return
        try:
            serial, monitors, logical, _ = self._state()
        except GLib.Error:
            return
        self._note_rect(monitors, logical)
        if self.restore_pending:
            if any(self._virtual(m[0]) for lm in logical for m in lm[5]):
                self._apply(serial, monitors, logical)
            return
        entry = {"pos": {}}
        for x, y, scale, _t, _p, mons, _props in logical:
            conn = mons[0][0]
            if self._virtual(conn):
                entry["scale"] = scale
                entry["pos"]["virtual"] = [x, y]
            else:
                entry["pos"][conn] = [x, y]
        if "scale" not in entry:
            return
        data = self._load()
        if data.get(self._key(logical)) != entry:
            data[self._key(logical)] = entry
            self._save(data)
            log.info("remembered layout: %s", entry)


# ---------------------------------------------------------------------------
# Virtual monitor + encoder
# ---------------------------------------------------------------------------

def validate_encoder_size(encoder, size):
    if encoder == "x264" and any(dimension % 2 for dimension in size):
        w, h = size
        raise ValueError(f"x264 requires even dimensions for YUV420P (got {w}x{h})")


class Capture:
    """A mutter virtual monitor and the tdcap process encoding it."""

    EXIT_TIMEOUT_S = 1
    IDR_RETRY_S = 0.05
    IDR_TIMEOUT_S = 2

    def __init__(self, bus, args, width, height, layout, on_record, on_exit, *, codec):
        self.bus = bus
        self.args = args
        self.size = (width, height)
        self.codec = codec
        self.backend = "unknown"
        self.ready = False
        self.first_keyframe_deadline = None
        self.layout = layout
        self.on_record = on_record
        self.on_exit = on_exit
        self.session = None
        self.proc = None
        self.stopped = False
        self._cmd_lock = threading.Lock()
        self._pending_idr = None
        self._reap_lock = threading.Lock()
        self._reaping_in_background = False

    def _call(self, path, iface, method, params=None, reply=None):
        return self.bus.call_sync(SC, path, iface, method, params,
                                  GLib.VariantType(reply) if reply else None,
                                  Gio.DBusCallFlags.NONE, 5000, None)

    def start(self):
        validate_encoder_size(self.args.encoder, self.size)
        self.layout.settled = False
        (self.session,) = self._call(
            "/org/gnome/Mutter/ScreenCast", SC, "CreateSession",
            GLib.Variant("(a{sv})", ({},)), "(o)")
        # cursor-mode 2 (overlay): the pointer is left out of the frames;
        # its position and image arrive as metadata and the tablet draws
        # it on top of the video, so pointer motion skips encode + decode.
        # cursor-mode 1 (embedded): the pointer is part of the picture.
        # is-platform: a monitor, not a "your screen is being shared" cast.
        (stream,) = self._call(
            self.session, SC + ".Session", "RecordVirtual",
            GLib.Variant("(a{sv})", ({
                "cursor-mode": GLib.Variant(
                    "u", 2 if self.args.cursor == "overlay" else 1),
                "is-platform": GLib.Variant("b", True),
            },)), "(o)")
        got_node = threading.Event()
        node = []

        def on_added(_c, _s, _p, _i, _sig, params):
            node.append(params[0])
            got_node.set()

        sub = self.bus.signal_subscribe(
            SC, SC + ".Stream", "PipeWireStreamAdded", stream, None,
            Gio.DBusSignalFlags.NONE, on_added)
        try:
            self._call(self.session, SC + ".Session", "Start")
            if not got_node.wait(5):
                raise RuntimeError("mutter did not provide a PipeWire node")
        finally:
            self.bus.signal_unsubscribe(sub)

        w, h = self.size
        cmd = [os.path.join(HERE, "tdcap"), "--node", str(node[0]),
               "--size", f"{w}x{h}", "--fps", str(self.args.fps),
               "--refresh", str(self.args.fps),
               "--codec", self.codec, "--encoder", self.args.encoder,
               "--rc", self.args.rc,
               "--qp", str(self.args.qp),
               "--bitrate", str(self.args.bitrate),
               "--maxrate", str(self.args.maxrate),
               "--pipe-version", CAPTURE_PIPE_VERSION]
        log.info("starting %s", " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, bufsize=0)
        try:
            os.set_blocking(self.proc.stdin.fileno(), False)
            threading.Thread(target=self._pump, name="tdcap-out",
                             daemon=True).start()
        except Exception:
            self.proc.stdout.close()
            raise

    def _pump(self):
        out = self.proc.stdout
        version_seen = False
        failed = True
        try:
            backend = read_capture_backend(out)
            version_seen = True
            self.on_record(self, pack_msg("E", backend)[:5], backend)
            while True:
                head = out.read(5)
                if not head:
                    break
                while len(head) < 5:
                    more = out.read(5 - len(head))
                    if not more:
                        raise EOFError
                    head += more
                length = struct.unpack("<I", head[1:])[0]
                body = bytearray()
                while len(body) < length:
                    chunk = out.read(length - len(body))
                    if not chunk:
                        raise EOFError
                    body += chunk
                if head[:1] == b"V":
                    if len(body) < VIDEO_HEADER.size:
                        raise ValueError("short video record from tdcap")
                    captured_us = VIDEO_HEADER.unpack_from(body)[3]
                    video = bytes(body[:13] + body[VIDEO_HEADER.size:])
                    self.on_record(self, b"V" + struct.pack("<I", len(video)), video,
                                   captured_us=captured_us)
                else:
                    self.on_record(self, head, bytes(body))
            failed = False
        except TimeoutError:
            if not self.stopped:
                if version_seen:
                    log.exception("tdcap stream timed out")
                else:
                    log.error("timed out waiting for tdcap capture pipe version %s handshake",
                              CAPTURE_PIPE_VERSION)
        except (EOFError, OSError) as exc:
            if not self.stopped:
                if version_seen:
                    log.error("tdcap data stream failed: %s", str(exc) or "truncated record")
                else:
                    log.error("tdcap closed before negotiating capture pipe version %s: %s",
                              CAPTURE_PIPE_VERSION, str(exc) or "unexpected EOF")
        except ValueError:
            log.error("incompatible or malformed tdcap stream (expected capture pipe version %s); "
                      "update tabdisplayd and tdcap together", CAPTURE_PIPE_VERSION)
        except Exception:
            log.exception("tdcap output pump failed")
        finally:
            code = None
            try:
                code = self._reap_helper(kill=failed and not self.stopped)
            except Exception:
                log.exception("could not reap tdcap")
            try:
                out.close()
            except Exception:
                log.exception("could not close tdcap stdout")
        if not self.stopped:
            if code is not None:
                log.warning("tdcap exited with status %s", code)
            self.on_exit(self)

    def _reap_helper(self, *, kill=False):
        proc = self.proc
        with self._reap_lock:
            if self._reaping_in_background:
                return proc.poll()
            if not kill:
                try:
                    return proc.wait(timeout=self.EXIT_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    log.warning("tdcap did not exit promptly; killing it")
            proc.kill()
            try:
                return proc.wait(timeout=self.EXIT_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                log.error("tdcap did not exit after SIGKILL; reaping it in the background")
                self._reaping_in_background = True
                threading.Thread(target=proc.wait, name="tdcap-reap", daemon=True).start()
                return None

    def command(self, word):
        with self._cmd_lock:
            if self.stopped:
                return
            if word != "idr":
                if self._pending_idr is None:
                    self._write_command(word)
                return
            if self._pending_idr is None and not self._write_command(word):
                ticket = self._pending_idr = object()
                self._schedule_idr(ticket, time.monotonic() + self.IDR_TIMEOUT_S)

    def _write_command(self, word):
        try:
            return self.proc.stdin.write(word.encode() + b"\n") is not None
        except (OSError, ValueError, AttributeError):
            return False

    def _schedule_idr(self, ticket, deadline):
        timer = threading.Timer(self.IDR_RETRY_S, self._retry_idr, args=(ticket, deadline))
        timer.daemon = True
        timer.start()

    def _retry_idr(self, ticket, deadline):
        with self._cmd_lock:
            if self._pending_idr is not ticket:
                return
            if time.monotonic() >= deadline or self._write_command("idr"):
                self._pending_idr = None
            else:
                self._schedule_idr(ticket, deadline)

    def cancel_idr(self):
        with self._cmd_lock:
            self._pending_idr = None

    def stop(self, *, kill=False):
        with self._cmd_lock:
            self.stopped = True
            self._pending_idr = None
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self._reap_helper(kill=kill)
            except Exception:
                log.exception("could not reap tdcap during shutdown")
        if self.session is not None:
            try:
                self._call(self.session, SC + ".Session", "Stop")
            except GLib.Error:
                pass        # session already gone (e.g. shell restarted)
            self.session = None


# ---------------------------------------------------------------------------
# Stream to one client
# ---------------------------------------------------------------------------

class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.frames = self.bytes = 0
        self.latency = []
        self.held = []
        self.encode = []
        self.rtt = []
        self.relay = []
        self.backends = set()
        self.t0 = time.monotonic()

    def report(self):
        with self.lock:
            dt = time.monotonic() - self.t0
            lat, held, enc = sorted(self.latency), self.held, self.encode
            rtt = self.rtt
            relay = self.relay
            frames, nbytes = self.frames, self.bytes
            backend = next(iter(self.backends), "unknown") if len(self.backends) <= 1 else "mixed"
            self.reset()
        if not frames:
            return None
        if DEBUG and held:
            h = sorted(held)
            log.info("tablet ms: min %.1f p10 %.1f p50 %.1f p90 %.1f max %.1f",
                     *(h[min(len(h) - 1, int(len(h) * q))] / 1000
                       for q in (0, .1, .5, .9, 1)))

        def pct(v, p):
            return v[min(len(v) - 1, int(len(v) * p))] / 1000 if v else 0.0

        return ("%.1f fps, %.1f Mbit/s | dequeue->ack ms: p50 %.1f "
                "p95 %.1f max %.1f | encode %.1f, relay %.1f, tablet %.1f, link rtt %.1f | backend %s" % (
                    frames / dt, nbytes * 8 / dt / 1e6, pct(lat, .5),
                    pct(lat, .95), pct(lat, 1.0),
                    sum(enc) / max(1, len(enc)) / 1000,
                    sum(relay) / max(1, len(relay)) / 1000,
                    sorted(held)[len(held) // 2] / 1000 if held else 0.0,
                    min(rtt) / 1000 if rtt else 0.0, backend))


class Daemon:
    # Frames sent but not yet shown. Past this the sender stops reading
    # from the encoder, which makes tdcap drop frames *before* encoding:
    # a slow link costs frame rate, never latency.
    MAX_IN_FLIGHT = 4
    SEND_TIMEOUT = 2    # seconds without progress on a socket write
    FIRST_KEYFRAME_TIMEOUT_S = 15
    LINGER = 3.0        # keep the monitor this long after a client drops

    def __init__(self, args, record_limit=None):
        self.args = args
        self.record_limit = record_limit
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        self.layout = Layout(self.bus, args.layout_file, args.scale)
        self.lock = threading.RLock()
        self.capture = None
        self.client = None
        self.client_synced = False      # has it been sent a keyframe yet?
        self.keyframe_timer = None
        self.keyframe_sending = False
        self.sprite = None              # last cursor image, for late joiners
        self.pointer = None
        self.pointer_on = False
        self.scrubber = Scrubber()
        self.input = None               # virtual touchscreen + pen
        self.pending_input_dpi = None
        self.sent = self.acked = 0
        self.capture_times = {}
        self.ack_cond = threading.Condition()
        self.send_lock = threading.Lock()
        self.linger = None
        self.stats = Stats()
        self.bus.signal_subscribe(DC, DC, "MonitorsChanged", DC_PATH, None,
                                  Gio.DBusSignalFlags.NONE,
                                  lambda *a: self._monitors_changed())

    def _monitors_changed(self):
        capture = self.capture
        if capture is not None:
            threading.Thread(target=self._remember_layout, args=(capture,),
                             daemon=True).start()

    def _remember_layout(self, capture):
        with capture.layout.lock:
            if self.capture is capture:
                capture.layout.remember()
                with self.lock:
                    if self.capture is capture:
                        self._open_input_if_ready(capture)

    def _open_input_if_ready(self, capture):
        spec = capture.layout.virtual_spec
        if self.pending_input_dpi is not None and spec:
            dpi, self.pending_input_dpi = self.pending_input_dpi, None
            self.input = inputdev.open_devices(*capture.size, dpi, spec)

    # -- records from tdcap (tdcap-out thread) ------------------------------

    def on_record(self, source, head, body, *, captured_us=0):
        kind = head[:1]
        with self.ack_cond:
            if self.capture is not source:
                return
            if kind == b"E":
                if body in (b"vaapi", b"x264"):
                    source.backend = body.decode("ascii")
                    if source.first_keyframe_deadline is None and not source.ready:
                        source.first_keyframe_deadline = time.monotonic() + self.FIRST_KEYFRAME_TIMEOUT_S
                        if self.client is not None:
                            self._arm_keyframe_deadline(source, self.client)
                return
            client = self.client
            if self.record_limit is not None and len(body) > self.record_limit:
                if kind == b"V" and not self.client_synced and not (body[12] & 1):
                    return
                if client is not None:
                    log.warning("encoder record exceeds the wire limit")
                    # Wake the client reader to drop this connection, without
                    # taking the teardown lock on the capture pump.
                    try:
                        client.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                return
            record = head + body
            if kind == b"S":
                self.sprite = record
                if len(body) > 16:
                    self._save_sprite(record)
            elif kind == b"P":
                self.pointer = record
                self._note_pointer_crossing(bool(body[8]))
        if kind == b"S":
            if DEBUG:
                log.info("sprite %s, %d bytes, %d non-transparent px",
                         struct.unpack_from("<IIii", body), len(body) - 16,
                         sum(1 for a in body[19::4] if a))
        elif kind == b"P":
            if DEBUG:
                log.info("pointer %s", struct.unpack("<iiB", body))
        if client is None:
            return
        if kind == b"V":
            ts, spent, flags = struct.unpack_from("<QIB", body)
            if not self._reserve_video_frame(source, client, bool(flags & 1), ts, captured_us):
                return
            with self.stats.lock:
                self.stats.backends.add(source.backend)
                self.stats.frames += 1
                self.stats.bytes += len(body)
                self.stats.encode.append(spent)
        if kind == b"V" and flags & 1:
            self.send(client, record, keyframe_source=source)
        else:
            self.send(client, record)
        if kind == b"V":
            with self.stats.lock:
                self.stats.backends.add(source.backend)
                self.stats.relay.append(
                    time.monotonic_ns() // 1000 - ts - spent)

    def _note_pointer_crossing(self, on):
        if on != self.pointer_on:
            # Crossing onto or off the monitor is when mutter leaves
            # a stale pointer image behind (see scrub.py). Repaint
            # once the crossing has settled.
            self.pointer_on = on
            rect = self.layout.virtual_rect
            if rect:
                self.scrubber.scrub(*rect, delay=0.12)

    def _reserve_video_frame(self, source, client, is_keyframe, ts, captured_us):
        with self.ack_cond:
            if self.capture is not source or self.client is not client:
                return False
            if not self.client_synced and not is_keyframe:
                return False
            deadline = time.monotonic() + 0.5
            while (self.sent - self.acked >= self.MAX_IN_FLIGHT
                   and self.client is client):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.ack_cond.wait(left)
            if self.capture is not source or self.client is not client:
                return False
            self.sent += 1
            if captured_us:
                if len(self.capture_times) >= 64:
                    del self.capture_times[next(iter(self.capture_times))]
                self.capture_times[ts] = captured_us
            return True

    def on_video_ack(self, captured_us):
        pass

    def send(self, client, data, *, keyframe_source=None):
        syncing = False
        try:
            with self.send_lock:
                if keyframe_source is not None:
                    with self.ack_cond:
                        if self.capture is not keyframe_source or self.client is not client:
                            return False
                        syncing = not self.client_synced
                        self.keyframe_sending = syncing
                client.sendall(data)
                if syncing:
                    with self.ack_cond:
                        if self.capture is keyframe_source and self.client is client:
                            keyframe_source.ready = True
                            self.client_synced = True
                            self.keyframe_sending = False
                            self._cancel_keyframe_deadline()
        except OSError as exc:
            if syncing:
                with self.ack_cond:
                    if self.capture is keyframe_source and self.client is client:
                        self.keyframe_sending = False
                self._keyframe_expired(keyframe_source, client, why=f"keyframe send failed: {exc}")
            else:
                self.drop_client(client, f"send failed: {exc}")
            return False
        return True

    # mutter sends the pointer image only when the pointer's shape changes,
    # never when a stream starts. A tablet that has just connected would
    # have nothing to draw until then, so the last image seen is kept (on
    # disk too: the service starts afresh on every plug) and sent first.
    def _save_sprite(self, record):
        try:
            os.makedirs(os.path.dirname(self.args.sprite_file), exist_ok=True)
            tmp = self.args.sprite_file + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(record)
            os.replace(tmp, self.args.sprite_file)
        except OSError:
            pass

    def _load_sprite(self):
        try:
            with open(self.args.sprite_file, "rb") as fh:
                record = fh.read()
        except OSError:
            return None
        if (21 < len(record) <= MAX_MSG + 5 and record[:1] == b"S" and
                struct.unpack_from("<I", record, 1)[0] == len(record) - 5):
            return record
        return None

    def on_capture_exit(self, capture):
        with self.lock:
            if self.capture is capture:
                self.teardown("encoder exited")

    # -- client handling ----------------------------------------------------

    def serve(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.args.bind, self.args.port))
        srv.listen(2)
        log.info("listening on %s:%d", self.args.bind, self.args.port)
        while True:
            conn, _addr = srv.accept()
            threading.Thread(target=self.handle_client, args=(conn,),
                             name="client", daemon=True).start()

    def handle_client(self, conn):
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # A small send buffer keeps queued-but-unsent video short; the
        # in-flight limit does the rest.
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
        # Keep blocking reads for idle clients, but bound stalled writes.
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO,
                        struct.pack("@ll", self.SEND_TIMEOUT, 0))
        try:
            conn.settimeout(5)
            kind, payload = read_msg(conn)
            if kind != "H":
                raise ConnectionError("expected hello")
            width, height, dpi, codecs = parse_hello(payload)
            codec = select_codec(self.args.codec, codecs, encoder=self.args.encoder)
            conn.settimeout(None)
        except (OSError, ConnectionError, struct.error) as exc:
            log.warning("rejected connection: %s", exc)
            conn.close()
            return
        log.info("tablet connected: %dx%d, %d dpi; selected codec %s "
                 "(requested %s, tablet mask 0x%x)",
                 width, height, dpi, codec, self.args.codec, codecs)
        if self.args.size:
            width, height = self.args.size
        try:
            capture = self._attach_client(conn, width, height, dpi, codec)
            if capture is not None:
                with capture.layout.lock:
                    if self.capture is capture:
                        capture.layout.wait_and_apply()
                    with self.lock:
                        if self.capture is capture and not self.args.no_input:
                            self._open_input_if_ready(capture)
        except Exception as exc:
            with self.lock:
                if self.client is conn:
                    log.error("could not start the display: %s", exc)
                    self.teardown("startup failed")
            conn.close()
            return

        self._read_client(conn)

    def _attach_client(self, conn, width, height, dpi, codec):
        with self.lock:
            if self.linger is not None:
                self.linger.cancel()
                self.linger = None
            if self.client is not None:
                self.drop_client(self.client, "replaced by a new connection")
            if self.capture is not None:
                if self.capture.size != (width, height):
                    self.teardown("tablet size changed")
                elif self.capture.codec != codec:
                    self.teardown("tablet codec changed")
            try:
                conn.sendall(pack_msg("C", struct.pack(
                    "<HIIB", VERSION, width, height, CODEC_IDS[codec])))
                with self.ack_cond:
                    # An empty image means "hidden" and is not worth replaying.
                    if self.sprite is None or len(self.sprite) <= 21:
                        self.sprite = self._load_sprite()
                    for cached in (self.sprite, self.pointer):
                        if cached:
                            conn.sendall(cached)
                    capture = self.capture
                    expired = (capture is not None and not capture.ready
                               and capture.first_keyframe_deadline is not None
                               and time.monotonic() >= capture.first_keyframe_deadline)
                    if not expired:
                        self._publish_client(conn)
                if expired:
                    why = "first-keyframe timeout: tdcap did not deliver a keyframe in time"
                    log.error("%s", why)
                    self.teardown(why, kill=True)
                    with self.ack_cond:
                        self._publish_client(conn)
                if self.capture is None:
                    capture = Capture(self.bus, self.args, width, height,
                                      self.layout, self.on_record,
                                      self.on_capture_exit, codec=codec)
                    with self.ack_cond:
                        self.capture = capture
                    capture.start()
                    if not self.args.no_input:
                        self.pending_input_dpi = dpi
                    return capture
                else:
                    with self.ack_cond:
                        if not self.client_synced:
                            self._arm_keyframe_deadline(self.capture, conn)
                    self.capture.command("idr")
            except Exception as exc:
                log.error("could not start the display: %s", exc)
                self.teardown("startup failed")
                raise

    def _publish_client(self, conn):
        self.sent = self.acked = 0
        self.capture_times.clear()
        self.client_synced = False
        self.keyframe_sending = False
        self.client = conn
        if self.capture is None:
            self.pointer = None

    def _read_client(self, conn):
        try:
            while True:
                kind, payload = read_msg(conn)
                if kind == "A" and len(payload) >= 12:
                    ts, held = struct.unpack_from("<QI", payload)
                    now = time.monotonic_ns() // 1000
                    with self.ack_cond:
                        if self.client is not conn:
                            break
                        self.on_video_ack(self.capture_times.pop(ts, 0))
                        self.acked += 1
                        self.ack_cond.notify_all()
                        with self.stats.lock:
                            if self.capture is not None:
                                self.stats.backends.add(self.capture.backend)
                            self.stats.latency.append(now - ts)
                            self.stats.held.append(held)
                elif kind in "FN":
                    devices = self.input
                    if devices is not None:
                        devices.handle(kind, payload)
                elif kind == "T" and len(payload) >= 8:
                    sent_at = struct.unpack_from("<Q", payload)[0]
                    with self.ack_cond:
                        if self.client is not conn:
                            break
                        with self.stats.lock:
                            if self.capture is not None:
                                self.stats.backends.add(self.capture.backend)
                            self.stats.rtt.append(time.monotonic_ns() // 1000 - sent_at)
        except (OSError, ConnectionError):
            pass
        self.drop_client(conn, "connection closed")

    def drop_client(self, conn, why):
        with self.lock:
            if self.client is not conn:
                try:
                    conn.close()
                except OSError:
                    pass
                return
            log.info("tablet disconnected (%s)", why)
            with self.ack_cond:
                self.client = None
                self._cancel_keyframe_deadline()
                self.ack_cond.notify_all()
            if self.capture is not None:
                self.capture.cancel_idr()
            if self.input is not None:
                try:
                    self.input.release_all()    # no finger left held down
                except OSError:
                    log.exception("could not release tablet input")
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                log.exception("could not close tablet connection")
            # The app reconnects within a second after a hiccup; removing
            # the monitor at once would throw every window back to the
            # laptop for nothing.
            self.linger = threading.Timer(self.LINGER, self._linger_expired)
            self.linger.daemon = True
            self.linger.start()

    def _linger_expired(self):
        with self.lock:
            if self.client is None:
                self.teardown("no client")

    def _cancel_keyframe_deadline(self):
        if self.keyframe_timer is not None:
            self.keyframe_timer.cancel()
            self.keyframe_timer = None

    def _arm_keyframe_deadline(self, capture, client):
        if capture.ready:
            timeout = Capture.IDR_TIMEOUT_S
        elif capture.first_keyframe_deadline is not None:
            timeout = max(0.0, capture.first_keyframe_deadline - time.monotonic())
        else:
            return  # The capture pump enforces the handshake deadline.
        self.keyframe_timer = threading.Timer(timeout, self._keyframe_expired, args=(capture, client))
        self.keyframe_timer.daemon = True
        self.keyframe_timer.start()

    def _keyframe_expired(self, capture, client, *, why=None):
        if why is None:
            phase = "reconnect-keyframe" if capture.ready else "first-keyframe"
            why = f"{phase} timeout: tdcap did not deliver a keyframe in time"
        self.teardown(why, unsynced=(capture, client))

    def teardown(self, why, *, unsynced=None, kill=False):
        with self.lock:
            with self.ack_cond:
                if unsynced is not None:
                    # Defer to an in-progress write: SO_SNDTIMEO catches stalls,
                    # but does not bound a send that keeps making progress.
                    capture, client = unsynced
                    if (self.capture is not capture or self.client is not client
                            or self.client_synced or self.keyframe_sending):
                        return
                capture, self.capture = self.capture, None
                client, self.client = self.client, None
                self._cancel_keyframe_deadline()
                self.pointer = None
                self.ack_cond.notify_all()
            if unsynced is not None:
                log.error("%s", why)
            if capture is not None and capture.layout is self.layout:
                capture.layout.cancel()
                self.layout = Layout(self.bus, self.args.layout_file, self.args.scale)
            if self.linger is not None:
                self.linger.cancel()
                self.linger = None
            self.pending_input_dpi = None
            devices, self.input = self.input, None
            if devices is not None:
                try:
                    devices.close()
                except OSError:
                    log.exception("could not close virtual input devices")
            if client is not None:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    client.close()
                except OSError:
                    log.exception("could not close tablet connection")
            if capture is not None:
                log.info("removing the virtual monitor (%s)", why)
                if unsynced is not None or kill:
                    capture.stop(kill=True)
                else:
                    capture.stop()

    # -- housekeeping -------------------------------------------------------

    def stats_loop(self):
        tick = 0
        while True:
            time.sleep(1)
            with self.ack_cond:
                client = self.client
            if client is not None:
                self.send(client, pack_msg("T", struct.pack(
                    "<Q", time.monotonic_ns() // 1000)))
            tick += 1
            if tick % 5:
                continue
            line = self.stats.report()
            if line:
                with self.ack_cond:
                    flight = self.sent - self.acked
                log.info("%s | in flight %d", line, flight)
                capture = self.capture
                if capture is not None:
                    capture.command("stat")

    def idle_loop(self):
        """Ask for one more frame shortly after the screen stops changing.

        Capture is damage-driven: when nothing changes, nothing is sent.
        Under rate control the last frame of a burst can be the worst one,
        and it would then sit on screen indefinitely; one or two repeats
        let the encoder spend its idle budget on sharpening it. Pointless
        for constant-QP encoding, so only done otherwise.
        """
        if self.args.rc == "cqp":
            return
        last_frames, quiet, topped = -1, 0, 0
        while True:
            time.sleep(0.1)
            with self.ack_cond:
                sent = self.sent
                client = self.client
            capture = self.capture
            if capture is None or client is None:
                last_frames, quiet, topped = -1, 0, 0
                continue
            if sent != last_frames and topped == 0:
                last_frames, quiet = sent, 0
                continue
            if quiet is None:
                continue
            quiet += 1
            if sent != last_frames:         # our own top-up frame arrived
                last_frames = sent
                if topped >= 3:
                    topped, quiet = 0, None   # done until real motion
                    continue
            if quiet >= 2 and topped < 3:
                capture.command("refine")
                topped += 1
                quiet = 0


# ---------------------------------------------------------------------------
# adb: keep the tablet wired up while it is plugged in
# ---------------------------------------------------------------------------

class Adb:
    def __init__(self, args, daemon):
        self.args = args
        self.daemon = daemon

    def _adb(self, *cmd, timeout=10):
        base = ["adb"]
        if self.args.serial:
            base += ["-s", self.args.serial]
        return subprocess.run(base + list(cmd), capture_output=True,
                              text=True, timeout=timeout)

    def _on_usb(self):
        """Is the tablet on the bus at all? Costs a few file reads, where
        asking adb costs a process; unknown serial means "assume so"."""
        if not self.args.serial:
            return True
        for path in glob.glob("/sys/bus/usb/devices/*/serial"):
            try:
                with open(path) as fh:
                    if fh.read().strip() == self.args.serial:
                        return True
            except OSError:
                pass
        return False

    def _state(self):
        if not self._on_usb():
            return "absent"
        try:
            return self._adb("get-state", timeout=5).stdout.strip()
        except (subprocess.TimeoutExpired, OSError):
            return ""

    def bring_up(self):
        port = str(self.args.port)
        if self._adb("reverse", "tcp:7070", "tcp:" + port).returncode != 0:
            return False
        # Wake the screen (a no-op when it is already on), then put the
        # receiver in front. FLAG_SHOW_WHEN_LOCKED in the app lets it draw
        # over a lock screen, as a monitor would.
        self._adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        r = self._adb("shell", "am", "start", "-n", ACTIVITY)
        if r.returncode != 0 or "Error" in r.stdout + r.stderr:
            log.warning("could not start the app: %s",
                        (r.stdout + r.stderr).strip())
            return False
        log.info("tablet is up: adb reverse armed, app started")
        return True

    def loop(self):
        up = False
        fails = 0
        next_reverse_warning = 0
        while True:
            state = self._state()
            if state == "device":
                fails = 0
                try:
                    if not up:
                        up = self.bring_up()
                    else:
                        rules = self._adb("reverse", "--list")
                        if rules.returncode:
                            now = time.monotonic()
                            if now >= next_reverse_warning:
                                log.warning("adb reverse --list failed (exit %d): %s",
                                            rules.returncode, rules.stderr.strip())
                                next_reverse_warning = now + 10
                        elif not any(line.split()[-2:] ==
                                     ["tcp:7070", f"tcp:{self.args.port}"]
                                     for line in rules.stdout.splitlines()):
                            up = False
                            continue
                except (subprocess.TimeoutExpired, OSError) as exc:
                    log.warning("could not check or set up adb reverse: %s", exc)
            else:
                if up:
                    log.info("tablet unplugged")
                    self.daemon.teardown("tablet unplugged")
                up = False
                fails = fails + 1 if state != "absent" else 0
                if fails == 8:
                    # A device that enumerates on USB but never reaches
                    # "device" is usually a wedged adb server.
                    log.warning("adb cannot see the tablet (state %r); "
                                "restarting the adb server", state)
                    subprocess.run(["adb", "kill-server"],
                                   capture_output=True)
            time.sleep(1.0 if up else 0.5)


def parse_size(value):
    try:
        w, h = (int(n) for n in value.split("x"))
        if valid_size(w, h):
            return w, h
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected WxH with dimensions in 128..4096")


def build_parser():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, default=7070)
    p.add_argument("--bind", default="127.0.0.1",
                   help="listen address; loopback is all adb reverse needs "
                        "and the stream is unauthenticated")
    p.add_argument("--serial", default=os.environ.get("ADB_SERIAL"),
                   help="adb serial of the tablet (default: the only device)")
    p.add_argument("--no-adb", action="store_true",
                   help="do not manage adb reverse / app launch")
    p.add_argument("--codec", choices=CODEC_IDS, default="h264")
    p.add_argument("--encoder", choices=["auto", "vaapi", "x264"],
                   default="auto",
                   help="auto tries VAAPI then x264 for H.264; HEVC needs VAAPI")
    p.add_argument("--cursor", choices=["overlay", "embedded"],
                   default="overlay",
                   help="overlay: the tablet draws the pointer itself, so it "
                        "tracks the mouse without video latency. embedded: "
                        "the pointer is part of the video.")
    p.add_argument("--no-input", action="store_true",
                   help="do not create the virtual touchscreen and pen")
    p.add_argument("--rc", choices=["cqp", "vbr", "cbr"], default="cqp")
    p.add_argument("--qp", type=int, default=24)
    p.add_argument("--bitrate", type=int, default=20000, help="kbit/s")
    p.add_argument("--maxrate", type=int, default=40000, help="kbit/s")
    p.add_argument("--fps", type=int, default=60,
                   help="refresh rate of the virtual monitor and of the "
                        "stream; match the tablet's panel")
    p.add_argument("--size", type=parse_size,
                   help="WxH of the virtual monitor instead of the tablet's "
                        "native size; the tablet scales it to fit")
    p.add_argument("--scale", type=float, default=1.75,
                   help="display scale used until one is set in Settings")
    p.add_argument("--sprite-file", default=os.path.join(
        os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
        "tabdisplay", "pointer.bin"), help=argparse.SUPPRESS)
    p.add_argument("--layout-file", default=os.path.join(
        os.environ.get("XDG_CONFIG_HOME",
                       os.path.expanduser("~/.config")),
        "tabdisplay", "layout.json"))
    return p


def main():
    parser = build_parser()
    args = parser.parse_args()
    if args.encoder == "x264" and args.codec != "h264":
        parser.error("--encoder x264 requires --codec h264")
    if args.size:
        try:
            validate_encoder_size(args.encoder, args.size)
        except ValueError as exc:
            parser.error(str(exc))
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-5s %(message)s")
    daemon = Daemon(args, record_limit=MAX_MSG)
    for target in (daemon.serve, daemon.stats_loop, daemon.idle_loop):
        threading.Thread(target=target, daemon=True).start()
    if not args.no_adb:
        threading.Thread(target=Adb(args, daemon).loop, daemon=True).start()

    loop = GLib.MainLoop()

    def quit_(*_):
        loop.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 15, quit_)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 2, quit_)
    try:
        loop.run()
    finally:
        daemon.teardown("daemon stopping")
    return 0


if __name__ == "__main__":
    sys.exit(main())
