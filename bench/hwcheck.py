#!/usr/bin/env python3
"""Guide a one-time tabdisplay verification on the laptop and tablet."""
import argparse
import ast
import fcntl
import itertools
import hashlib
import json
import math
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
from datetime import datetime
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from host.preflight import CAPABILITY_KEYS, adb_device_rows, authorized_usb_device

PYTHON = "/usr/bin/python3"
PORT = 7070
SYNTHETIC_PORT = 7071
ADB_PORT = f"tcp:{PORT}"
APP = "com.tabdisplay"
ACTIVITY = APP + "/.DisplayActivity"
RECORD_HEADER = struct.Struct("<cI")
ACK_LATENCY = "dequeue_to_decoder_release_ack_ms"
PNG_HEADER = b"\x89PNG\r\n\x1a\n"
ACK_STATS = r"dequeue->ack ms: p50 (?!0\.0 )\d+\.\d"
KEYFRAME_RECEIVED = "first frame is a keyframe: True"
DMABUF_FORMAT = r"tdcap: format .* modifier 0x[0-9a-f]+"
CAPTURE_FORMAT = r"tdcap: format .*"
CAPTURE_COUNT = r"tdcap: captured [1-9]\d* dropped "
STALL_TIMEOUT = r"send failed: .*?(?:Resource temporarily unavailable|timed out)"
COMMAND_OK = r"(?m)^hwcheck: command exit 0$"
INPUT_ATTACHED = r"(?im:^inputwatch: attached to [^\n]*meta[^\n]*$)"
INPUT_MISSING = r"(?im:^no monitor matched\b)"
CHARGER_API = "34"
CHARGER_CHECK = "charger-disconnect-api34"
MOTION_WINDOW = "hwcheck: motion window "
CONNECTION = "hwcheck: accepted connection "
DECODER_ACK = "hwcheck: first decoder ACK on connection "
USB_RECOVERY = (r"tablet unplugged", r"removing the virtual monitor \(tablet unplugged\)",
                r"tablet is up: adb reverse armed", DECODER_ACK)
STREAM_ACK = "hwcheck: decoder ACK on connection "
CONNECTION_EVENT = rf"{CONNECTION}(?P<accepted>\d+)\b|{DECODER_ACK}(?P<ack>\d+)\b"
CONNECT_TIMEOUT_S = 25
STREAM_INTERRUPTED = r"tablet disconnected|tablet unplugged|removing the virtual monitor"
ENCODER_LOG = re.compile(r"tdcap: using (VAAPI|x264) encoder")
STATS_BACKEND = re.compile(r" \| backend (vaapi|x264|mixed|unknown)(?=\s|$)")
MOTION_DURATION_S = 20
MIN_MOTION_WINDOWS = 2
VAAPI_BASELINE_FPS = 60.0
VAAPI_MIN_ACKS_PER_SECOND = 59.0
VAAPI_MAX_P50_MS = 41.0
VAAPI_MAX_P95_MS = 57.0
NUMBER = r"(\d+\.\d)"
STATS = re.compile((
    r"(?<![\d.-]){n} fps, {n} Mbit/s \| dequeue->ack ms: "
    r"p50 {n} p95 {n} max {n} \| encode {n}, relay {n}, tablet {n}, link rtt {n}(?=\s|$)"
).format(n=NUMBER))


def require_report_fields(data, **fields):
    validate_report_value(data, fields)


def validate_report_value(value, schema):
    if isinstance(schema, dict):
        if not isinstance(value, dict) or value.keys() != schema.keys():
            raise ValueError("invalid report object fields")
        for key, expected in schema.items():
            validate_report_value(value[key], expected)
    elif isinstance(schema, list):
        if not isinstance(value, list):
            raise TypeError("expected a report list")
        for item in value:
            validate_report_value(item, schema[0])
    elif isinstance(schema, type):
        if type(value) is not schema:
            raise TypeError("invalid report field type")
    else:
        schema(value)


def optional(schema):
    return lambda value: validate_report_value(value, schema) if value is not None else None


def one_of(*values):
    def validate(value):
        if value not in values:
            raise ValueError("unexpected report field value")
    return validate


def numeric(value):
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise ValueError("expected a finite report number")


LATENCY_SCHEMA = dict(p50=numeric, p95=numeric, max=numeric)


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
    source: str = "daemon"
    peer_type: str = "tablet"
    log_path: str | None = None
    backend: str = "unknown"

    @property
    def ack_latency(self):
        return {"p50": self.p50_ms, "p95": self.p95_ms, "max": self.max_ms}

    def to_dict(self):
        data = asdict(self)
        for key in ("p50_ms", "p95_ms", "max_ms"):
            del data[key]
        data[ACK_LATENCY if self.peer_type == "tablet" else "synthetic_ack_ms"] = self.ack_latency
        return data

    @classmethod
    def from_dict(cls, data):
        peer = data["peer_type"]
        latency_key = ACK_LATENCY if peer == "tablet" else "synthetic_ack_ms"
        require_report_fields(data, fps=numeric, mbit_s=numeric, encode_ms=numeric, relay_ms=numeric,
                              tablet_ms=numeric, link_rtt_ms=numeric, source=str,
                              peer_type=one_of("tablet", "fakeclient"), log_path=optional(str), backend=str,
                              **{latency_key: LATENCY_SCHEMA})
        data = data.copy()
        latency = data.pop(latency_key)
        return cls(**data, **{key + "_ms": value for key, value in latency.items()})


@dataclass
class CheckOutcome:
    number: int
    id: str
    status: str
    detail: str = ""
    note: str = ""
    artifacts: list[str] = field(default_factory=list)
    screenshots: list[str] = field(default_factory=list)
    tablet_stats: list[StatsSample] = field(default_factory=list)
    synthetic_stats: list[StatsSample] = field(default_factory=list)
    measurements: dict = field(default_factory=dict)
    identity: dict = field(default_factory=dict)
    attempts: list[dict] = field(default_factory=list)
    tablet: dict | None = None
    capabilities: dict = field(default_factory=dict)
    stream_evidence: list[dict] = field(default_factory=list)
    log_observations: list[dict] = field(default_factory=list)
    evidence_sha256: str | None = None

    def to_dict(self):
        data = asdict(self)
        for group in ("tablet_stats", "synthetic_stats"):
            data[group] = [sample.to_dict() for sample in getattr(self, group)]
        return data


def validate_gpu(value):
    require_report_fields(value, render_nodes=dict, pci=[str])
    for node in value["render_nodes"].values():
        fields = {"device_path": str}
        if isinstance(node, dict):
            fields.update({key: str for key in ("vendor", "device") if key in node})
        validate_report_value(node, fields)


def stats_for(peer):
    def validate(data):
        if StatsSample.from_dict(data).peer_type != peer:
            raise ValueError("unexpected report stats peer")
    return validate


def validate_measurements(value):
    validate_report_value(value, dict)
    if value.keys() - {"vaapi", "x264"}:
        raise ValueError("unknown report benchmark backend")
    fields = {
        "workload": dict(start=numeric, end=numeric),
        "complete_windows": int,
        "windows": [dict(start=numeric, end=numeric, ack_count=int,
                         cpu_seconds=dict, stats=optional(stats_for("tablet")))],
        "fps": numeric,
        ACK_LATENCY: LATENCY_SCHEMA,
        "all_windows_acknowledged": bool,
        "min_window_acks_per_second": numeric,
        "acks_per_second": numeric,
        "cpu_percent_of_one_core": dict,
        "error": str,
    }
    for trial in value.values():
        validate_report_value(trial, {key: fields[key] for key in trial})
        cpu_samples = [window["cpu_seconds"] for window in trial.get("windows", ())]
        if "cpu_percent_of_one_core" in trial:
            cpu_samples.append(trial["cpu_percent_of_one_core"])
        for sample in cpu_samples:
            validate_report_value(sample, {key: numeric for key in ("tdcap", "tabdisplayd") if key in sample})


def android_api(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,2}", value) or int(value) >= 100:
        raise ValueError("invalid Android API level")


TABLET_SCHEMA = optional(dict(serial=str, model=optional(str), release=optional(str), api=optional(android_api)))
CAPABILITY_SCHEMA = dict.fromkeys(CAPABILITY_KEYS, optional(bool))
FACTS_SCHEMA = dict(
    hostname=str, os=str, kernel=str, cpu=str, gpu=validate_gpu, encoder_backend=[str],
    gnome_shell=optional(str), session_type=optional(str), git_branch=optional(str),
    git_commit=optional(str), git_dirty=optional(bool), tablet=TABLET_SCHEMA,
    preflight=[dict(name=str, status=one_of("PASS", "WARN", "FAIL"), detail=str, hint=str)],
    preflight_summary={"PASS": int, "WARN": int, "FAIL": int},
    capabilities=CAPABILITY_SCHEMA,
)


def validate_attempt_capabilities(value):
    validate_report_value(value, {key: CAPABILITY_SCHEMA[key] for key in value})


ATTEMPT_SCHEMA = dict(
    status=one_of("pass", "fail", "skip"), detail=str, note=str, artifacts=[str], screenshots=[str],
    tablet_stats=[stats_for("tablet")], synthetic_stats=[stats_for("fakeclient")],
    measurements=validate_measurements,
    identity=dict(host=str, gpu=validate_gpu, commit=optional(str), tablet_serial=optional(str), backend=[str]),
    tablet=TABLET_SCHEMA,
    capabilities=validate_attempt_capabilities,
    stream_evidence=[dict(log=str, peer=str, start=int, end=int, cutoff=int, frames=int)],
    log_observations=[dict(log=str, length=int, sha256=str)],
    evidence_sha256=optional(str),
)
OUTCOME_SCHEMA = dict(number=int, id=str, attempts=[ATTEMPT_SCHEMA], **ATTEMPT_SCHEMA)


