#!/usr/bin/env python3
"""Guide a one-time tabdisplay verification on the laptop and tablet."""
import argparse
import ast
import fcntl
import json
import os
import platform
import re
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
PYTHON = "/usr/bin/python3"
PORT = 7070
APP = "com.tabdisplay"
ACTIVITY = APP + "/.DisplayActivity"
MAX_RECORD = 8 * 1024 * 1024
NUMBER = r"(\d+\.\d)"
STATS = re.compile((
    r"(?<![\d.-]){n} fps, {n} Mbit/s \| capture->on-screen ms: "
    r"p50 {n} p95 {n} max {n} \| encode {n}, relay {n}, tablet {n}, link rtt {n}(?=\s|$)"
).format(n=NUMBER))


@dataclass(frozen=True)
class StatsSample:
    fps: float
    mbit_s: float
    p50_ms: float
    p95_ms: float
    max_ms: float
    encode_ms: float
    relay_ms: float
    tablet_ms: float
    link_rtt_ms: float


@dataclass
class CheckOutcome:
    number: int
    id: str
    status: str
    detail: str = ""
    note: str = ""
    artifacts: list[str] = field(default_factory=list)
    screenshots: list[str] = field(default_factory=list)
    stats: list[StatsSample] = field(default_factory=list)
    measurements: dict = field(default_factory=dict)


@dataclass
class RunReport:
    machine: dict
    artifacts_dir: str
    outcomes: list[CheckOutcome] = field(default_factory=list)

    @classmethod
    def load(cls, path):
        data = json.loads(path.read_text())
        outcomes = []
        for item in data["outcomes"]:
            item["stats"] = [StatsSample(**sample) for sample in item["stats"]]
            outcomes.append(CheckOutcome(**item))
        return cls(data["machine"], data["artifacts_dir"], outcomes)

    def save(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(asdict(self), stream, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class CheckSpec:
    number: int
    id: str
    category: str
    title: str
    run: Callable


def parse_stats(text: str) -> list[StatsSample]:
    return [StatsSample(*map(float, match.groups())) for match in STATS.finditer(text)]


def benchmark_measurements(samples: list[StatsSample]) -> dict:
    if not samples:
        return {}
    return {"fps": min(s.fps for s in samples), "p50_ms": max(s.p50_ms for s in samples),
            "p95_ms": max(s.p95_ms for s in samples), "max_ms": max(s.max_ms for s in samples),
            "all_windows_acknowledged": all(s.p50_ms > 0 and s.p95_ms > 0 for s in samples)}


def meets_baseline(measurements: dict) -> bool:
    return bool(measurements and measurements.get("all_windows_acknowledged", True)
                and measurements["fps"] >= 60.0
                and 0 < measurements["p50_ms"] <= 41.0
                and 0 < measurements["p95_ms"] <= 57.0)


def selected_checks(only, first, outcomes):
    complete = {(item.number, item.id) for item in outcomes if item.status in {"pass", "fail"}}
    return [spec for spec in CHECKS if spec.number >= first
            and (only is None or spec.number in only)
            and (spec.number, spec.id) not in complete]


class QuitRun(Exception):
    pass


class CheckSkipped(Exception):
    pass


class Runner:
    def command(self, *args, cwd=ROOT, timeout=15):
        return subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)

    @contextmanager
    def process(self, args, log):
        with log.open("wb") as output, subprocess.Popen(
            args, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        ) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                        output.write(b"\nhwcheck: process group required SIGKILL\n")


def text_output(result):
    return result.stdout.decode(errors="replace").strip()


def select_serial(runner, preferred):
    if preferred:
        return preferred
    try:
        result = runner.command("adb", "devices")
    except (OSError, subprocess.TimeoutExpired):
        return None
    devices = [fields[0] for line in text_output(result).splitlines()
               if len(fields := line.split()) == 2 and fields[1] == "device"]
    if len(devices) == 1:
        return devices[0]
    return None


def adb_args(serial, *args):
    return ("adb", "-s", serial, *args)


def fact(runner, *args):
    try:
        result = runner.command(*args)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return text_output(result) if result.returncode == 0 else None


def machine_facts(runner, serial):
    try:
        os_name = platform.freedesktop_os_release().get("PRETTY_NAME", platform.system())
    except OSError:
        os_name = platform.system()
    try:
        result = runner.command(PYTHON, "host/preflight.py", "--json", timeout=60)
        checks = json.loads(text_output(result))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        checks = []
    return {
        "os": os_name,
        "kernel": platform.release(),
        "gnome_shell": fact(runner, "gnome-shell", "--version"),
        "session_type": os.environ.get("XDG_SESSION_TYPE"),
        "git_branch": fact(runner, "git", "branch", "--show-current"),
        "git_commit": fact(runner, "git", "rev-parse", "HEAD"),
        "preflight": checks,
        "preflight_summary": {s: sum(c["status"] == s for c in checks) for s in ("PASS", "WARN", "FAIL")},
        "tablet": {key: fact(runner, *adb_args(serial, "shell", "getprop", prop))
                   for key, prop in (("model", "ro.product.model"), ("release", "ro.build.version.release"),
                                     ("api", "ro.build.version.sdk"))} if serial else None,
    }


@contextmanager
def prevent_udev_restart(runner, name, say):
    service = ("systemctl", "--user")
    if fact(runner, *service, "show", "--property=LoadState", "--value", name) != "loaded":
        yield
        return
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    require(runtime, "XDG_RUNTIME_DIR is needed to temporarily inhibit tabdisplay.service during USB hotplug")
    dropins = Path(runtime) / "systemd" / "user" / (name + ".d")
    dropins.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=dropins, prefix="90-hwcheck-",
                                     suffix=".conf", delete=False) as guard:
        guard.write(f"[Service]\nExecCondition=/usr/bin/test ! -d /proc/{os.getpid()}\n")
    try:
        success(runner.command(*service, "daemon-reload"), "Could not inhibit service restarts")
        yield
    finally:
        Path(guard.name).unlink(missing_ok=True)
        if fact(runner, *service, "daemon-reload") is None:
            say("Could not reload systemd after removing the restart guard; run systemctl --user daemon-reload.")