@dataclass
class RunReport:
    machine_facts: dict
    artifacts_dir: str
    outcomes: list[CheckOutcome] = field(default_factory=list)
    service_restore_errors: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path):
        try:
            data = json.loads(path.read_text())
            require_report_fields(data, machine_facts=FACTS_SCHEMA, artifacts_dir=str,
                                  outcomes=[OUTCOME_SCHEMA], service_restore_errors=[str])
            validate_saved_outcomes(data["outcomes"], data["machine_facts"], Path(data["artifacts_dir"]))
            outcomes = []
            for item in data["outcomes"]:
                for group in ("tablet_stats", "synthetic_stats"):
                    item[group] = [StatsSample.from_dict(sample) for sample in item[group]]
                outcomes.append(CheckOutcome(**item))
        except (KeyError, TypeError, ValueError, ArithmeticError, OSError, RuntimeError, SyntaxError) as exc:
            raise ValueError("Incompatible report schema; start a new report.") from exc
        return cls(data["machine_facts"], data["artifacts_dir"], outcomes, data["service_restore_errors"])

    def record(self, outcome):
        existing = next((item for item in self.outcomes if item.id == outcome.id), None)
        if outcome.status == "pass":
            spec = next(spec for spec in CHECKS if spec.id == outcome.id)
            try:
                outcome.evidence_sha256 = verify_pass_evidence(
                    spec, attempt_snapshot(outcome.to_dict()), Path(self.artifacts_dir))
            except (OSError, ValueError, KeyError, TypeError, ArithmeticError, RuntimeError, SyntaxError) as exc:
                outcome.status, outcome.detail = "fail", f"Could not preserve pass evidence: {exc}"
        attempt = attempt_snapshot(outcome.to_dict())
        outcome.attempts = [*(existing.attempts if existing else []), attempt]
        self.outcomes = sorted([item for item in self.outcomes if item.id != outcome.id] + [outcome],
                               key=lambda item: item.number)
        backends = self.machine_facts["encoder_backend"]
        backends[:] = sorted(set(backends + outcome.identity["backend"]))

    def save(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({**vars(self), "outcomes": [item.to_dict() for item in self.outcomes]}, stream, indent=2)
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
    requires_tablet: bool = False
    logs: tuple[str, ...] = ()
    screenshots: tuple[str, ...] = ()
    benchmark: bool = False
    backends: tuple[str, ...] = ()
    fresh_streams: tuple[tuple[str, int], ...] = ()
    capabilities: tuple[str, ...] = ()


def attempt_snapshot(outcome):
    return {key: outcome[key] for key in ATTEMPT_SCHEMA}


def validate_saved_outcomes(outcomes, facts, root):
    specs = {spec.id: spec for spec in CHECKS}
    seen = set()
    identity = hardware_identity(facts)
    for outcome in outcomes:
        spec = specs[outcome["id"]]
        if spec.number != outcome["number"] or spec.id in seen:
            raise ValueError("inconsistent check identity")
        seen.add(spec.id)
        attempt = attempt_snapshot(outcome)
        if not outcome["attempts"] or outcome["attempts"][-1] != attempt:
            raise ValueError("outcome does not match its latest attempt")
        for attempt in outcome["attempts"]:
            if set(attempt["capabilities"]) != set(spec.capabilities):
                raise ValueError("attempt is missing required capability facts")
            if attempt["status"] == "pass":
                validate_saved_pass(spec, attempt, facts, identity, root)


def validate_saved_pass(spec, attempt, facts, identity, root):
    provenance = attempt["identity"]
    if (not facts["git_commit"] or provenance["commit"] != facts["git_commit"]
            or any(provenance[key] != identity[key] for key in ("host", "gpu"))
            or not set(provenance["backend"]).issubset(facts["encoder_backend"])):
        raise ValueError("pass is from a different build or host")
    if spec.requires_tablet:
        serial = identity["tablet_serial"]
        if not serial or provenance["tablet_serial"] != serial or (attempt["tablet"] or {}).get("serial") != serial:
            raise ValueError("pass is from a different tablet")
    if attempt["evidence_sha256"] != verify_pass_evidence(spec, attempt, root):
        raise ValueError("pass evidence changed since recording")


def verify_pass_evidence(spec, attempt, root):
    artifacts = set(attempt["artifacts"])
    if not set(spec.logs).issubset(Path(path).name for path in artifacts):
        raise ValueError("pass is missing required check artifacts")
    screenshots = attempt["screenshots"]
    if (not set(screenshots).issubset(artifacts)
            or not set(spec.screenshots).issubset(Path(path).name for path in screenshots)):
        raise ValueError("pass is missing required screenshots")
    for group in ("tablet_stats", "synthetic_stats"):
        if any(sample["log_path"] not in artifacts for sample in attempt[group]):
            raise ValueError("pass stats do not reference a saved log")
        for sample in attempt[group]:
            validate_sample_ranges(StatsSample.from_dict(sample))
    if not set(spec.backends).issubset(attempt["identity"]["backend"]):
        raise ValueError("pass is missing encoder provenance")
    if spec.id == CHARGER_CHECK and (attempt["tablet"] or {}).get("api") != CHARGER_API:
        raise ValueError("charger check requires Android API 34")
    if spec.benchmark:
        validate_saved_benchmark(attempt["measurements"], artifacts)
    logs = {}
    digests = {}
    root = root.resolve()
    for item in sorted(artifacts):
        name = Path(item)
        path = (root / name).resolve()
        if name.is_absolute() or ".." in name.parts or not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"invalid or missing evidence file: {item}")
        with path.open("rb") as stream:
            header = stream.read(len(PNG_HEADER))
            if not header or (item in screenshots and header != PNG_HEADER):
                raise ValueError(f"empty or invalid evidence file: {item}")
            digest = hashlib.sha256(header)
            raw = [header] if name.suffix == ".log" or name.name == "saved-layout.json" else None
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
                if raw is not None:
                    raw.append(chunk)
        if raw is not None:
            logs[item] = decode_log(b"".join(raw))
        digests[item] = digest.hexdigest()
    if spec.backends:
        observed = {match[1].lower() for item, content in logs.items() if Path(item).name in spec.logs
                    for match in ENCODER_LOG.finditer(content)}
        if not set(spec.backends).issubset(observed):
            raise ValueError("pass logs are missing the required encoder")
    verify_saved_streams(spec, attempt["stream_evidence"], logs)
    verify_log_conditions(spec, attempt, logs)
    for observation in attempt["log_observations"]:
        text = logs[observation["log"]]
        length = observation["length"]
        require(0 < length <= len(text) and log_digest(text[:length]) == observation["sha256"],
                f"Observed evidence changed in {observation['log']}")
    snapshot = {key: value for key, value in attempt.items() if key != "evidence_sha256"}
    return hashlib.sha256(json.dumps([spec.id, spec.number, snapshot, digests],
                                     sort_keys=True, allow_nan=False).encode()).hexdigest()


def validate_sample_ranges(sample):
    for value in (sample.fps, sample.mbit_s, sample.p50_ms, sample.p95_ms, sample.max_ms,
                  sample.encode_ms, sample.relay_ms, sample.tablet_ms, sample.link_rtt_ms):
        numeric(value)
    if not (0 < sample.fps <= 1000 and 0 <= sample.p50_ms <= sample.p95_ms <= sample.max_ms
            and min(sample.mbit_s, sample.encode_ms, sample.relay_ms, sample.tablet_ms, sample.link_rtt_ms) >= 0):
        raise ValueError("impossible frame rate, bitrate or latency")


def validate_cpu(cpu):
    # This is a finite/non-negative check, not an estimate of host capacity.
    for seconds in cpu.values():
        numeric(seconds)
        if seconds < 0:
            raise ValueError("negative CPU time")


def validate_saved_benchmark(measurements, artifacts):
    for backend in ("vaapi", "x264"):
        trial = measurements[backend]
        windows = trial["windows"]
        start, end = trial["workload"]["start"], trial["workload"]["end"]
        if (len(windows) != trial["complete_windows"] or len(windows) < MIN_MOTION_WINDOWS
                or "error" in trial):
            raise ValueError("pass is missing complete motion windows")
        samples, rates, durations = [], [], []
        for window in windows:
            sample = StatsSample.from_dict(window["stats"])
            validate_sample_ranges(sample)
            validate_cpu(window["cpu_seconds"])
            if (not start <= window["start"] < window["end"] <= end
                    or not window["ack_count"] > 0 or sample.backend != backend
                    or sample.log_path not in artifacts or Path(sample.log_path).name != f"{backend}.log"
                    or window["cpu_seconds"].keys() != {"tdcap", "tabdisplayd"}):
                raise ValueError("inconsistent motion window evidence")
            start = window["end"]
            samples.append(sample)
            durations.append(window["end"] - window["start"])
            rates.append(window["ack_count"] / durations[-1])
        elapsed = sum(durations)
        cpu = {name: 100 * sum(window["cpu_seconds"][name] for window in windows) / elapsed
               for name in ("tdcap", "tabdisplayd")}
        if (any(trial[key] != value for key, value in benchmark_measurements(samples).items())
                or trial["min_window_acks_per_second"] != min(rates)
                or trial["cpu_percent_of_one_core"] != cpu
                or trial["acks_per_second"] != sum(window["ack_count"] for window in windows) / elapsed
                or (backend == "vaapi" and (not meets_baseline(trial) or min(rates) < VAAPI_MIN_ACKS_PER_SECOND))):
            raise ValueError("motion measurements do not support a pass")


def parse_stats(text: str, peer_type="tablet", *, log_path=None, backend="unknown") -> list[StatsSample]:
    samples = []
    for match in STATS.finditer(text):
        provenance = STATS_BACKEND.match(text, match.end())
        samples.append(StatsSample(*map(float, match.groups()), peer_type=peer_type,
                                   log_path=log_path, backend=provenance[1] if provenance else backend))
    return samples


def parse_daemon_stats(log, peer_type, log_path):
    samples = parse_stats(log, peer_type, log_path=log_path)
    backends = {match[1].lower() for match in ENCODER_LOG.finditer(log)}
    backends.update(sample.backend for sample in samples if sample.backend in {"vaapi", "x264"})
    return samples, backends


def benchmark_measurements(samples: list[StatsSample]) -> dict:
    if not samples:
        return {}
    return {"fps": min(s.fps for s in samples),
            ACK_LATENCY: {key: max(s.ack_latency[key] for s in samples) for key in ("p50", "p95", "max")},
            "all_windows_acknowledged": all(s.p50_ms > 0 and s.p95_ms > 0 for s in samples)}


def meets_baseline(measurements: dict) -> bool:
    return bool(measurements and measurements.get("all_windows_acknowledged", True)
                and measurements["fps"] >= VAAPI_BASELINE_FPS
                and 0 < measurements[ACK_LATENCY]["p50"] <= VAAPI_MAX_P50_MS
                and 0 < measurements[ACK_LATENCY]["p95"] <= VAAPI_MAX_P95_MS)


def requested_checks(only, first):
    return [spec for spec in CHECKS if spec.number >= first
            and (only is None or spec.number in only)]


def current_statuses(outcomes, facts):
    tablet = facts.get("tablet")
    specs = {spec.id: spec for spec in CHECKS}
    return {item.id: item.status for item in outcomes
            if (not specs[item.id].requires_tablet or item.tablet == tablet)
            and item.capabilities == check_capabilities(specs[item.id], facts)}


def check_capabilities(spec, facts):
    capabilities = facts.get("capabilities", {})
    return {key: capabilities.get(key) for key in spec.capabilities}


def selected_checks(only, first, outcomes, facts):
    statuses = current_statuses(outcomes, facts)
    return [spec for spec in requested_checks(only, first) if statuses.get(spec.id) != "pass"]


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
    listing = fact(runner, "adb", "devices", "-l")
    if listing is None:
        return None
    devices = [serial for serial, row in adb_device_rows(listing).items()
               if authorized_usb_device(row)]
    if preferred:
        return preferred if preferred in devices else None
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


def cpu_identity(runner):
    output = fact(runner, "env", "LC_ALL=C", "lscpu") or ""
    fields = dict(line.split(":", 1) for line in output.splitlines() if ":" in line)
    return "; ".join(f"{key}: {fields[key].strip()}"
                     for key in ("Architecture", "Vendor ID", "Model name", "CPU(s)")
                     if fields.get(key, "").strip()) or platform.machine()


def machine_facts(runner, serial):
    try:
        os_name = platform.freedesktop_os_release().get("PRETTY_NAME", platform.system())
    except OSError:
        os_name = platform.system()
    checks, capabilities = preflight_facts(runner)
    git_status = fact(runner, "git", "status", "--porcelain", "--untracked-files=no")
    return {
        "hostname": platform.node(),
        "os": os_name,
        "kernel": platform.release(),
        "cpu": cpu_identity(runner),
        "gpu": gpu_facts(runner),
        "encoder_backend": [],
        "gnome_shell": fact(runner, "gnome-shell", "--version"),
        "session_type": os.environ.get("XDG_SESSION_TYPE"),
        "git_branch": fact(runner, "git", "branch", "--show-current"),
        "git_commit": fact(runner, "git", "rev-parse", "HEAD"),
        "git_dirty": bool(git_status) if git_status is not None else None,
        "preflight": checks,
        "capabilities": capabilities,
        "preflight_summary": {s: sum(c["status"] == s for c in checks) for s in ("PASS", "WARN", "FAIL")},
        "tablet": {"serial": serial, **{key: fact(runner, *adb_args(serial, "shell", "getprop", prop))
                   for key, prop in (("model", "ro.product.model"), ("release", "ro.build.version.release"),
                                     ("api", "ro.build.version.sdk"))}} if serial else None,
    }


def preflight_facts(runner):
    try:
        result = runner.command(PYTHON, "host/preflight.py", "--hardware-json", timeout=60)
        payload = json.loads(text_output(result))
        require_report_fields(payload, checks=FACTS_SCHEMA["preflight"], capabilities=CAPABILITY_SCHEMA)
        return payload["checks"], payload["capabilities"]
    except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired):
        return [], dict.fromkeys(CAPABILITY_KEYS)


def gpu_facts(runner):
    nodes = {}
    for node in sorted(Path("/dev/dri").glob("renderD*")):
        device = (Path("/sys/class/drm") / node.name / "device").resolve()
        identifiers = {}
        for name in ("vendor", "device"):
            try:
                identifiers[name] = (device / name).read_text().strip()
            except OSError:
                pass
        nodes[str(node)] = {"device_path": str(device), **identifiers}
    pci = fact(runner, "lspci", "-Dnn") or ""
    return {"render_nodes": nodes, "pci": [line for line in pci.splitlines() if " [03" in line]}


def hardware_identity(facts):
    return {"host": facts["hostname"], "gpu": facts["gpu"],
            "tablet_serial": (facts["tablet"] or {}).get("serial")}


def validate_resume(saved, current):
    previous, now = hardware_identity(saved), hardware_identity(current)
    if not previous["host"] or not now["host"]:
        raise ValueError("Cannot verify hardware identity: missing hostname.")
    for key in previous:
        if key == "tablet_serial" and not previous[key]:
            continue
        if previous[key] != now[key]:
            raise ValueError(f"Cannot resume on different hardware: {key} does not match the saved report.")
    if not saved.get("git_commit") or not current.get("git_commit"):
        raise ValueError("Cannot verify the revision for resume: missing git commit.")
    if saved["git_commit"] != current["git_commit"]:
        raise ValueError("Cannot resume on a different git commit; start a new report.")
    if type(saved.get("git_dirty")) is not bool or type(current.get("git_dirty")) is not bool:
        raise ValueError("Cannot verify the revision for resume: missing git dirty state.")
    reject_dirty_resume(saved)
    reject_dirty_resume(current)
    for key in ("os", "kernel", "cpu", "gnome_shell", "session_type"):
        if saved[key] != current[key]:
            raise ValueError(f"Cannot resume on a changed host: {key} does not match the saved report.")


def reject_dirty_resume(facts):
    if facts["git_dirty"] is True:
        raise ValueError("Cannot resume with tracked Git modifications in either run; start a new report.")


@contextmanager
def prevent_udev_restart(runner, name, restore_error):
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
            restore_error("Could not reload systemd after removing the restart guard; run systemctl --user daemon-reload.")


@contextmanager
def paused_service(runner, say, restore_error=None):
    restore_error = restore_error or say
    service, name = ("systemctl", "--user"), "tabdisplay.service"
    active = fact(runner, *service, "is-active", name) == "active"
    stopped = False
    try:
        with prevent_udev_restart(runner, name, restore_error):
            if active:
                say("Stopping active tabdisplay.service; it will be restarted on exit.")
                success(runner.command(*service, "stop", name), "Could not stop tabdisplay.service")
                stopped = True
            yield
    finally:
        if stopped and fact(runner, *service, "start", name) is None:
            restore_error("Could not restart tabdisplay.service. Reconnect the tablet or start it manually.")


class CheckSession:
    def __init__(self, spec, directory, serial, runner, ask, say, facts=None):
        self.spec, self.directory, self.serial = spec, directory, serial
        self.runner, self.ask, self.say = runner, ask, say
        self.screenshots = []
        self.measurements = {}
        self.stream_evidence = []
        self.log_observations = []
        self.facts = facts
        self.daemon_logs = {}
        self.daemon_processes = {}
        self.build_install_succeeded = False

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
            raise CheckSkipped("No selected authorized USB tablet; attach it and resume, or pass its USB --serial.")

    def command(self, name, *args, cwd=ROOT, timeout=15):
        result = self.runner.command(*args, cwd=cwd, timeout=timeout)
        path = self.directory / f"{name}.log"
        raw = result.stdout + result.stderr + f"\nhwcheck: command exit {result.returncode}\n".encode()
        path.write_bytes(raw)
        self.remember_log(path, decode_log(raw))
        return result

    def observe(self, name, event):
        with (self.directory / f"{name}.log").open("a") as stream:
            stream.write(f"hwcheck: {event}\n")

    def adb(self, name, *args, **kwargs):
        self.tablet()
        return self.command(name, *adb_args(self.serial, *args), **kwargs)

    def screenshot(self, name):
        self.tablet()
        result = self.runner.command(*adb_args(self.serial, "exec-out", "screencap", "-p"))
        if result.returncode or not result.stdout.startswith(PNG_HEADER):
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
        port = SYNTHETIC_PORT if local else PORT
        log = self.directory / f"{name}.log"
        self.daemon_logs[log] = "fakeclient" if local else "tablet"
        layout = self.directory / layout_name
        sprite = self.directory / f"{name}-sprite.bin"
        with self.runner.process([*command, "--port", str(port), *options, "--sprite-file", str(sprite),
                                  "--layout-file", str(layout)], log) as proc:
            self.wait(log, f"listening on 127.0.0.1:{port}", process=proc)
            self.daemon_processes[log] = proc
            try:
                yield log
            finally:
                del self.daemon_processes[log]
        if proc.returncode:
            raise OSError(f"Daemon exited with status {proc.returncode}; see {log.name}")

    def request_frame(self, log):
        self.daemon_processes[log].send_signal(signal.SIGUSR1)

    def record_stream_evidence(self, log, peer, start, end, cutoff, frames):
        self.stream_evidence.append(dict(log=str(log.relative_to(self.directory.parent)), peer=peer,
                                         start=start, end=end, cutoff=cutoff, frames=frames))

    def remember_log(self, log, text):
        if text:
            self.log_observations.append(dict(log=str(log.relative_to(self.directory.parent)),
                                              length=len(text), sha256=log_digest(text)))

    def wait(self, log, pattern, offset=0, timeout=20, process=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = read_log(log)
            match = re.search(pattern, text[offset:])
            if match:
                self.remember_log(log, text[:offset + match.end()])
                return match
            if process is not None and process.poll() is not None:
                break
            time.sleep(0.1)
        raise OSError(f"No evidence of {pattern!r} in {log.name} within {timeout}s")


def read_log(path):
    return decode_log(path.read_bytes())


def decode_log(raw):
    return raw.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def log_digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def require(condition, detail):
    if not condition:
        raise OSError(detail)


def success(result, detail):
    require(result.returncode == 0, detail)
    return text_output(result)


def process_cpu_seconds(pid):
    if pid is not None:
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            return sum(map(int, fields[11:13])) / os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError):
            pass
    return None