@contextmanager
def paused_service(runner, say):
    service, name = ("systemctl", "--user"), "tabdisplay.service"
    active = fact(runner, *service, "is-active", name) == "active"
    stopped = False
    try:
        with prevent_udev_restart(runner, name, say):
            if active:
                say("Stopping active tabdisplay.service; it will be restarted on exit.")
                success(runner.command(*service, "stop", name), "Could not stop tabdisplay.service")
                stopped = True
            yield
    finally:
        if stopped and fact(runner, *service, "start", name) is None:
            say("Could not restart tabdisplay.service. Reconnect the tablet or start it manually.")


class CheckSession:
    def __init__(self, spec, directory, serial, runner, ask, say):
        self.spec, self.directory, self.serial = spec, directory, serial
        self.runner, self.ask, self.say = runner, ask, say
        self.screenshots = []
        self.measurements = {}

    def ready(self, prompt):
        response = self.ask(prompt + " [Enter when ready, s skip, q quit] ").strip().lower()
        if response == "q":
            raise QuitRun
        if response == "s":
            raise CheckSkipped("Skipped at the readiness prompt.")

    def judge(self, question):
        while True:
            response = self.ask(question + " [p]ass / [f]ail / [s]kip / [q]uit (optional note) ").strip()
            key, _, note = response.partition(" ")
            if key.lower() == "q":
                raise QuitRun
            if key.lower() in {"p", "f", "s"}:
                return {"p": "pass", "f": "fail", "s": "skip"}[key.lower()], note.strip()

    def tablet(self):
        if not self.serial:
            raise CheckSkipped("No unique authorized tablet; attach it and resume, or pass --serial.")

    def command(self, name, *args, cwd=ROOT, timeout=15):
        result = self.runner.command(*args, cwd=cwd, timeout=timeout)
        (self.directory / f"{name}.log").write_bytes(result.stdout + result.stderr)
        return result

    def adb(self, name, *args, **kwargs):
        self.tablet()
        return self.command(name, *adb_args(self.serial, *args), **kwargs)

    def screenshot(self, name):
        self.tablet()
        result = self.runner.command(*adb_args(self.serial, "exec-out", "screencap", "-p"))
        if result.returncode or not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
            raise OSError(f"ADB did not produce a PNG for {name}")
        path = self.directory / "screenshots" / f"{name}.png"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(result.stdout)
        self.screenshots.append(str(path.relative_to(self.directory.parent)))

    @contextmanager
    def daemon(self, name="daemon", *options, local=False, trace="", layout_name="layout.json"):
        if not local:
            self.tablet()
        command = ([PYTHON, str(Path(__file__).resolve()), "_trace_daemon", trace, str(self.directory)]
                   if trace else [PYTHON, "host/tabdisplayd.py"])
        command += ["--no-adb", "--no-input"] if local else ["--serial", self.serial]
        log = self.directory / f"{name}.log"
        layout = self.directory / layout_name
        with self.runner.process([*command, *options, "--layout-file", str(layout)], log) as proc:
            self.wait(log, "listening on 127.0.0.1:7070", process=proc)
            yield log
        if proc.returncode:
            raise OSError(f"Daemon exited with status {proc.returncode}; see {log.name}")

    def wait(self, log, pattern, offset=0, timeout=20, process=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            match = re.search(pattern, read_log(log)[offset:])
            if match:
                return match
            if process is not None and process.poll() is not None:
                break
            time.sleep(0.1)
        raise OSError(f"No evidence of {pattern!r} in {log.name} within {timeout}s")


def read_log(path):
    return path.read_text(errors="replace")


def require(condition, detail):
    if not condition:
        raise OSError(detail)


def success(result, detail):
    require(result.returncode == 0, detail)
    return text_output(result)


def trace_daemon(mode, directory):
    """Instrument just this daemon subprocess; the installed daemon is unchanged."""
    if mode == "cursor":
        os.environ["TABDISPLAY_DEBUG"] = "1"
    sys.path.insert(0, str(ROOT / "host"))
    import tabdisplayd as td

    class HeldVideoPipe:
        def __init__(self, pipe, release):
            self.pipe, self.release = pipe, release
            self.capacity = fcntl.fcntl(pipe, fcntl.F_GETPIPE_SZ)
            self.held = False

        def read(self, size):
            if self.held:
                self.release.wait()
            data = self.pipe.read(size)
            if (size == 5 and len(data) == 5 and data[:1] == b"V"
                    and int.from_bytes(data[1:], "little") > self.capacity
                    and (directory / "hold-pipe").exists() and not self.release.is_set()):
                self.held = True
                td.log.info("hwcheck: video record exceeds pipe capacity; holding its body read")
            return data

    class TracedCapture(td.Capture):
        def __init__(self, *args):
            super().__init__(*args)
            self.release = threading.Event()

        def _pump(self):
            if mode == "midwrite":
                self.proc.stdout = HeldVideoPipe(self.proc.stdout, self.release)
            super()._pump()

        def command(self, word):
            super().command(word)
            if word == "refine":
                td.log.info("hwcheck: requested idle refinement")

        def stop(self):
            proc = self.proc
            if proc is not None:
                kill = proc.kill

                def log_kill():
                    td.log.error("hwcheck: tdcap kill fallback")
                    kill()

                proc.kill = log_kill
            try:
                super().stop()
            finally:
                self.release.set()
            if proc is not None:
                td.log.info("hwcheck: tdcap exit after EOF: %s", proc.poll())

    class SmallSendBuffer:
        def __init__(self, conn):
            self.conn = conn

        def setsockopt(self, level, option, value):
            if (level, option) == (socket.SOL_SOCKET, socket.SO_SNDBUF):
                value = 2048
            self.conn.setsockopt(level, option, value)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    class LateLayout(td.Layout):
        def wait_and_apply(self, timeout=5.0):
            real_state = self._state

            def without_virtual():
                serial, monitors, logical, props = real_state()
                return serial, monitors, [lm for lm in logical
                                          if not any(self._virtual(m[0]) for m in lm[5])], props

            self._state = without_virtual
            try:
                return super().wait_and_apply(timeout)
            finally:
                del self._state

    class TracedDaemon(td.Daemon):
        def handle_client(self, conn):
            super().handle_client(SmallSendBuffer(conn) if mode == "stalled-write" else conn)

    td.Capture = TracedCapture
    td.Daemon = TracedDaemon
    if mode == "late-layout":
        td.Layout = LateLayout
    del sys.argv[1:4]
    return td.main()


def wait_stream(ctx, log, offset=0):
    return ctx.wait(log, r"capture->on-screen ms: p50 (?!0\.0 )\d+\.\d", offset, timeout=25)


def restart_app(ctx, label):
    success(ctx.adb(label + "-stop", "shell", "am", "force-stop", APP), "Could not stop the app")
    launch_app(ctx, label + "-start")


def launch_app(ctx, label):
    out = success(ctx.adb(label, "shell", "am", "start", "-n", ACTIVITY), "Could not start the app")
    require("Error" not in out, "Android could not start the receiver app")


def logcat(ctx, label, since=None, *, diagnostics=False):
    selected = ("-T", shlex.quote(since)) if since else ("-t", "150")
    buffers = ("-b", "main", "-b", "system", "-b", "crash", "-b", "events") if diagnostics else ()
    tags = ("AndroidRuntime:E", "ActivityManager:I", "am_anr:I", "am_crash:I") if diagnostics else ()
    return success(ctx.adb(label, "shell", "logcat", "-d", *buffers, *selected,
                           "-s", "tabdisplay:V", *tags, "'*:S'"),
                   "Could not capture Android logcat")


def tablet_time(ctx, label):
    # logcat -T accepts the tablet's wall clock in this format.
    out = success(ctx.adb(label, "shell", "date", "'+%m-%d %H:%M:%S.%N'"),
                  "Could not read the tablet clock")
    stamp = re.match(r"\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", out)
    require(stamp is not None, "Android did not report the expected clock format")
    return stamp[0]


def fakeclient(ctx, label, seconds="5", size="2560x1600"):
    output = success(ctx.command(label, PYTHON, "bench/fakeclient.py", seconds, size, timeout=25),
                     f"Fake client failed; see {label}.log")
    require("first frame is a keyframe: True" in output, "Fake client did not receive a keyframe")


def motion(ctx, label, seconds):
    result = ctx.command(label, PYTHON, "bench/motion.py", "meta", str(seconds), timeout=seconds + 15)
    out = success(result, "Motion benchmark failed")
    require("meta" in out.lower() and b"no monitor matched" not in result.stderr,
            "Motion benchmark did not find the virtual monitor")


def hello(version=5, width=2560, height=1600):
    return struct.pack("<cI4sHIIII", b"H", 22, b"TABD", version, width, height, 244, 3)


def connect_peer(receive_buffer=None):
    peer = socket.socket()
    try:
        peer.settimeout(10)
        if receive_buffer is not None:
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        peer.connect(("127.0.0.1", PORT))
    except BaseException:
        peer.close()
        raise
    return peer


def record(kind, payload):
    return struct.pack("<cI", kind, len(payload)) + payload


def read_record(stream):
    head = stream.read(5)
    require(len(head) == 5, "Peer closed before a record arrived")
    kind, length = struct.unpack("<cI", head)
    require(length <= MAX_RECORD, "Peer advertised an oversized record")
    body = stream.read(length)
    require(len(body) == length, "Peer closed inside a record")
    return kind, body


def serve_tablet(ctx, label, exchange):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", PORT))
        listener.listen(2)
        listener.settimeout(20)
        success(ctx.adb(label + "-reverse", "reverse", "tcp:7070", "tcp:7070"),
                "Could not arm adb reverse")
        try:
            restart_app(ctx, label)
            return exchange(listener)
        finally:
            ctx.adb(label + "-remove-reverse", "reverse", "--remove", "tcp:7070")


@contextmanager
def accepted_tablet(listener):
    peer, _ = listener.accept()
    with peer, peer.makefile("rb") as stream:
        peer.settimeout(20)
        kind, payload = read_record(stream)
        require(kind == b"H" and payload[:6] == b"TABD\x05\x00", "Expected Android's v5 hello")
        yield peer, stream


def check_repeated_eof(ctx):
    with ctx.daemon(local=True, trace="midwrite") as log:
        for index in (1, 2):
            offset = len(read_log(log))
            fakeclient(ctx, f"idle-peer-{index}")
            ctx.wait(log, r"tdcap exit after EOF: 0", offset)
        for index in (1, 2):
            offset = len(read_log(log))
            peer_log = ctx.directory / f"midwrite-peer-{index}.log"
            motion_log = ctx.directory / f"midwrite-motion-{index}.log"
            arm = ctx.directory / "hold-pipe"
            with ctx.runner.process([PYTHON, "bench/fakeclient.py", "30"], peer_log):
                wait_stream(ctx, log, offset)
                arm.touch()
                try:
                    with ctx.runner.process([PYTHON, "bench/motion.py", "meta", "15"], motion_log):
                        ctx.wait(log, "holding its body read", offset)
                finally:
                    arm.unlink(missing_ok=True)
            ctx.wait(log, r"tdcap exit after EOF: 0", offset)
        fakeclient(ctx, "recovery-peer")
    require("kill fallback" not in read_log(log), "tdcap needed the kill fallback")
    return "Two idle EOFs and two EOFs with blocked video writes; daemon delivered a new keyframe after recovery."


def clean_capture_shutdown(log):
    return "tdcap exit after EOF: 0" in log and "tdcap kill fallback" not in log


def check_clean_shutdown(ctx):
    with ctx.daemon(local=True, trace="shutdown") as log:
        fakeclient(ctx, "peer")
        started = ctx.wait(log, r"starting .*tdcap --node (\d+) ")
    require(clean_capture_shutdown(read_log(log)), "No clean tdcap exit before kill fallback")
    require(ctx.command("tdcap-processes", "pgrep", "-x", "tdcap").returncode == 1,
            "tdcap is still running or pgrep failed")
    nodes = success(ctx.command("pipewire-nodes", "pw-cli", "ls", "Node"), "Could not list PipeWire nodes")
    node = started.group(1)
    require(not re.search(rf"^\s*id {node},|(?:node|media)\.name = \"tabdisplay\"", nodes, re.M),
            "The capture PipeWire node is still present")
    return "tdcap exited with status 0 before fallback; no tdcap process or capture node remains."


def check_codecs_dmabuf(ctx):
    for codec in ("h264", "hevc"):
        with ctx.daemon(codec, "--codec", codec, local=True) as log:
            fakeclient(ctx, f"{codec}-peer")
            ctx.wait(log, r"tdcap: format .* modifier 0x[0-9a-f]+", timeout=5)
    return "H.264 and HEVC negotiated DRM modifiers and each delivered a keyframe."


def check_cursor(ctx):
    with ctx.daemon(trace="cursor") as log:
        wait_stream(ctx, log)
        ctx.ready("Move the cursor onto the tablet over light and dark content. Inspect transparent edges and click alignment.")
        ctx.ready("Move the cursor off the tablet so it is hidden. Leave the mouse still.")
        restart_app(ctx, "hidden-reconnect")
        ctx.ready("Check the cursor is still hidden after reconnect. Move it back in and out to verify show/hide.")
    return ctx.judge("Were alpha, hotspot, visibility, and the hidden reconnect all correct?")


def check_reconnect(ctx):
    with ctx.daemon() as log:
        wait_stream(ctx, log)
        first = ctx.wait(log, r"tablet connected: (\d+)x(\d+)")
        same_offset = len(read_log(log))
        restart_app(ctx, "same-size")
        ctx.wait(log, f"tablet connected: {first[1]}x{first[2]}", same_offset)
        wait_stream(ctx, log, same_offset)
        require("starting " not in read_log(log)[same_offset:], "Same-size reconnect restarted capture")
        success(ctx.adb("changed-size-stop", "shell", "am", "force-stop", APP), "Could not stop app")
        new_size = "1920x1080" if first.groups() == ("1280", "720") else "1280x720"
        offset = len(read_log(log))
        fakeclient(ctx, "changed-size-peer", size=new_size)
        ctx.wait(log, "removing the virtual monitor \\(tablet size changed\\)", offset)
        ctx.wait(log, rf"starting .* --size {new_size} ", offset)
        offset = len(read_log(log))
        launch_app(ctx, "restore-app")
        ctx.wait(log, f"tablet connected: {first[1]}x{first[2]}", offset)
        wait_stream(ctx, log, offset)
    return "Tablet reconnected at the same size without restarting capture; a changed-size peer restarted capture and got a keyframe."


def check_idle_stall(ctx):
    with ctx.daemon("idle") as log:
        wait_stream(ctx, log)
        ctx.ready("Leave the tablet and mouse idle. The script will check the connection after 30 seconds.")
        offset = len(read_log(log))
        time.sleep(30)
        require(not re.search(r"tablet disconnected|send failed|tablet unplugged|tablet connected", read_log(log)[offset:]),
                "The tablet disconnected during the idle window")
    with ctx.daemon("stall", local=True, trace="stalled-write") as log:
        with connect_peer(receive_buffer=1024) as peer:
            peer.sendall(hello())
            ctx.wait(log, r"send failed: .*?(?:Resource temporarily unavailable|timed out)", timeout=20)
        fakeclient(ctx, "stalled-write-recovery")
    return "Tablet stayed connected for 30 seconds idle; a non-reading peer timed out and a new peer recovered."


def layout_matches(saved, applied):
    positions = {("virtual" if name.startswith("Meta-") else name): [x, y]
                 for name, x, y, _scale in applied}
    scales = [scale for name, _x, _y, scale in applied if name.startswith("Meta-")]
    physical = ",".join(sorted(name for name in positions if name != "virtual"))
    entry = saved.get(physical)
    return bool(entry and positions == entry.get("pos") and scales == [round(entry.get("scale", 0), 3)])


def check_hotplug(ctx):
    path = ctx.directory / "layout-hotplug.json"
    with ctx.daemon(layout_name=path.name) as log:
        wait_stream(ctx, log)
        offset = len(read_log(log))
        ctx.ready("In Settings → Displays, move the virtual monitor to a different position and apply.")
        ctx.wait(log, "remembered layout:", offset)
        saved = json.loads(path.read_text())
        (ctx.directory / "saved-layout.json").write_text(json.dumps(saved, indent=2) + "\n")
        offset = tablet_hotplug(ctx, log)
        applied = ctx.wait(log, r"layout applied: (\[.*\])", offset)
        require(layout_matches(saved, ast.literal_eval(applied[1])), f"Restored layout differs from {path.name}")
    return "Unplug removed the monitor; reconnect restored the saved position and scale."


def tablet_hotplug(ctx, log):
    offset = len(read_log(log))
    ctx.ready("Unplug the USB data cable from the tablet.")
    ctx.wait(log, "tablet unplugged", offset)
    ctx.wait(log, r"removing the virtual monitor \(tablet unplugged\)", offset)
    offset = len(read_log(log))
    ctx.ready("Plug the USB data cable back in.")
    ctx.wait(log, "tablet is up: adb reverse armed", offset)
    ctx.wait(log, "tablet connected:", offset)
    wait_stream(ctx, log, offset)
    return offset


def check_input(ctx):
    for branch, trace in (("startup", ""), ("late", "late-layout")):
        with ctx.daemon(branch, trace=trace) as log:
            if trace:
                ctx.wait(log, "virtual monitor did not appear in the layout", timeout=25)
                if "touch and pen devices created" not in read_log(log):
                    ctx.ready("The startup deadline was forced. Apply a display arrangement change to trigger MonitorsChanged.")
            ctx.wait(log, "touch and pen devices created")
            with ctx.runner.process([PYTHON, "bench/inputwatch.py", "meta"],
                                    ctx.directory / f"{branch}-inputwatch.log"):
                ctx.ready(f"{branch.capitalize()} mapping: tap all four tablet corners, then draw with the pen.")
    return ctx.judge("Did touch and pen land on the tablet in both startup and deferred cases?")


def check_reverse(ctx):
    with ctx.daemon() as log:
        wait_stream(ctx, log)
        tablet_hotplug(ctx, log)
        rules = success(ctx.adb("reverse-list", "reverse", "--list"), "Could not list reverse rules")
        require(any(line.split()[-2:] == ["tcp:7070", "tcp:7070"] for line in rules.splitlines()),
                "adb reverse did not restore tcp:7070")
    return "Reverse rule and stream both returned after USB replug."


def check_refinement(ctx):
    for mode in ("vbr", "cbr"):
        with ctx.daemon(mode, "--rc", mode, trace="refine") as log:
            wait_stream(ctx, log)
            ctx.ready(f"{mode.upper()}: Drag a window with detailed text on the tablet display, then hold it still. "
                      "Watch whether the image sharpens shortly after motion stops.")
    return ctx.judge("Did the idle image sharpen after motion stopped in both VBR and CBR?")


def check_install(ctx):
    ctx.tablet()
    build = (("host-build", ("make", "-C", "host"), ROOT),
             ("apk-build", ("./gradlew", "assembleDebug"), ROOT / "android"))
    for name, args, cwd in build:
        ctx.say(f"Running {name}; details in {name}.log.")
        success(ctx.command(name, *args, cwd=cwd, timeout=600), f"{name} failed")
    apk = ROOT / "android/app/build/outputs/apk/debug/app-debug.apk"
    success(ctx.adb("apk-install", "install", "-r", str(apk), timeout=120), "APK installation failed")
    with ctx.daemon() as log:
        wait_stream(ctx, log)
    return "Built the host and APK, installed the APK, and saw the rebuilt pair stream."


def config(version, width, height):
    return record(b"C", struct.pack("<HIIB", version, width, height, 0))


def check_versions(ctx):
    with ctx.daemon(local=True) as log:
        with connect_peer() as peer:
            peer.sendall(hello(version=4))
            require(peer.recv(1) == b"", "v5 host did not close the v4 connection")
        ctx.wait(log, "rejected connection: client speaks v4, daemon v5")
        fakeclient(ctx, "v5-recovery")
    ctx.tablet()
    since = tablet_time(ctx, "version-clock")

    def version_four(listener):
        with accepted_tablet(listener) as (peer, _stream):
            peer.sendall(config(4, 1280, 720))
            require(peer.recv(1) == b"", "v5 Android did not close after the v4 config")

    serve_tablet(ctx, "v4-stub", version_four)
    require("host speaks v4" in logcat(ctx, "v4-rejection", since), "Android v4 rejection was not logged")
    with ctx.daemon("v5-android-recovery") as log:
        wait_stream(ctx, log)
    return "v5 host rejected a v4 hello and v5 Android rejected a v4 config; both recovered on v5."


@contextmanager
def resize_tablet(ctx):
    original = success(ctx.adb("original-size", "shell", "wm", "size"), "Could not read Android window size")
    override = re.search(r"Override size: (\d+x\d+)", original)
    current = override or re.search(r"Physical size: (\d+x\d+)", original)
    require(current is not None, "Android did not report a window size")
    size = "1280x800" if current[1] != "1280x800" else "1024x640"
    try:
        success(ctx.adb("resize", "shell", "wm", "size", size), "Could not resize Android")
        yield
    finally:
        success(ctx.adb("restore-size", "shell", "wm", "size", override[1] if override else "reset"),
                "Could not restore Android window size; use adb shell wm size reset if appropriate")


def check_pointer(ctx):
    with ctx.daemon() as log:
        wait_stream(ctx, log)
        ctx.ready("Park the cursor on a distinct feature on the tablet. Leave it stationary for all three screenshots.")
        with resize_tablet(ctx):
            ctx.ready("Inspect the stationary pointer after the resize.")
            ctx.screenshot("resize")
            offset = len(read_log(log))
            success(ctx.adb("surface-home", "shell", "input", "keyevent", "KEYCODE_HOME"), "Could not leave the app")
            ctx.wait(log, "tablet disconnected", offset)
            launch_app(ctx, "surface-return")
            wait_stream(ctx, log, offset)
            ctx.ready("Inspect the pointer after leaving and returning to the video surface.")
            ctx.screenshot("surface-recreation")
            offset = len(read_log(log))
            restart_app(ctx, "pointer-reconnect")
            wait_stream(ctx, log, offset)
            ctx.ready("Inspect the pointer after restarting the app and reconnecting.")
            ctx.screenshot("reconnect")
    return ctx.judge("Did the pointer stay on the same feature after all three events?")


def check_tablet_codecs(ctx):
    missing_low_latency = []
    for codec, label in (("h264", "H.264"), ("hevc", "HEVC")):
        ctx.tablet()
        since = tablet_time(ctx, f"{codec}-clock")
        with ctx.daemon(codec, "--codec", codec) as log:
            wait_stream(ctx, log)
            evidence = logcat(ctx, f"{codec}-logcat", since)
            require(re.search(rf"connected: \d+x\d+ {re.escape(label)}", evidence),
                    f"Android did not report {label} decoding")
            if not re.search(r"decoder \S*low[_.-]?latency", evidence, re.I):
                missing_low_latency.append(label)
            ctx.ready(f"Move a window on the tablet display and inspect {label} video for corruption or black frames.")
    verdict = ctx.judge("Did both codecs display clean video?")
    if verdict[0] == "pass" and missing_low_latency:
        return "skip", "Low-latency component not confirmed for " + ", ".join(missing_low_latency)
    return verdict


def first_keyframe():
    with connect_peer() as peer, peer.makefile("rb") as stream:
        peer.sendall(hello(width=1280, height=720))
        for _ in range(40):
            kind, body = read_record(stream)
            if kind == b"V" and body[12] & 1:
                return body
    raise OSError("Could not obtain a real H.264 keyframe")


def padded_keyframe(body):
    prefix = b"\x00\x00\x00\x01\x0c"  # H.264 filler-data NAL
    count = MAX_RECORD - len(body) - len(prefix) - 1
    require(count >= 0, "The source keyframe is too large to pad")
    return body + prefix + b"\xff" * count + b"\x80"


def wait_ack(stream, stamp):
    for _ in range(40):
        kind, body = read_record(stream)
        if kind == b"A" and body[:8] == stamp:
            return
    raise OSError("No decoder-release ACK for the test access unit")


def check_decoder_limit(ctx):
    ctx.tablet()
    with ctx.daemon("source-keyframe", local=True):
        frame = first_keyframe()
    padded = padded_keyframe(frame)
    since = tablet_time(ctx, "buffer-clock")

    def exercise(listener):
        near_ok = False
        with accepted_tablet(listener) as (peer, stream):
            peer.sendall(config(5, 1280, 720))
            try:
                peer.sendall(record(b"V", padded))
                wait_ack(stream, frame[:8])
                near_ok = True
            except OSError as exc:
                ctx.say(f"No ACK for the near-limit access unit: {exc}")
        with accepted_tablet(listener) as (peer, _stream):
            peer.sendall(config(5, 1280, 720) + struct.pack("<cI", b"V", MAX_RECORD + 1))
            require(peer.recv(1) == b"", "Android did not close the over-limit connection")
        with accepted_tablet(listener) as (peer, stream):
            peer.sendall(config(5, 1280, 720) + record(b"V", frame))
            wait_ack(stream, frame[:8])
        return near_ok

    near_ok = serve_tablet(ctx, "buffer-test", exercise)
    evidence = logcat(ctx, "decoder-limit-logcat", since)
    require(f"bad message length {MAX_RECORD + 1}" in evidence, "Android did not log the oversized record")
    require(near_ok, "No decoder-release ACK for the 8 MiB wire payload; over-limit rejection and recovery passed")
    return "Android decoded an 8 MiB wire payload, rejected 8 MiB + 1, then decoded after reconnecting."


def require_clean_android_exit(log):
    app = rf"{re.escape(APP)}(?![\w.])"
    failure = rf"(?:ANR in |Process: ){app}|\b(?:am_anr|am_crash)\b[^\n]*\b{app}"
    security_exception = rf"\b{app}[^\n]*SecurityException|SecurityException[^\n]*\b{app}"
    require(not re.search(f"{failure}|{security_exception}", log),
            "Android logged a crash, SecurityException, or ANR for tabdisplay; see charger-logcat.log")


def check_charger(ctx):
    api = success(ctx.adb("android-api", "shell", "getprop", "ro.build.version.sdk"), "Cannot read Android API")
    if api != "34":
        raise CheckSkipped(f"Needs Android API 34; this tablet reports API {api or 'unknown'}.")
    since = tablet_time(ctx, "charger-clock")
    try:
        with ctx.daemon() as log:
            wait_stream(ctx, log)
            offset = len(read_log(log))
            ctx.ready("Disconnect charger power without unplugging USB data. DisplayActivity should close; "
                      "watch for a crash or 'app isn't responding' dialog.")
            ctx.wait(log, "tablet disconnected", offset, timeout=15)
    except OSError:
        require_clean_android_exit(logcat(ctx, "charger-logcat", since, diagnostics=True))
        raise
    evidence = logcat(ctx, "charger-logcat", since, diagnostics=True)
    require_clean_android_exit(evidence)
    require("power disconnected; closing" in evidence, "Android did not log the expected power-disconnect exit")
    return ctx.judge("Did DisplayActivity close normally, with no crash or 'app isn't responding' dialog?")


def motion_samples(log, start, end):
    samples = []
    for line in log.splitlines():
        match = re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}", line)
        if match:
            stamp = datetime.strptime(match[0], "%Y-%m-%d %H:%M:%S,%f")
            if start + timedelta(seconds=6) <= stamp <= end:
                samples.extend(parse_stats(line))
    return samples