def trace_motion_stats(td):
    capture_pid = None

    class MotionCapture(td.Capture):
        def _pump(self):
            nonlocal capture_pid
            capture_pid = self.proc.pid
            super()._pump()

    class MotionStats(td.Stats):
        def reset(self):
            previous = getattr(self, "cpu", {})
            current = {"tabdisplayd": (os.getpid(), process_cpu_seconds(os.getpid())),
                       "tdcap": (capture_pid, process_cpu_seconds(capture_pid))}
            if previous:
                self.window = {"start": self.t0, "ack_count": len(self.latency), "cpu_seconds": {}}
                for name, (pid, total) in current.items():
                    previous_pid, previous_total = previous[name]
                    if pid == previous_pid and total is not None and previous_total is not None:
                        self.window["cpu_seconds"][name] = total - previous_total
            self.cpu = current
            super().reset()
            if previous:
                self.window["end"] = self.t0

        def report(self):
            line = super().report()
            self.window["stats"] = parse_stats(line)[0].to_dict() if line else None
            td.log.info("%s%s", MOTION_WINDOW, json.dumps(self.window))
            return line

    td.Capture, td.Stats = MotionCapture, MotionStats


class HeldVideoPipe:
    def __init__(self, pipe, release, arm, log):
        self.pipe, self.release, self.arm, self.log = pipe, release, arm, log
        self.capacity = fcntl.fcntl(pipe, fcntl.F_GETPIPE_SZ)
        self.held = False

    def fileno(self):
        return self.pipe.fileno()

    def close(self):
        self.pipe.close()

    def read(self, size):
        if self.held:
            self.release.wait()
        data = self.pipe.read(size)
        if size == len(data) == RECORD_HEADER.size:
            kind, length = RECORD_HEADER.unpack(data)
            if kind == b"V" and length > self.capacity and self.arm.exists() and not self.release.is_set():
                self.held = True
                self.log.info("hwcheck: video record exceeds pipe capacity; holding its body read")
        return data


def trace_capture_shutdown(td, arm=None):
    class ShutdownCapture(td.Capture):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.release = threading.Event()

        def _pump(self):
            if arm is not None:
                self.proc.stdout = HeldVideoPipe(self.proc.stdout, self.release, arm, td.log)
            super()._pump()

        def stop(self, *, kill=False):
            proc = self.proc
            if proc is not None:
                kill_proc = proc.kill

                def log_kill():
                    td.log.error("hwcheck: tdcap kill fallback")
                    kill_proc()

                proc.kill = log_kill
            try:
                super().stop(kill=kill)
            finally:
                self.release.set()
            if proc is not None:
                td.log.info("hwcheck: tdcap exit after EOF: %s", proc.poll())

    td.Capture = ShutdownCapture


def trace_refinement(td):
    class RefinementCapture(td.Capture):
        def command(self, word):
            super().command(word)
            if word == "refine":
                td.log.info("hwcheck: requested idle refinement")

    td.Capture = RefinementCapture


def trace_connections(td, *, all_acks=False):
    read_message = td.read_msg
    peers = itertools.count(1)
    active = threading.local()

    class ConnectionTraceDaemon(td.Daemon):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if all_acks:
                td.GLib.unix_signal_add(td.GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self.request_frame)

        def request_frame(self):
            if self.capture is not None and (rect := self.layout.virtual_rect):
                self.scrubber.scrub(*rect)
            return True

        def handle_client(self, conn):
            active.daemon, active.id = self, next(peers)
            active.accepted = active.acknowledged = False
            super().handle_client(conn)

        def on_video_ack(self, captured_us):
            if not active.acknowledged:
                active.acknowledged = True
                td.log.info("%s%d", DECODER_ACK, active.id)
            if all_acks:
                td.log.info("%s%d captured_us=%d", STREAM_ACK, active.id, captured_us)

    def read_with_trace(conn):
        if not active.accepted:
            with active.daemon.ack_cond:
                if active.daemon.client is conn:
                    active.accepted = True
                    td.log.info("%s%d", CONNECTION, active.id)
        return read_message(conn)

    td.Daemon, td.read_msg = ConnectionTraceDaemon, read_with_trace


class SmallSendBuffer:
    def __init__(self, conn):
        self.conn = conn

    def setsockopt(self, level, option, value):
        if (level, option) == (socket.SOL_SOCKET, socket.SO_SNDBUF):
            value = 2048
        self.conn.setsockopt(level, option, value)

    def __getattr__(self, name):
        return getattr(self.conn, name)


def trace_stalled_write(td):
    class StalledWriteDaemon(td.Daemon):
        def handle_client(self, conn):
            super().handle_client(SmallSendBuffer(conn))

    td.Daemon = StalledWriteDaemon


def trace_late_layout(td):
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

    td.Layout = LateLayout


def daemon_module():
    host = str(ROOT / "host")
    if host not in sys.path:
        sys.path.insert(0, host)
    import tabdisplayd as td
    return td


def trace_daemon(mode, directory):
    """Instrument just this daemon subprocess; the installed daemon is unchanged."""
    if mode == "cursor":
        os.environ["TABDISPLAY_DEBUG"] = "1"
    td = daemon_module()

    if mode == "motion":
        trace_motion_stats(td)
    elif mode in {"midwrite", "shutdown"}:
        trace_capture_shutdown(td, directory / "hold-pipe" if mode == "midwrite" else None)
    elif mode == "refine":
        trace_refinement(td)
    elif mode == "late-layout":
        trace_late_layout(td)
    elif mode == "stalled-write":
        trace_stalled_write(td)
    if mode in {"cursor", "reconnect", "codec", "hevc-refusal", "continuity", "late-layout", "refine"}:
        trace_connections(td, all_acks=True)
    del sys.argv[1:4]
    return td.main()


def wait_stream(ctx, log, offset=0):
    return ctx.wait(log, ACK_STATS, offset, timeout=25)


def wait_connected_stream(ctx, log, offset=0, previous=None):
    deadline = time.monotonic() + CONNECT_TIMEOUT_S
    peer = None
    while (remaining := deadline - time.monotonic()) > 0:
        event = ctx.wait(log, CONNECTION_EVENT, offset, timeout=remaining)
        offset += event.end()
        if accepted := event["accepted"]:
            peer = accepted if accepted != previous else None
        elif peer is not None and event["ack"] == peer:
            return peer
    raise OSError(f"No accepted connection with its first decoder ACK in {log.name} within {CONNECT_TIMEOUT_S}s")


def same_stream(log, peer):
    text = read_log(log)
    require_same_stream(text, peer, log.name)
    return len(text)


def require_same_stream(text, peer, name):
    first = re.search(rf"{DECODER_ACK}{peer}\b", text)
    require(first and not re.search(rf"{STREAM_INTERRUPTED}|{CONNECTION}", text[first.end():]),
            f"Tablet connection {peer} disconnected or was replaced in {name}")
    return first.end()


def stream_event(peer):
    return rf"{STREAM_ACK}{peer} captured_us=(\d+)\b|{STREAM_INTERRUPTED}|{CONNECTION}"


def hevc_refusal_event():
    mask = 1 << daemon_module().CODEC_IDS["hevc"]
    return rf"rejected connection: no common video codec \(tablet mask 0x{mask:x}; x264: h264\)"


def verify_saved_streams(spec, proofs, logs):
    witnessed_refusal = False
    codecs = {}
    boundaries = {}
    for proof in proofs:
        log = Path(proof["log"])
        text = logs[proof["log"]]
        peer, start, end, cutoff, frames = (proof[key] for key in ("peer", "start", "end", "cutoff", "frames"))
        if not (re.fullmatch(r"[1-9]\d*", peer) and 0 <= start <= end <= len(text) and cutoff > 0 and frames > 0):
            raise ValueError("invalid stream evidence boundary")
        first = require_same_stream(text[:end], peer, log.name)
        if first > start or not re.search(rf"{CONNECTION}{peer}\b", text[:first]):
            raise ValueError("stream evidence has no original connection")
        fresh = 0
        for ack in re.finditer(stream_event(peer), text[start:end]):
            if ack[1] is not None and int(ack[1]) > cutoff:
                cutoff, fresh = int(ack[1]), fresh + 1
        if fresh < frames:
            raise ValueError("stream evidence is missing fresh decoder ACKs")
        boundaries.setdefault(log.name, set()).add((start, end, peer))
        if spec.id == "hevc-refusal" and log.name == "hevc-refusal.log":
            witnessed_refusal |= frames >= 2 and re.search(hevc_refusal_event(), text[first:start]) is not None
        if spec.id == "tablet-decode-codecs":
            codecs[log.name] = (text[:start], peer)
    if spec.id == "hevc-refusal" and not witnessed_refusal:
        raise ValueError("missing HEVC refusal and two fresh ACKs on the original connection")
    for label, count in spec.fresh_streams:
        if len(boundaries.get(label, ())) < count:
            raise ValueError(f"missing post-prompt stream evidence from {label}")
    if spec.id == "tablet-decode-codecs":
        for codec, label in (("h264", "H.264"), ("hevc", "HEVC")):
            host, peer = codecs[f"{codec}.log"]
            require(codec_trial_tuned(codec, label, host, named_log(logs, f"{codec}-logcat.log"), peer),
                    f"Low-latency configuration not confirmed for {label}")


def named_log(logs, label):
    text, = (content for name, content in logs.items() if Path(name).name == label)
    return text


def require_input_observer(text, label):
    require(re.search(INPUT_ATTACHED, text) and not re.search(INPUT_MISSING, text),
            f"Input observer did not attach to the tablet monitor; see {label}")


KEYFRAME_LOG = (COMMAND_OK, KEYFRAME_RECEIVED)
LOG_CONDITIONS = {
    "repeated-eof": {"daemon.log": ("holding its body read", ACK_STATS),
                     **dict.fromkeys(("idle-peer-1.log", "idle-peer-2.log", "recovery-peer.log"), KEYFRAME_LOG)},
    "clean-shutdown": {"peer.log": KEYFRAME_LOG, "tdcap-processes.log": (r"(?m)^hwcheck: command exit 1$",),
                       "pipewire-nodes.log": (COMMAND_OK,)},
    "codecs-dmabuf": {**dict.fromkeys(("h264.log", "hevc.log"), (DMABUF_FORMAT, "using VAAPI encoder")),
                     **dict.fromkeys(("h264-peer.log", "hevc-peer.log"), KEYFRAME_LOG)},
    "reconnect-resize": {"daemon.log": (DECODER_ACK,), "changed-size.log": (
        r"removing the virtual monitor \(tablet size changed\)", r"starting .* --size \d+x\d+ "),
        "original-size-peer.log": KEYFRAME_LOG, "changed-size-peer.log": KEYFRAME_LOG, "tablet-recovery.log": (ACK_STATS,)},
    "idle-and-stalled-write": {"stall.log": (STALL_TIMEOUT,), "stalled-write-recovery.log": KEYFRAME_LOG},
    "hotplug-layout": {"daemon.log": ("remembered layout:", *USB_RECOVERY)},
    "input-mapping": {"startup.log": ("touch and pen devices created",),
                      "late.log": ("virtual monitor did not appear in the layout", "touch and pen devices created")},
    "adb-reverse-recovery": {"daemon.log": USB_RECOVERY,
                             "reverse-list.log": (COMMAND_OK, rf"(?m)\b{ADB_PORT}[ \t]+{ADB_PORT}[ \t]*$")},
    "build-install-together": {**dict.fromkeys(("host-build.log", "apk-build.log", "apk-install.log"), (COMMAND_OK,)),
                               "daemon.log": (ACK_STATS,)},
    "version-mismatch": {"daemon.log": ("rejected connection: client speaks v4, daemon v5",),
                         "v5-recovery.log": KEYFRAME_LOG, "v4-rejection.log": (COMMAND_OK, "host speaks v4"),
                         "v5-android-recovery.log": (ACK_STATS,),
                         "version-sockets.log": ("hwcheck: v4 peer closed", "hwcheck: v4 host closed")},
    "decoder-buffer-limit": {"decoder-limit-logcat.log": (COMMAND_OK, r"bad message length 8388609\b"),
                             "decoder-sockets.log": ("hwcheck: source keyframe received", "hwcheck: near-limit ACK received",
                                                     "hwcheck: oversized peer closed", "hwcheck: recovery ACK received")},
    CHARGER_CHECK: {"daemon.log": (ACK_STATS, "tablet disconnected"),
                    "android-api.log": (COMMAND_OK, rf"(?m)^{CHARGER_API}$"),
                    "charger-logcat.log": (COMMAND_OK, "power disconnected; closing")},
    "motion-benchmark": {"vaapi.log": (ACK_STATS, "using VAAPI encoder"), "x264.log": (ACK_STATS, "using x264 encoder"),
                         "vaapi-motion.log": (COMMAND_OK,), "x264-motion.log": (COMMAND_OK,)},
    "shm-x264": {"shm-x264.log": (CAPTURE_FORMAT, CAPTURE_COUNT, ACK_STATS)},
    "hevc-refusal": {"hevc-socket.log": ("hwcheck: HEVC-only peer closed",)},
}


def verify_log_conditions(spec, attempt, logs):
    for label, patterns in LOG_CONDITIONS.get(spec.id, {}).items():
        text = named_log(logs, label)
        require(all(re.search(pattern, text) for pattern in patterns), f"Missing pass evidence in {label}")
    if spec.id == "input-mapping":
        for branch in ("startup", "late"):
            label = f"{branch}-inputwatch.log"
            require_input_observer(named_log(logs, label), label)
    if spec.id == "clean-shutdown":
        text = named_log(logs, "daemon.log")
        started = re.search(r"starting .*tdcap --node (\d+) ", text)
        require(started and clean_capture_shutdown(text), "No clean tdcap exit before kill fallback")
        require_no_capture_node(named_log(logs, "pipewire-nodes.log"), started[1])
    if spec.id == "repeated-eof":
        text = named_log(logs, "daemon.log")
        require(text.count("tdcap exit after EOF: 0") >= 4 and "kill fallback" not in text,
                "Missing clean idle or mid-write EOFs")
    if spec.id == "reconnect-resize":
        text = named_log(logs, "daemon.log")
        sizes = re.findall(r"tablet connected: (\d+x\d+)", text)
        require(len(sizes) >= 2 and len(set(sizes)) == 1 and len(re.findall(r"starting .*tdcap ", text)) == 1,
                "Missing same-size reconnect on the original capture")
    if spec.id == "hotplug-layout":
        text = named_log(logs, "daemon.log")
        applied = re.findall(r"layout applied: (\[.*\])", text.split("tablet unplugged")[-1])
        saved = json.loads(named_log(logs, "saved-layout.json"))
        require(any(layout_matches(saved, ast.literal_eval(layout)) for layout in applied),
                "Restored layout differs from the saved layout")
    if spec.id == CHARGER_CHECK:
        require_clean_android_exit(named_log(logs, "charger-logcat.log"))
    if spec.benchmark:
        for backend in ("vaapi", "x264"):
            trial = attempt["measurements"][backend]
            path = trial["windows"][0]["stats"]["log_path"]
            start, end = trial["workload"]["start"], trial["workload"]["end"]
            require(recorded_motion_windows(logs[path], start, end, path) == trial["windows"],
                    f"{backend} motion windows differ from the recorded measurements")
            require(motion_bounds(named_log(logs, f"{backend}-motion.log")) == (start, end),
                    f"{backend} workload differs from the recorded measurements")


def verify_stream(ctx, log, peer, *, frames=1):
    start = offset = same_stream(log, peer)
    cutoff = after_us = time.monotonic_ns() // 1000
    deadline = time.monotonic() + CONNECT_TIMEOUT_S
    for _ in range(frames):
        ctx.request_frame(log)
        while (remaining := deadline - time.monotonic()) > 0:
            ack = ctx.wait(log, stream_event(peer), offset, timeout=remaining)
            offset += ack.end()
            require(ack[1] is not None, f"Tablet connection {peer} disconnected or was replaced in {log.name}")
            if int(ack[1]) > after_us:
                after_us = int(ack[1])
                break
        else:
            raise OSError(f"No fresh decoder ACK from connection {peer} in {log.name}")
    end = same_stream(log, peer)
    ctx.record_stream_evidence(log, peer, start, end, cutoff, frames)


def stop_app(ctx, label):
    success(ctx.adb(label, "shell", "am", "force-stop", APP), "Could not stop the app")


def restart_app(ctx, label):
    stop_app(ctx, label + "-stop")
    launch_app(ctx, label + "-start")


def restart_stream(ctx, log, label, previous):
    stop_app(ctx, label + "-stop")
    offset = len(read_log(log))
    launch_app(ctx, label + "-start")
    return wait_connected_stream(ctx, log, offset, previous)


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


def fakeclient_command(seconds, size):
    return [PYTHON, "bench/fakeclient.py", seconds, size, str(SYNTHETIC_PORT)]


def fakeclient(ctx, label, seconds="5", size="2560x1600"):
    output = success(ctx.command(label, *fakeclient_command(seconds, size), timeout=25),
                     f"Fake client failed; see {label}.log")
    require(KEYFRAME_RECEIVED in output, "Fake client did not receive a keyframe")


def trace_motion():
    import motion as workload

    class TimedScroller(workload.Scroller):
        def _tick(self, *args):
            now = time.monotonic()
            if bounds[0] is None:
                bounds[0] = now
            bounds[1] = now
            return super()._tick(*args)

    bounds = [None, None]
    workload.Scroller = TimedScroller
    del sys.argv[1]
    workload.main()
    if bounds[0] is not None:
        print(f"hwcheck: workload {bounds[0]} {bounds[1]}")


def motion(ctx, label, seconds):
    result = ctx.command(label, PYTHON, str(Path(__file__).resolve()), "_trace_motion", "meta", str(seconds),
                         timeout=seconds + 15)
    out = success(result, "Motion benchmark failed")
    return motion_bounds(out + "\n" + result.stderr.decode(errors="replace"))


def motion_bounds(text):
    bounds = re.search(r"^hwcheck: workload ([\d.]+) ([\d.]+)$", text, re.MULTILINE)
    require(bounds and "no monitor matched" not in text,
            "Motion benchmark did not render on the virtual monitor")
    start, end = map(float, bounds.groups())
    require(end > start, "Motion benchmark rendered no sustained workload")
    return start, end


def hello(version=None, width=2560, height=1600, codecs=3):
    if version is None:
        version = daemon_module().VERSION
    return record(b"H", b"TABD" + struct.pack("<HIIII", version, width, height, 244, codecs))


def connect_peer(receive_buffer=None, *, port=SYNTHETIC_PORT):
    peer = socket.socket()
    try:
        peer.settimeout(10)
        if receive_buffer is not None:
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        peer.connect(("127.0.0.1", port))
    except BaseException:
        peer.close()
        raise
    return peer


def record(kind, payload):
    return daemon_module().pack_msg(kind.decode("ascii"), payload)


def read_record(stream):
    head = stream.read(RECORD_HEADER.size)
    require(len(head) == RECORD_HEADER.size, "Peer closed before a record arrived")
    kind, length = RECORD_HEADER.unpack(head)
    require(length <= daemon_module().MAX_MSG, "Peer advertised an oversized record")
    body = stream.read(length)
    require(len(body) == length, "Peer closed inside a record")
    return kind, body


def serve_tablet(ctx, label, exchange):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", PORT))
        listener.listen(2)
        listener.settimeout(20)
        success(ctx.adb(label + "-reverse", "reverse", ADB_PORT, ADB_PORT),
                "Could not arm adb reverse")
        try:
            restart_app(ctx, label)
            return exchange(listener)
        finally:
            ctx.adb(label + "-remove-reverse", "reverse", "--remove", ADB_PORT)


@contextmanager
def accepted_tablet(listener):
    peer, _ = listener.accept()
    with peer, peer.makefile("rb") as stream:
        peer.settimeout(20)
        kind, payload = read_record(stream)
        version = daemon_module().VERSION
        require(kind == b"H" and payload[:6] == b"TABD" + struct.pack("<H", version),
                f"Expected Android's v{version} hello")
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
            with ctx.runner.process(fakeclient_command("30", "2560x1600"), peer_log):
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


def require_no_capture_node(nodes, node):
    require(not re.search(rf'^\s*id {node},|(?:node|media)\.name = "tabdisplay"', nodes, re.M),
            "The capture PipeWire node is still present")


def check_clean_shutdown(ctx):
    with ctx.daemon(local=True, trace="shutdown") as log:
        fakeclient(ctx, "peer")
        started = ctx.wait(log, r"starting .*tdcap --node (\d+) ")
    require(clean_capture_shutdown(read_log(log)), "No clean tdcap exit before kill fallback")
    require(ctx.command("tdcap-processes", "pgrep", "-x", "tdcap").returncode == 1,
            "tdcap is still running or pgrep failed")
    nodes = success(ctx.command("pipewire-nodes", "pw-cli", "ls", "Node"), "Could not list PipeWire nodes")
    require_no_capture_node(nodes, started[1])
    return "tdcap exited with status 0 before fallback; no tdcap process or capture node remains."