def check_motion(ctx):
    with ctx.daemon() as log:
        wait_stream(ctx, log)
        start = datetime.now()
        motion(ctx, "motion", 15)
        end = datetime.now()
        samples = motion_samples(read_log(log), start, end)
    ctx.measurements.update(benchmark_measurements(samples))
    ctx.measurements["complete_windows"] = len(samples)
    require(len(samples) >= 2, f"Expected at least two complete motion stats windows; recorded {len(samples)}")
    summary = ("Worst complete 5 s windows: {fps:.1f} fps, {p50_ms:.1f} ms p50, "
               "{p95_ms:.1f} ms p95, {max_ms:.1f} ms max.").format(**ctx.measurements)
    require(meets_baseline(ctx.measurements), summary + " Baseline: 60.0 fps, p50 ≤ 41.0 ms, p95 ≤ 57.0 ms.")
    return summary


CAPTURE = "Laptop — capture helper (GNOME and VAAPI)"
DAEMON = "Laptop and tablet — daemon"
TABLET = "Tablet — Android app and wire v5"
CHECKS = (
    CheckSpec(1, "repeated-eof", CAPTURE, "Repeated EOF, idle and mid-write", check_repeated_eof),
    CheckSpec(2, "clean-shutdown", CAPTURE, "Clean shutdown without leftover process or node", check_clean_shutdown),
    CheckSpec(3, "codecs-dmabuf", CAPTURE, "H.264 and HEVC encoding and DMA-BUF", check_codecs_dmabuf),
    CheckSpec(4, "cursor-metadata", CAPTURE, "Cursor alpha, hotspot, visibility, and hidden reconnect", check_cursor),
    CheckSpec(5, "reconnect-resize", DAEMON, "Same-size and changed-size reconnect", check_reconnect),
    CheckSpec(6, "idle-and-stalled-write", DAEMON, "Idle connection and stalled-write timeout", check_idle_stall),
    CheckSpec(7, "hotplug-layout", DAEMON, "Monitor hotplug and layout restore", check_hotplug),
    CheckSpec(8, "input-mapping", DAEMON, "Startup and late touch and pen mapping", check_input),
    CheckSpec(9, "adb-reverse-recovery", DAEMON, "ADB reverse after USB unplug and replug", check_reverse),
    CheckSpec(10, "idle-refinement-rc", DAEMON, "VBR and CBR idle refinement", check_refinement),
    CheckSpec(11, "build-install-together", TABLET, "Build and install daemon and APK together", check_install),
    CheckSpec(12, "version-mismatch", TABLET, "Both v4/v5 version mismatches", check_versions),
    CheckSpec(13, "pointer-placement", TABLET, "Pointer after resize, surface recreation, and reconnect", check_pointer),
    CheckSpec(14, "tablet-decode-codecs", TABLET, "H.264, HEVC, and low-latency decoding", check_tablet_codecs),
    CheckSpec(15, "decoder-buffer-limit", TABLET, "8 MiB input and over-limit recovery", check_decoder_limit),
    CheckSpec(16, "charger-disconnect-api34", TABLET, "Charger disconnect on API 34", check_charger),
    CheckSpec(17, "motion-benchmark", "All", "Motion benchmark: 60.0 fps and latency baseline", check_motion),
)