def check_codecs_dmabuf(ctx):
    for codec in ("h264", "hevc"):
        with ctx.daemon(codec, "--codec", codec, "--encoder", "vaapi", local=True) as log:
            fakeclient(ctx, f"{codec}-peer")
            ctx.wait(log, r"tdcap: using VAAPI encoder", timeout=5)
            ctx.wait(log, DMABUF_FORMAT, timeout=5)
    return "H.264 and HEVC negotiated DRM modifiers and each delivered a keyframe."


def check_cursor(ctx):
    notes, statuses = [], []
    for mode in ("overlay", "embedded"):
        try:
            status, note = check_cursor_mode(ctx, mode)
        except CheckSkipped as exc:
            if "fail" not in statuses:
                raise
            status, note = "skip", str(exc)
        statuses.append(status)
        notes.append(f"{mode}: {status}" + (f" ({note})" if note else ""))
    return next(status for status in ("fail", "skip", "pass") if status in statuses), "; ".join(notes)


def check_cursor_mode(ctx, mode):
    with ctx.daemon(mode, "--cursor", mode, trace="cursor") as log:
        peer = wait_connected_stream(ctx, log)
        ctx.ready(f"{mode}: Move the cursor over light and dark content. Inspect transparent edges and click alignment.")
        ctx.ready("Move the cursor off the tablet so it is hidden. Leave the mouse still.")
        verify_stream(ctx, log, peer)
        peer = restart_stream(ctx, log, f"{mode}-hidden-reconnect", peer)
        ctx.ready("Check the cursor is still hidden after reconnect. Move it back in and out to verify show/hide.")
        verdict = ctx.judge(f"{mode}: Were alpha, hotspot, visibility, and the hidden reconnect correct?")
        if verdict[0] == "pass":
            verify_stream(ctx, log, peer)
        return verdict


def check_reconnect(ctx):
    with ctx.daemon(trace="reconnect") as log:
        peer = wait_connected_stream(ctx, log)
        first = ctx.wait(log, r"tablet connected: (\d+)x(\d+)")
        same_offset = len(read_log(log))
        restart_stream(ctx, log, "same-size", peer)
        ctx.wait(log, f"tablet connected: {first[1]}x{first[2]}", same_offset)
        require("starting " not in read_log(log)[same_offset:], "Same-size reconnect restarted capture")
    # Android advertises its physical panel size, even after adb wm size.
    with ctx.daemon("changed-size", local=True) as log:
        size = f"{first[1]}x{first[2]}"
        new_size = "1920x1080" if size == "1280x720" else "1280x720"
        fakeclient(ctx, "original-size-peer", size=size)
        offset = len(read_log(log))
        fakeclient(ctx, "changed-size-peer", size=new_size)
        ctx.wait(log, "removing the virtual monitor \\(tablet size changed\\)", offset)
        ctx.wait(log, rf"starting .* --size {new_size} ", offset)
    with ctx.daemon("tablet-recovery") as log:
        wait_stream(ctx, log)
    return "Tablet reconnected without restarting capture; a changed-size test peer restarted capture and got a keyframe."


def check_idle_stall(ctx):
    with ctx.daemon("idle", trace="continuity") as log:
        peer = wait_connected_stream(ctx, log)
        ctx.ready("Leave the tablet and mouse idle. The script will check the connection after 30 seconds.")
        time.sleep(30)
        verify_stream(ctx, log, peer)
    with ctx.daemon("stall", local=True, trace="stalled-write") as log:
        with connect_peer(receive_buffer=1024) as peer:
            peer.sendall(hello())
            ctx.wait(log, STALL_TIMEOUT, timeout=20)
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
    with ctx.daemon(layout_name=path.name, trace="reconnect") as log:
        peer = wait_connected_stream(ctx, log)
        offset = len(read_log(log))
        ctx.ready("In Settings → Displays, move the virtual monitor to a different position and apply.")
        ctx.wait(log, "remembered layout:", offset)
        verify_stream(ctx, log, peer)
        saved = json.loads(path.read_text())
        (ctx.directory / "saved-layout.json").write_text(json.dumps(saved, indent=2) + "\n")
        offset = tablet_hotplug(ctx, log, peer)
        applied = ctx.wait(log, r"layout applied: (\[.*\])", offset)
        require(layout_matches(saved, ast.literal_eval(applied[1])), f"Restored layout differs from {path.name}")
    return "Unplug removed the monitor; reconnect restored the saved position and scale."


def tablet_hotplug(ctx, log, peer):
    offset = len(read_log(log))
    ctx.ready("Unplug the USB data cable from the tablet.")
    ctx.wait(log, "tablet unplugged", offset)
    ctx.wait(log, r"removing the virtual monitor \(tablet unplugged\)", offset)
    offset = len(read_log(log))
    ctx.ready("Plug the USB data cable back in.")
    ctx.wait(log, "tablet is up: adb reverse armed", offset)
    wait_connected_stream(ctx, log, offset, peer)
    return offset


def check_input(ctx):
    for branch, trace in (("startup", "continuity"), ("late", "late-layout")):
        with ctx.daemon(branch, trace=trace) as log:
            peer = wait_connected_stream(ctx, log)
            if branch == "late":
                ctx.wait(log, "virtual monitor did not appear in the layout", timeout=25)
                if "touch and pen devices created" not in read_log(log):
                    ctx.ready("The startup deadline was forced. Apply a display arrangement change to trigger MonitorsChanged.")
                    verify_stream(ctx, log, peer)
            ctx.wait(log, "touch and pen devices created")
            observer = ctx.directory / f"{branch}-inputwatch.log"
            with ctx.runner.process([PYTHON, "bench/inputwatch.py", "meta"], observer) as process:
                ctx.wait(observer, f"{INPUT_ATTACHED}|{INPUT_MISSING}", process=process)
                require_input_observer(read_log(observer), observer.name)
                ctx.ready(f"{branch.capitalize()} mapping: tap all four tablet corners, then draw with the pen.")
                verify_stream(ctx, log, peer)
                require_input_observer(read_log(observer), observer.name)
    return ctx.judge("Did touch and pen land on the tablet in both startup and deferred cases?")


def check_reverse(ctx):
    with ctx.daemon(trace="reconnect") as log:
        peer = wait_connected_stream(ctx, log)
        tablet_hotplug(ctx, log, peer)
        rules = success(ctx.adb("reverse-list", "reverse", "--list"), "Could not list reverse rules")
        require(any(line.split()[-2:] == [ADB_PORT, ADB_PORT] for line in rules.splitlines()),
                f"adb reverse did not restore {ADB_PORT}")
    return "Reverse rule and stream both returned after USB replug."


def check_refinement(ctx):
    for mode in ("vbr", "cbr"):
        with ctx.daemon(mode, "--rc", mode, trace="refine") as log:
            peer = wait_connected_stream(ctx, log)
            ctx.ready(f"{mode.upper()}: Drag a window with detailed text on the tablet display, then hold it still. "
                      "Watch whether the image sharpens shortly after motion stops.")
            verify_stream(ctx, log, peer)
    return ctx.judge("Did the idle image sharpen after motion stopped in both VBR and CBR?")


def check_install(ctx):
    ctx.say("Running host-build; details in host-build.log.")
    success(ctx.command("host-build", "make", "-C", "host", timeout=600), "host-build failed")
    ctx.tablet()
    ctx.say("Running apk-build; details in apk-build.log.")
    success(ctx.command("apk-build", "./gradlew", "assembleDebug", cwd=ROOT / "android", timeout=600),
            "apk-build failed")
    apk = ROOT / "android/app/build/outputs/apk/debug/app-debug.apk"
    success(ctx.adb("apk-install", "install", "-r", str(apk), timeout=120), "APK installation failed")
    ctx.build_install_succeeded = True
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
        ctx.observe("version-sockets", "v4 peer closed")
        ctx.wait(log, "rejected connection: client speaks v4, daemon v5")
        fakeclient(ctx, "v5-recovery")
    ctx.tablet()
    since = tablet_time(ctx, "version-clock")

    def version_four(listener):
        with accepted_tablet(listener) as (peer, _stream):
            peer.sendall(config(4, 1280, 720))
            require(peer.recv(1) == b"", "v5 Android did not close after the v4 config")
            ctx.observe("version-sockets", "v4 host closed")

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
    with ctx.daemon(trace="reconnect") as log:
        peer = wait_connected_stream(ctx, log)
        ctx.ready("Park the cursor on a distinct feature on the tablet. Leave it stationary for all three screenshots.")
        verify_stream(ctx, log, peer)
        with resize_tablet(ctx):
            ctx.ready("Inspect the stationary pointer after the resize.")
            verify_stream(ctx, log, peer)
            ctx.screenshot("resize")
            offset = len(read_log(log))
            success(ctx.adb("surface-home", "shell", "input", "keyevent", "KEYCODE_HOME"), "Could not leave the app")
            ctx.wait(log, "tablet disconnected", offset)
            offset = len(read_log(log))
            launch_app(ctx, "surface-return")
            peer = wait_connected_stream(ctx, log, offset, peer)
            ctx.ready("Inspect the pointer after leaving and returning to the video surface.")
            verify_stream(ctx, log, peer)
            ctx.screenshot("surface-recreation")
            peer = restart_stream(ctx, log, "pointer-reconnect", peer)
            ctx.ready("Inspect the pointer after restarting the app and reconnecting.")
            verify_stream(ctx, log, peer)
            ctx.screenshot("reconnect")
    return ctx.judge("Did the pointer stay on the same feature after all three events?")


def codec_trial_tuned(codec, label, host, android, peer):
    negotiated = re.findall(r"tablet connected: .*; selected codec (\w+) \(", host)
    sessions = list(re.finditer(r"\btabdisplay\s*:\s+connected: \d+x\d+ (H\.264|HEVC)[^\S\n]*$",
                                android, re.M))
    require(len(negotiated) == len(sessions) == 1
            and re.findall(rf"{CONNECTION}(\d+)\b", host) == [peer]
            and "tablet disconnected" not in host,
            f"{label} trial did not have one uninterrupted host and Android connection; retry the check")
    require(negotiated[0] == codec, f"Requested {label}, but the daemon negotiated {negotiated[0]}")
    require(sessions[0][1] == label, f"Android did not report a current {label} session")
    decoders = re.findall(r"\btabdisplay\s*:\s+decoder (\S+)( \(tuned\))?[^\S\n]*$",
                          android[sessions[0].end():], re.M)
    require(len(decoders) == 1, f"Android did not report one started {label} decoder")
    return bool(decoders[0][1])


def check_tablet_codecs(ctx):
    missing_low_latency = []
    for codec, label in (("h264", "H.264"), ("hevc", "HEVC")):
        stop_app(ctx, f"{codec}-stop")
        since = tablet_time(ctx, f"{codec}-clock")
        with ctx.daemon(codec, "--codec", codec, trace="codec") as log:
            launch_app(ctx, f"{codec}-start")
            peer = wait_connected_stream(ctx, log)
            evidence = logcat(ctx, f"{codec}-logcat", since)
            if not codec_trial_tuned(codec, label, read_log(log), evidence, peer):
                missing_low_latency.append(label)
            ctx.ready(f"Move a window on the tablet display and inspect {label} video for corruption or black frames.")
            verify_stream(ctx, log, peer)
    verdict = ctx.judge("Did both codecs display clean video?")
    if verdict[0] == "pass" and missing_low_latency:
        return "skip", "Low-latency configuration not confirmed for " + ", ".join(missing_low_latency)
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
    count = daemon_module().MAX_MSG - len(body) - len(prefix) - 1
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
        ctx.observe("decoder-sockets", "source keyframe received")
    padded = padded_keyframe(frame)
    version, limit = daemon_module().VERSION, daemon_module().MAX_MSG
    since = tablet_time(ctx, "buffer-clock")

    def exercise(listener):
        near_ok = False
        with accepted_tablet(listener) as (peer, stream):
            peer.sendall(config(version, 1280, 720))
            try:
                peer.sendall(record(b"V", padded))
                wait_ack(stream, frame[:8])
                near_ok = True
                ctx.observe("decoder-sockets", "near-limit ACK received")
            except OSError as exc:
                ctx.say(f"No ACK for the near-limit access unit: {exc}")
        with accepted_tablet(listener) as (peer, _stream):
            peer.sendall(config(version, 1280, 720) + RECORD_HEADER.pack(b"V", limit + 1))
            require(peer.recv(1) == b"", "Android did not close the over-limit connection")
            ctx.observe("decoder-sockets", "oversized peer closed")
        with accepted_tablet(listener) as (peer, stream):
            peer.sendall(config(version, 1280, 720) + record(b"V", frame))
            wait_ack(stream, frame[:8])
            ctx.observe("decoder-sockets", "recovery ACK received")
        return near_ok

    near_ok = serve_tablet(ctx, "buffer-test", exercise)
    evidence = logcat(ctx, "decoder-limit-logcat", since)
    require(f"bad message length {limit + 1}" in evidence, "Android did not log the oversized record")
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
    if api != CHARGER_API:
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
    windows = []
    for line in log.splitlines():
        _, marker, payload = line.partition(MOTION_WINDOW)
        if marker:
            window = json.loads(payload)
            if start <= window["start"] < window["end"] <= end:
                windows.append(window)
    return windows


def recorded_motion_windows(text, start, end, path):
    windows = motion_samples(text, start, end)
    for window in windows:
        if window["stats"]:
            window["stats"] = {**window["stats"], "log_path": path}
    return windows


def motion_trial(ctx, backend):
    with ctx.daemon(backend, "--encoder", backend, trace="motion") as log:
        wait_stream(ctx, log)
        expected = "VAAPI" if backend == "vaapi" else backend
        ctx.wait(log, f"tdcap: using {expected} encoder")
        start, end = motion(ctx, f"{backend}-motion", MOTION_DURATION_S)
        windows = recorded_motion_windows(read_log(log), start, end, str(log.relative_to(log.parent.parent)))
    samples = [StatsSample.from_dict(window["stats"]) for window in windows if window["stats"]]
    measurement = ctx.measurements[backend]
    measurement.update(workload={"start": start, "end": end}, complete_windows=len(windows),
                       windows=windows)
    require(len(windows) >= MIN_MOTION_WINDOWS,
            f"Expected at least two complete motion stats windows; recorded {len(windows)}")
    require(all(sample.backend == backend for sample in samples),
            f"Motion stats for {backend} contain mixed, unknown, or unexpected encoder provenance.")
    for sample in samples:
        validate_sample_ranges(sample)
    for window in windows:
        validate_cpu(window["cpu_seconds"])
    measurement.update(benchmark_measurements(samples))
    durations = [window["end"] - window["start"] for window in windows]
    elapsed = sum(durations)
    measurement["min_window_acks_per_second"] = min(window["ack_count"] / duration
                                                   for window, duration in zip(windows, durations))
    names = ("tdcap", "tabdisplayd")
    measurement["acks_per_second"] = sum(window["ack_count"] for window in windows) / elapsed
    measurement["cpu_percent_of_one_core"] = {
        name: 100 * sum(window["cpu_seconds"][name] for window in windows) / elapsed
        for name in names if all(name in window["cpu_seconds"] for window in windows)
    }
    require(len(samples) == len(windows) and all(window["ack_count"] for window in windows),
            "At least one complete motion window had no frames or decoder-release ACKs.")
    cpu = measurement["cpu_percent_of_one_core"]
    require(all(name in cpu for name in names), "Could not measure CPU usage for both host processes.")
    latency = measurement[ACK_LATENCY]
    summary = (f"{backend}: {measurement['fps']:.1f} fps, {measurement['acks_per_second']:.1f} ACK/s; "
               f"{ACK_LATENCY} p50 {latency['p50']:.1f}, p95 {latency['p95']:.1f}, max {latency['max']:.1f}; "
               f"CPU (one core = 100%): tdcap {cpu['tdcap']:.1f}%, tabdisplayd {cpu['tabdisplayd']:.1f}%.")
    ctx.say(summary)
    if backend == "vaapi":
        require(meets_baseline(measurement) and measurement["min_window_acks_per_second"] >= VAAPI_MIN_ACKS_PER_SECOND,
                f"VAAPI baseline missed: {VAAPI_BASELINE_FPS:.1f} fps, "
                f"p50 ≤ {VAAPI_MAX_P50_MS:.1f} ms, p95 ≤ {VAAPI_MAX_P95_MS:.1f} ms, "
                f"and at least {VAAPI_MIN_ACKS_PER_SECOND:.1f} ACK/s in every window.")


def check_motion(ctx):
    errors = []
    for backend in ("vaapi", "x264"):
        ctx.measurements[backend] = {}
        try:
            motion_trial(ctx, backend)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            ctx.measurements[backend]["error"] = str(exc)
            errors.append(f"{backend}: {exc}")
    require(not errors, " ".join(errors))
    return "VAAPI met the motion baseline; VAAPI and x264 measurements recorded."


def check_shm_x264(ctx):
    with ctx.daemon("shm-x264", "--encoder", "x264") as log:
        ctx.wait(log, r"tdcap: using x264 encoder")
        ctx.wait(log, CAPTURE_FORMAT)
        ctx.wait(log, CAPTURE_COUNT)
        wait_stream(ctx, log)
    return ("Mutter/PipeWire supplied frames to x264 and the tablet acknowledged decoding. "
            "tdcap's x264 path only accepts shared-memory buffers (MemFd or MemPtr).")


def check_forced_x264(ctx):
    with ctx.daemon("forced-x264", "--encoder", "x264", trace="continuity") as log:
        ctx.wait(log, r"tdcap: using x264 encoder")
        peer = wait_connected_stream(ctx, log)
        verdict = ctx.judge("x264 is active and decoder ACKs arrived. Do moving windows display correctly on the tablet?")
        if verdict[0] == "pass":
            verify_stream(ctx, log, peer)
        return verdict


def check_hevc_refusal(ctx):
    hevc_mask = 1 << daemon_module().CODEC_IDS["hevc"]
    with ctx.daemon("hevc-refusal", "--encoder", "x264", trace="hevc-refusal") as log:
        launch_app(ctx, "hevc-refusal-start")
        peer_id = wait_connected_stream(ctx, log)
        offset = len(read_log(log))
        ctx.say("Injecting a synthetic HEVC-only peer; the real tablet should stay connected.")
        with connect_peer(port=PORT) as peer:
            peer.sendall(hello(codecs=hevc_mask))
            require(peer.recv(1) == b"", "The daemon did not close the synthetic HEVC-only connection")
        ctx.observe("hevc-socket", "HEVC-only peer closed")
        ctx.wait(log, hevc_refusal_event(), offset)
        ctx.ready("Move a window on the tablet display to generate fresh frames on the original connection.")
        verify_stream(ctx, log, peer_id, frames=2)
    return "The synthetic HEVC-only peer was refused; the original tablet continued sending decoder-release ACKs."