def run_check(ctx):
    note = ""
    try:
        result = ctx.spec.run(ctx)
        if isinstance(result, tuple):
            status, note = result
            detail = "Owner verification completed."
        else:
            status, detail = "pass", result
    except CheckSkipped as exc:
        status, detail = "skip", str(exc)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        status, detail = "fail", str(exc)
    files = sorted(path for path in ctx.directory.rglob("*") if path.is_file())
    return CheckOutcome(
        ctx.spec.number, ctx.spec.id, status, detail, note,
        [str(path.relative_to(ctx.directory.parent)) for path in files if path.name != "hold-pipe"],
        ctx.screenshots, [sample for path in files if path.suffix == ".log"
                          for sample in parse_stats(read_log(path))], ctx.measurements,
    )


def check_number(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a check number") from None
    if not 1 <= number <= len(CHECKS):
        raise argparse.ArgumentTypeError(f"check number must be between 1 and {len(CHECKS)}")
    return number


def check_numbers(value):
    return {check_number(item) for item in value.split(",")}


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    paths = parser.add_mutually_exclusive_group()
    paths.add_argument("--output", type=Path, help="Results JSON path")
    paths.add_argument("--resume", type=Path, help="Continue updating an existing results JSON")
    parser.add_argument("--artifacts-dir", type=Path, help="Directory for logs and screenshots")
    parser.add_argument("--only", type=check_numbers, help="Comma-separated check numbers, e.g. 1,3,17")
    parser.add_argument("--from", dest="first", type=check_number, help="Start at this check number")
    parser.add_argument("--serial", help="ADB serial; defaults to the only authorized device")
    parser.add_argument("--list", action="store_true", help="List checks without running anything")
    return parser.parse_args(argv)


def resume_command(output, args):
    command = [PYTHON, "bench/hwcheck.py", "--resume", str(output)]
    if args.only is not None:
        command += ["--only", ",".join(map(str, sorted(args.only)))]
    if args.first is not None:
        command += ["--from", str(args.first)]
    if args.serial is not None:
        command += ["--serial", args.serial]
    return shlex.join(command)


def list_checks(say):
    category = None
    for spec in CHECKS:
        if spec.category != category:
            category = spec.category
            say(category)
        say(f"  {spec.number:2}. {spec.id}: {spec.title}")


def main(argv=None, runner=None, ask=input, say=print):
    args = parse_args(argv)
    if args.list:
        list_checks(say)
        return 0
    runner = runner or Runner()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output = args.resume or args.output or Path(f"hwcheck-results-{stamp}.json")
    try:
        if args.resume:
            report = RunReport.load(output)
            if args.artifacts_dir and args.artifacts_dir.resolve() != Path(report.artifacts_dir).resolve():
                raise ValueError("--resume must reuse the previous artifacts directory")
        else:
            if output.exists():
                raise ValueError(f"{output} already exists; use --resume to continue")
            artifacts = args.artifacts_dir or Path(f"hwcheck-artifacts-{stamp}")
            report = RunReport({}, str(artifacts.resolve()))
        selected = selected_checks(args.only, args.first or 1, report.outcomes)
        if not selected:
            say("No pending checks selected.")
            return 0
        serial = select_serial(runner, args.serial or os.environ.get("ADB_SERIAL"))
        facts = machine_facts(runner, serial)
        if not report.machine:
            report.machine = facts
        else:
            previous = report.machine.get("resume_facts")
            if facts != (previous[-1] if previous else report.machine):
                report.machine.setdefault("resume_facts", []).append(facts)
        root = Path(report.artifacts_dir)
        root.mkdir(parents=True, exist_ok=True)
        report.save(output)
        with paused_service(runner, say):
            for spec in selected:
                say(f"\n{spec.number}. {spec.title}")
                directory = Path(tempfile.mkdtemp(prefix=f"{spec.number:02}-{spec.id}-", dir=root))
                ctx = CheckSession(spec, directory, serial, runner, ask, say)
                outcome = run_check(ctx)
                report.outcomes = [item for item in report.outcomes if item.number != spec.number]
                report.outcomes.append(outcome)
                report.outcomes.sort(key=lambda item: item.number)
                report.save(output)
                say(f"[{outcome.status.upper()}] {outcome.detail}")
    except (QuitRun, KeyboardInterrupt, EOFError):
        say(f"Stopped. Resume with: {resume_command(output, args)}")
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        say(f"Cannot run hardware checks: {exc}")
        return 1
    say(f"Results: {output}\nArtifacts: {report.artifacts_dir}")
    return int(any(item.status == "fail" for item in report.outcomes))


if __name__ == "__main__":
    if sys.argv[1:2] == ["_trace_daemon"]:
        raise SystemExit(trace_daemon(sys.argv[2], Path(sys.argv[3])))
    raise SystemExit(main())