CAPTURE = "Laptop — capture helper (GNOME and VAAPI)"
DAEMON = "Laptop and tablet — daemon"
TABLET = "Tablet — Android app and wire v5"
MEDIA = ("desktop_wayland", "pipewire", "python_gi")
AUTO_H264 = (*MEDIA, "vaapi_h264", "x264")
AUTO_STREAM = (*AUTO_H264, "vaapi_hevc")
CHECKS = (
    CheckSpec(1, "repeated-eof", CAPTURE, "Repeated EOF, idle and mid-write", check_repeated_eof,
              logs=("daemon.log", "idle-peer-1.log", "idle-peer-2.log", "recovery-peer.log"),
              capabilities=(*AUTO_H264, "gtk4")),
    CheckSpec(2, "clean-shutdown", CAPTURE, "Clean shutdown without leftover process or node", check_clean_shutdown,
              logs=("daemon.log", "peer.log", "tdcap-processes.log", "pipewire-nodes.log"),
              capabilities=(*AUTO_H264, "pipewire_cli")),
    CheckSpec(3, "codecs-dmabuf", CAPTURE, "H.264 and HEVC encoding and DMA-BUF", check_codecs_dmabuf,
              logs=("h264.log", "hevc.log", "h264-peer.log", "hevc-peer.log"), backends=("vaapi",),
              capabilities=(*MEDIA, "vaapi_h264", "vaapi_hevc")),
    CheckSpec(4, "cursor-metadata", CAPTURE, "Overlay and embedded cursor alpha, hotspot, visibility, and hidden reconnect",
              check_cursor, requires_tablet=True, logs=("overlay.log", "embedded.log"),
              fresh_streams=(("overlay.log", 2), ("embedded.log", 2)),
              capabilities=(*AUTO_STREAM, "xwayland")),
    CheckSpec(5, "reconnect-resize", DAEMON, "Same-size and changed-size reconnect", check_reconnect,
              requires_tablet=True, logs=("daemon.log", "changed-size.log", "original-size-peer.log",
                                          "changed-size-peer.log", "tablet-recovery.log"),
              capabilities=AUTO_STREAM),
    CheckSpec(6, "idle-and-stalled-write", DAEMON, "Idle connection and stalled-write timeout", check_idle_stall,
              requires_tablet=True, logs=("idle.log", "stall.log", "stalled-write-recovery.log"),
              fresh_streams=(("idle.log", 1),),
              capabilities=AUTO_STREAM),
    CheckSpec(7, "hotplug-layout", DAEMON, "Monitor hotplug and layout restore", check_hotplug,
              requires_tablet=True, logs=("daemon.log", "saved-layout.json"), fresh_streams=(("daemon.log", 1),),
              capabilities=AUTO_STREAM),
    CheckSpec(8, "input-mapping", DAEMON, "Startup and late touch and pen mapping", check_input,
              requires_tablet=True, logs=("startup.log", "late.log", "startup-inputwatch.log", "late-inputwatch.log"),
              fresh_streams=(("startup.log", 1), ("late.log", 1)),
              capabilities=(*AUTO_STREAM, "gtk4", "uinput")),
    CheckSpec(9, "adb-reverse-recovery", DAEMON, "ADB reverse after USB unplug and replug", check_reverse,
              requires_tablet=True, logs=("daemon.log", "reverse-list.log"),
              capabilities=AUTO_STREAM),
    CheckSpec(10, "idle-refinement-rc", DAEMON, "VBR and CBR idle refinement", check_refinement,
              requires_tablet=True, logs=("vbr.log", "cbr.log"), fresh_streams=(("vbr.log", 1), ("cbr.log", 1)),
              capabilities=AUTO_STREAM),
    CheckSpec(11, "build-install-together", TABLET, "Build and install daemon and APK together (prerequisite; runs first)",
              check_install, requires_tablet=True, logs=("host-build.log", "apk-build.log", "apk-install.log", "daemon.log"),
              capabilities=(*AUTO_STREAM, "host_build", "android_build")),
    CheckSpec(12, "version-mismatch", TABLET, "Both v4/v5 version mismatches", check_versions,
              requires_tablet=True, logs=("daemon.log", "v5-recovery.log", "v4-rejection.log", "v5-android-recovery.log"),
              capabilities=AUTO_STREAM),
    CheckSpec(13, "pointer-placement", TABLET, "Pointer after resize, surface recreation, and reconnect", check_pointer,
              requires_tablet=True, logs=("daemon.log",), screenshots=("resize.png", "surface-recreation.png", "reconnect.png"),
              fresh_streams=(("daemon.log", 4),),
              capabilities=AUTO_STREAM),
    CheckSpec(14, "tablet-decode-codecs", TABLET, "H.264, HEVC, and low-latency decoding", check_tablet_codecs,
              requires_tablet=True, logs=("h264.log", "hevc.log", "h264-logcat.log", "hevc-logcat.log"),
              capabilities=AUTO_STREAM),
    CheckSpec(15, "decoder-buffer-limit", TABLET, "8 MiB input and over-limit recovery", check_decoder_limit,
              requires_tablet=True, logs=("source-keyframe.log", "decoder-limit-logcat.log"),
              capabilities=AUTO_H264),
    CheckSpec(16, CHARGER_CHECK, TABLET, "Charger disconnect on API 34", check_charger,
              requires_tablet=True, logs=("daemon.log", "android-api.log", "charger-logcat.log"),
              capabilities=AUTO_STREAM),
    CheckSpec(17, "motion-benchmark", "All", "VAAPI baseline and x264 motion comparison: fps, ACK latency, and CPU",
              check_motion, requires_tablet=True, logs=("vaapi.log", "x264.log"), benchmark=True, backends=("vaapi", "x264"),
              capabilities=(*AUTO_STREAM, "gtk4")),
    CheckSpec(18, "shm-x264", "Encoder and peer compatibility", "Mutter shared-memory capture with x264", check_shm_x264,
              requires_tablet=True, logs=("shm-x264.log",), backends=("x264",),
              capabilities=(*MEDIA, "x264")),
    CheckSpec(19, "forced-x264", "Encoder and peer compatibility", "Forced x264 stream decoded on the tablet", check_forced_x264,
              requires_tablet=True, logs=("forced-x264.log",), backends=("x264",),
              fresh_streams=(("forced-x264.log", 1),),
              capabilities=(*MEDIA, "x264")),
    CheckSpec(20, "hevc-refusal", "Encoder and peer compatibility", "HEVC-only peer refused without interrupting the existing tablet",
              check_hevc_refusal, requires_tablet=True, logs=("hevc-refusal.log",), backends=("x264",),
              capabilities=(*MEDIA, "x264")),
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
    samples = {"tablet": [], "fakeclient": []}
    backends = set()
    for path, peer_type in ctx.daemon_logs.items():
        if path.is_file():
            observed, used = parse_daemon_stats(read_log(path), peer_type, str(path.relative_to(ctx.directory.parent)))
            samples[peer_type].extend(observed)
            backends.update(used)
    facts = ctx.facts or {"hostname": None, "gpu": None, "tablet": None, "git_commit": None}
    identity = {**hardware_identity(facts), "commit": facts["git_commit"], "backend": sorted(backends)}
    return CheckOutcome(
        ctx.spec.number, ctx.spec.id, status, detail, note,
        [str(path.relative_to(ctx.directory.parent)) for path in files
         if path.name != "hold-pipe" and (status != "pass" or path.stat().st_size)],
        ctx.screenshots, samples["tablet"], samples["fakeclient"], ctx.measurements, identity,
        tablet=facts["tablet"], capabilities=check_capabilities(ctx.spec, facts),
        stream_evidence=ctx.stream_evidence, log_observations=ctx.log_observations,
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
    parser.add_argument("--serial", help="ADB USB serial; defaults to the only authorized USB device")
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


def summarize(report, requested, say):
    statuses = current_statuses(report.outcomes, report.machine_facts)
    selected = [statuses.get(spec.id) for spec in requested]
    remaining = sum(statuses.get(spec.id) != "pass" for spec in CHECKS)
    say(f"Selected checks: {selected.count('pass')} passed, {selected.count('fail')} failed, "
        f"{selected.count('skip')} skipped, {selected.count(None)} incomplete. "
        f"{remaining} of {len(CHECKS)} checks remain without a pass.")
    return "fail" in selected


def main(argv=None, runner=None, ask=input, say=print):
    args = parse_args(argv)
    if args.list:
        list_checks(say)
        return 0
    runner = runner or Runner()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output = args.resume or args.output or Path(f"hwcheck-results-{stamp}.json")
    report, requested = None, []
    try:
        if args.resume:
            report = RunReport.load(output)
            reject_dirty_resume(report.machine_facts)
            if args.artifacts_dir and args.artifacts_dir.resolve() != Path(report.artifacts_dir).resolve():
                raise ValueError("--resume must reuse the previous artifacts directory")
        else:
            if output.exists():
                raise ValueError(f"{output} already exists; use --resume to continue")
            artifacts = args.artifacts_dir or Path(f"hwcheck-artifacts-{stamp}")
            report = RunReport({}, str(artifacts.resolve()))
        serial = select_serial(runner, args.serial or os.environ.get("ADB_SERIAL"))
        facts = machine_facts(runner, serial)
        if args.resume:
            validate_resume(report.machine_facts, facts)
            report.machine_facts = {**facts, "encoder_backend": report.machine_facts["encoder_backend"]}
        else:
            report.machine_facts = facts
        requested = requested_checks(args.only, args.first or 1)
        selected = selected_checks(args.only, args.first or 1, report.outcomes, report.machine_facts)
        if not selected:
            say("No pending checks selected.")
            return int(summarize(report, requested, say))
        prerequisite = next((spec for spec in CHECKS if spec.id == "build-install-together"), None)
        if prerequisite:
            selected = [prerequisite, *(spec for spec in selected if spec != prerequisite)]
        root = Path(report.artifacts_dir)
        root.mkdir(parents=True, exist_ok=True)
        report.save(output)
        if serial:
            say("Warning: this run stops tabdisplay.service, replaces the installed APK, "
                "and temporarily changes tablet display settings.")
        else:
            say("No selected authorized USB tablet; only host-side work can run.")
            say("Warning: this run stops tabdisplay.service if active and attempts to restart it on exit.")

        def restore_error(message):
            say(message)
            report.service_restore_errors.append(message)
            report.save(output)

        prerequisite_failed = False
        with paused_service(runner, say, restore_error):
            for spec in selected:
                say(f"\n{spec.number}. {spec.title}")
                directory = Path(tempfile.mkdtemp(prefix=f"{spec.number:02}-{spec.id}-", dir=root))
                ctx = CheckSession(spec, directory, serial, runner, ask, say, facts)
                outcome = run_check(ctx)
                report.record(outcome)
                report.save(output)
                say(f"[{outcome.status.upper()}] {outcome.detail}")
                if (spec == prerequisite and not ctx.build_install_succeeded
                        and not (serial is None and outcome.status == "skip")):
                    say("Remaining checks did not run because the build/install prerequisite did not pass.")
                    prerequisite_failed = True
                    break
    except (QuitRun, KeyboardInterrupt, EOFError):
        if report is not None:
            summarize(report, requested, say)
        say(f"Stopped. Resume with: {resume_command(output, args)}")
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        say(f"Cannot run hardware checks: {exc}")
        return 1
    selected_failed = summarize(report, requested, say)
    say(f"Results: {output}\nArtifacts: {report.artifacts_dir}")
    return int(selected_failed or prerequisite_failed)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_trace_daemon"]:
        raise SystemExit(trace_daemon(sys.argv[2], Path(sys.argv[3])))
    if sys.argv[1:2] == ["_trace_motion"]:
        raise SystemExit(trace_motion())
    raise SystemExit(main())
