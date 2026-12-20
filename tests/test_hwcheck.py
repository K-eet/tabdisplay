import hashlib
import json
import re
import struct
import subprocess
import unittest
from contextlib import nullcontext
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from bench import hwcheck as hw


STAT = ("60.0 fps, 8.3 Mbit/s | dequeue->ack ms: p50 39.6 p95 56.9 max 62.1"
        " | encode 11.2, relay 0.1, tablet 15.6, link rtt 2.9")


class FakeRunner:
    def __init__(self, responses=None):
        self.responses = {
            ("adb", "devices", "-l"): (0, b"tablet device usb:1-2\n"),
            ("git", "rev-parse", "HEAD"): (0, b"revision-one"),
            ("git", "status", "--porcelain", "--untracked-files=no"): (0, b""),
            **(responses or {}),
        }
        self.commands = []

    def command(self, *args, **kwargs):
        self.commands.append(args)
        code, out = self.responses.get(args, (1, b""))
        return subprocess.CompletedProcess(args, code, out, b"")


class CheckRegistryTest(unittest.TestCase):
    def test_all_20_checks_are_registered_in_order(self):
        self.assertEqual([check.number for check in hw.CHECKS], list(range(1, 21)))
        self.assertEqual([check.id for check in hw.CHECKS], [
            "repeated-eof", "clean-shutdown", "codecs-dmabuf", "cursor-metadata",
            "reconnect-resize", "idle-and-stalled-write", "hotplug-layout",
            "input-mapping", "adb-reverse-recovery", "idle-refinement-rc",
            "build-install-together", "version-mismatch", "pointer-placement",
            "tablet-decode-codecs", "decoder-buffer-limit", "charger-disconnect-api34",
            "motion-benchmark", "shm-x264", "forced-x264", "hevc-refusal",
        ])
        self.assertEqual([spec.run for spec in hw.CHECKS], [
            hw.check_repeated_eof, hw.check_clean_shutdown, hw.check_codecs_dmabuf, hw.check_cursor,
            hw.check_reconnect, hw.check_idle_stall, hw.check_hotplug, hw.check_input, hw.check_reverse,
            hw.check_refinement, hw.check_install, hw.check_versions, hw.check_pointer, hw.check_tablet_codecs,
            hw.check_decoder_limit, hw.check_charger, hw.check_motion, hw.check_shm_x264,
            hw.check_forced_x264, hw.check_hevc_refusal,
        ])

    def test_number_selection_and_resume_ignore_completed_but_keep_skips(self):
        args = hw.parse_args(["--only", "1,3,9,17", "--from", "3", "--resume", "record.json"])
        history = [hw.CheckOutcome(3, "codecs-dmabuf", "pass",
                                   capabilities=hw.check_capabilities(hw.CHECKS[2], {})),
                   hw.CheckOutcome(9, "adb-reverse-recovery", "skip"),
                   hw.CheckOutcome(17, "motion-benchmark", "fail")]
        self.assertEqual([item.number for item in hw.selected_checks(args.only, args.first, history, {"tablet": None})], [9, 17])
        self.assertEqual(hw.selected_checks({1}, 2, [], {"tablet": None}), [])
        self.assertEqual(args.resume, Path("record.json"))

    def test_invalid_check_number(self):
        for value in ("0", "1,21", "not-a-number", "1,"):
            with self.subTest(value=value):
                with self.assertRaises(hw.argparse.ArgumentTypeError):
                    hw.check_numbers(value)

    def test_list_prints_all_checks_without_touching_system(self):
        printed = []
        runner = FakeRunner()
        self.assertEqual(hw.main(["--list"], runner=runner, say=printed.append), 0)
        self.assertEqual(len(printed), 25)
        self.assertIn("  1. repeated-eof:", printed[1])
        self.assertTrue(any(" 17. motion-benchmark:" in line for line in printed))
        self.assertIn(" 20. hevc-refusal:", printed[-1])
        self.assertEqual(runner.commands, [])


class StatsTest(unittest.TestCase):
    @staticmethod
    def window(start, end, frames=True, backend="vaapi"):
        return {"start": start, "end": end, "ack_count": 300 if frames else 0,
                "cpu_seconds": {"tdcap": 7.5, "tabdisplayd": 1.0},
                "stats": hw.parse_stats(STAT, backend=backend)[0].to_dict() if frames else None}

    def test_parse_real_log_prefix_and_optional_in_flight_suffix(self):
        log = f"2026-11-25 12:00:00,417 INFO  {STAT} | in flight 1\nnot a stats line\n{STAT}\n"
        self.assertEqual(hw.parse_stats(log), [
            hw.StatsSample(60.0, 8.3, 39.6, 56.9, 62.1, 11.2, 0.1, 15.6, 2.9)
        ] * 2)

    def test_ignore_incomplete_or_malformed_stats(self):
        for text in ("", "60 fps", STAT.replace("p50", "median"),
                     STAT.replace("60.0", "-60.0"), STAT.replace("39.6", "39..6")):
            self.assertEqual(hw.parse_stats(text), [], text)

    def test_backend_snapshot_wins_when_report_prints_after_new_encoder_starts(self):
        vaapi = "tdcap: using VAAPI encoder (h264_vaapi)"
        x264 = "tdcap: using x264 encoder (H.264)"
        log = "\n".join((vaapi, x264, *(f"{STAT} | backend {backend} | in flight 1"
                                       for backend in ("vaapi", "mixed", "x264")), STAT))
        samples, observed = hw.parse_daemon_stats(log, "tablet", "trial/daemon.log")
        self.assertEqual([sample.backend for sample in samples],
                         ["vaapi", "mixed", "x264", "unknown"])
        self.assertEqual(observed, {"vaapi", "x264"})

    def test_motion_only_compares_full_windows_from_during_the_load(self):
        windows = [self.window(100, 105), self.window(105, 110),
                   self.window(110, 115, frames=False), self.window(115, 120)]
        log = "\n".join(f"INFO {hw.MOTION_WINDOW}{json.dumps(window)}" for window in windows)
        self.assertEqual(hw.motion_samples(log, 104.75, 119.25), windows[1:3])
        self.assertEqual(hw.motion_samples("", 0, 10), [])

    def test_motion_reads_workload_boundaries_and_rejects_missing_ticks(self):
        ctx = Mock(spec=hw.CheckSession)
        ctx.command.return_value = subprocess.CompletedProcess([], 0, b"hwcheck: workload 405.3 425.1\n", b"")
        self.assertEqual(hw.motion(ctx, "motion", 20), (405.3, 425.1))
        self.assertEqual(ctx.command.call_args.args[-3:], ("_trace_motion", "meta", "20"))
        ctx.command.return_value = subprocess.CompletedProcess([], 0, b"monitor: Meta-0", b"")
        with self.assertRaisesRegex(OSError, "did not render"):
            hw.motion(ctx, "motion", 20)

    def test_baseline_uses_lowest_fps_and_highest_latencies_in_full_windows(self):
        reference, = hw.parse_stats(STAT)
        self.assertTrue(hw.meets_baseline(hw.benchmark_measurements([reference])))
        for field, bad in (("60.0", "59.9"), ("39.6", "41.1"), ("56.9", "57.1"), ("39.6", "0.0")):
            with self.subTest(field=field, bad=bad):
                samples = [reference, *hw.parse_stats(STAT.replace(field, bad))]
                self.assertFalse(hw.meets_baseline(hw.benchmark_measurements(samples)))
        self.assertFalse(hw.meets_baseline(hw.benchmark_measurements([])))
        metric = "dequeue_to_decoder_release_ack_ms"
        faster = hw.parse_stats(STAT.replace("39.6", "29.6").replace("56.9", "46.9"))[0]
        self.assertEqual(hw.benchmark_measurements([reference, faster])[metric],
                         {"p50": 39.6, "p95": 56.9, "max": 62.1})

    def test_motion_check_requires_two_complete_windows(self):
        for count in (0, 1, 2):
            trials = [[self.window(i, i + 5, backend=backend) for i in (5, 10)][:count]
                      for backend in ("vaapi", "x264")]
            with self.subTest(count=count), patch.object(hw, "motion", return_value=(1, 20)) as motion, \
                    patch.object(hw, "read_log"), patch.object(hw, "motion_samples", side_effect=trials):
                ctx = Mock(spec=hw.CheckSession)
                ctx.daemon.return_value = nullcontext(Path("daemon.log"))
                ctx.measurements = {}
                ctx.say = Mock()
                if count < 2:
                    with self.assertRaisesRegex(OSError, f"at least two .* recorded {count}"):
                        hw.check_motion(ctx)
                else:
                    self.assertIn("VAAPI met", hw.check_motion(ctx))
                    self.assertIn("60.0 fps", ctx.say.call_args.args[0])
                    self.assertIn(hw.ACK_LATENCY, ctx.say.call_args.args[0])
                    self.assertEqual(ctx.measurements["x264"]["acks_per_second"], 60)
                    raw = ctx.measurements["x264"]["windows"][0]["stats"]
                    self.assertEqual((raw["backend"], raw["log_path"]), ("x264", "daemon.log"))
                    self.assertEqual(ctx.measurements["vaapi"]["cpu_percent_of_one_core"],
                                     {"tdcap": 150, "tabdisplayd": 20})
                self.assertEqual(motion.call_args_list, [call(ctx, "vaapi-motion", 20), call(ctx, "x264-motion", 20)])
                self.assertEqual(ctx.daemon.call_args_list, [
                    call("vaapi", "--encoder", "vaapi", trace="motion"),
                    call("x264", "--encoder", "x264", trace="motion")])
                self.assertEqual(ctx.measurements["vaapi"]["complete_windows"], count)

    def test_motion_checks_zero_ack_windows_but_only_applies_vaapi_baseline_to_vaapi(self):
        slow = self.window(5, 10)
        slow["stats"]["fps"] = 30
        slow_x264 = {**slow, "stats": {**slow["stats"], "backend": "x264"}}
        quiet = self.window(10, 15, frames=False)
        low_acks = {**self.window(10, 15), "ack_count": 100}
        mixed = self.window(10, 15, backend="mixed")
        ctx = Mock(spec=hw.CheckSession)
        ctx.measurements = {"vaapi": {}, "x264": {}}
        ctx.daemon.return_value = nullcontext(Path("daemon.log"))
        ctx.say = Mock()
        with patch.object(hw, "motion", return_value=(1, 20)), patch.object(hw, "read_log"), \
                patch.object(hw, "motion_samples", side_effect=[
                    [slow, slow], [slow_x264, slow_x264], [slow_x264, quiet],
                    [self.window(5, 10), low_acks], [self.window(5, 10), mixed],
                ]):
            with self.assertRaisesRegex(OSError, "VAAPI baseline"):
                hw.motion_trial(ctx, "vaapi")
            hw.motion_trial(ctx, "x264")
            with self.assertRaisesRegex(OSError, "no frames or decoder-release ACKs"):
                hw.motion_trial(ctx, "x264")
            with self.assertRaisesRegex(OSError, "ACK/s in every window"):
                hw.motion_trial(ctx, "vaapi")
            with self.assertRaisesRegex(OSError, "mixed, unknown, or unexpected"):
                hw.motion_trial(ctx, "vaapi")

    def test_motion_refuses_to_measure_without_selected_backend_evidence(self):
        for backend, marker in (("vaapi", "VAAPI"), ("x264", "x264")):
            with self.subTest(backend=backend):
                ctx = Mock(spec=hw.CheckSession)
                ctx.daemon.return_value = nullcontext(Path("daemon.log"))
                ctx.wait.side_effect = [None, OSError(f"Missing {marker} encoder log")]
                with patch.object(hw, "motion", side_effect=AssertionError("Motion started without proof")):
                    with self.assertRaisesRegex(OSError, f"Missing {marker} encoder log"):
                        hw.motion_trial(ctx, backend)
                self.assertEqual(ctx.wait.call_args.args, (Path("daemon.log"), f"tdcap: using {marker} encoder"))

    def test_motion_trace_uses_daemon_ack_counters_even_when_no_stats_line_is_emitted(self):
        daemon = hw.daemon_module()
        td = SimpleNamespace(Stats=daemon.Stats, Capture=daemon.Capture, log=Mock())
        hw.trace_motion_stats(td)
        stats = td.Stats()
        stats.frames = 2
        stats.latency = [20000, 30000]
        self.assertIsNotNone(stats.report())
        windows = hw.motion_samples("".join(td.log.info.call_args.args[1:]), 0, float("inf"))
        self.assertEqual(windows[0]["ack_count"], 2)
        self.assertEqual(windows[0]["stats"][hw.ACK_LATENCY]["p50"], 30.0)
        self.assertIsNone(stats.report())
        windows = hw.motion_samples("".join(td.log.info.call_args.args[1:]), 0, float("inf"))
        self.assertEqual(windows[0]["ack_count"], 0)
        self.assertIsNone(windows[0]["stats"])


class ReportTest(unittest.TestCase):
    def sample_report(self, root, specs=None, capabilities=None):
        facts = hw.machine_facts(FakeRunner(), "tablet")
        facts["gpu"]["render_nodes"]["/dev/dri/renderD128"] = {"device_path": "/sys/device"}
        facts["tablet"]["api"] = hw.CHARGER_API
        if capabilities is not None:
            facts["capabilities"] = capabilities
        specs = specs or [spec for spec in hw.CHECKS if spec.id == "motion-benchmark"]
        report = hw.RunReport(facts, str(root))
        for spec in specs:
            artifacts = [f"{spec.number}/{name}" for name in spec.logs]
            screenshots = [f"{spec.number}/screenshots/{name}" for name in spec.screenshots]
            measurements, samples, backends = {}, [], list(spec.backends)
            bodies = {f"{spec.number}/{name}": b"saved check evidence\n" for name in spec.logs}
            command = b"hwcheck: command exit 0\n"
            keyframe = b"first frame is a keyframe: True\n" + command
            stream = (STAT + "\n").encode()
            usb_recovery = (b"tablet unplugged\nremoving the virtual monitor (tablet unplugged)\n"
                            b"tablet is up: adb reverse armed\nhwcheck: first decoder ACK on connection 2\n")
            launch = b"starting /repo/host/tdcap --node 24 --size 100x100 \n"
            fixtures = {
                1: {"daemon.log": b"tdcap exit after EOF: 0\n" * 4 + b"holding its body read\n" + stream,
                    **dict.fromkeys(("idle-peer-1.log", "idle-peer-2.log", "recovery-peer.log"), keyframe)},
                2: {"daemon.log": launch + b"tdcap exit after EOF: 0\n", "peer.log": keyframe,
                    "tdcap-processes.log": b"hwcheck: command exit 1\n", "pipewire-nodes.log": command},
                3: {**dict.fromkeys(("h264.log", "hevc.log"),
                                    b"tdcap: format BGRx modifier 0x123\ntdcap: using VAAPI encoder\n"),
                    **dict.fromkeys(("h264-peer.log", "hevc-peer.log"), keyframe)},
                5: {"daemon.log": launch + b"tablet connected: 100x100\n" * 2
                     + b"hwcheck: first decoder ACK on connection 1\n",
                    "changed-size.log": b"removing the virtual monitor (tablet size changed)\n"
                    b"starting /repo/host/tdcap --size 50x50 \n",
                    "original-size-peer.log": keyframe, "changed-size-peer.log": keyframe, "tablet-recovery.log": stream},
                6: {"stall.log": b"send failed: timed out\n", "stalled-write-recovery.log": keyframe},
                7: {"daemon.log": b"remembered layout:\n",
                    "saved-layout.json": b'{"eDP-1": {"pos": {"eDP-1": [0, 0], "virtual": [100, 0]}, "scale": 1.0}}'},
                8: {"startup.log": b"touch and pen devices created\n",
                    "late.log": b"virtual monitor did not appear in the layout\ntouch and pen devices created\n",
                    **dict.fromkeys(("startup-inputwatch.log", "late-inputwatch.log"), b"inputwatch: attached to Meta-1\n")},
                9: {"daemon.log": usb_recovery, "reverse-list.log": f"UsbFfs {hw.ADB_PORT} {hw.ADB_PORT}\n".encode() + command},
                11: {**dict.fromkeys(("host-build.log", "apk-build.log", "apk-install.log"), command), "daemon.log": stream},
                12: {"daemon.log": b"rejected connection: client speaks v4, daemon v5\n", "v5-recovery.log": keyframe,
                     "v4-rejection.log": b"host speaks v4\n" + command, "v5-android-recovery.log": stream,
                     "version-sockets.log": b"hwcheck: v4 peer closed\nhwcheck: v4 host closed\n"},
                15: {"decoder-limit-logcat.log": b"bad message length 8388609\n" + command,
                     "decoder-sockets.log": b"hwcheck: source keyframe received\nhwcheck: near-limit ACK received\n"
                     b"hwcheck: oversized peer closed\nhwcheck: recovery ACK received\n"},
                16: {"daemon.log": stream + b"tablet disconnected\n", "android-api.log": b"34\n" + command,
                     "charger-logcat.log": b"power disconnected; closing\n" + command},
                17: dict.fromkeys(("vaapi-motion.log", "x264-motion.log"), b"hwcheck: workload 1.0 11.0\n" + command),
                18: {"shm-x264.log": b"tdcap: format BGRx\ntdcap: captured 12 dropped 0\n" + stream},
                20: {"hevc-socket.log": b"hwcheck: HEVC-only peer closed\n"},
            }
            for label, content in fixtures.get(spec.number, {}).items():
                name = f"{spec.number}/{label}"
                if name not in artifacts:
                    artifacts.append(name)
                bodies[name] = content
            for backend in spec.backends:
                name = "h264.log" if spec.number == 3 else f"{backend}.log" if spec.benchmark else spec.logs[0]
                bodies[f"{spec.number}/{name}"] += f"tdcap: using {'VAAPI' if backend == 'vaapi' else backend} encoder\n".encode()
            bodies.update({path: hw.PNG_HEADER + b"image" for path in screenshots})
            stream_evidence = []
            for label, count in spec.fresh_streams:
                name = f"{spec.number}/{label}"
                host = bodies[name].decode() + f"{hw.CONNECTION}1\n{hw.DECODER_ACK}1\n"
                for step in range(count):
                    start = len(host)
                    host += f"{hw.STREAM_ACK}1 captured_us={101 + step}\n"
                    stream_evidence.append(dict(log=name, peer="1", start=start, end=len(host),
                                                cutoff=100 + step, frames=1))
                bodies[name] = host.encode()
            if spec.number == 7:
                bodies["7/daemon.log"] += usb_recovery + b"layout applied: [('eDP-1', 0, 0, 1.0), ('Meta-1', 100, 0, 1.0)]\n"
            if spec.id in {"tablet-decode-codecs", "hevc-refusal"}:
                for codec, label in (("h264", "H.264"), ("hevc", "HEVC")) if spec.number == 14 else (("hevc-refusal", ""),):
                    name = f"{spec.number}/{codec}.log"
                    host = f"{hw.CONNECTION}1\n{hw.DECODER_ACK}1\n"
                    if spec.number == 14:
                        host += f"tablet connected: 1x1; selected codec {codec} (requested)\n"
                        bodies[f"{spec.number}/{codec}-logcat.log"] = (
                            f"tabdisplay: connected: 1x1 {label}\ntabdisplay: decoder MediaCodec (tuned)\n".encode())
                    else:
                        host += "tdcap: using x264 encoder\n"
                        host += "rejected connection: no common video codec (tablet mask 0x2; x264: h264)\n"
                    length = len(host)
                    host += f"{hw.STREAM_ACK}1 captured_us=101\n{hw.STREAM_ACK}1 captured_us=102\n"
                    stream_evidence.append(dict(log=name, peer="1", start=length, end=len(host), cutoff=100, frames=2))
                    bodies[name] = host.encode()
            if spec.id == "motion-benchmark":
                for backend in ("vaapi", "x264"):
                    if backend not in backends:
                        backends.append(backend)
                    path = f"{spec.number}/{backend}.log"
                    if path not in artifacts:
                        artifacts.append(path)
                    bodies[path] = bodies.get(path, b"") + STAT.encode()
                    sample, = hw.parse_stats(STAT, backend=backend, log_path=f"{spec.number}/{backend}.log")
                    samples.append(sample)
                    measurements[backend] = {
                        **hw.benchmark_measurements([sample]),
                        "workload": {"start": 1.0, "end": 11.0},
                        "complete_windows": 2,
                        "windows": [
                            {"start": start, "end": start + 5.0, "ack_count": 300,
                             "cpu_seconds": {"tdcap": 1.0, "tabdisplayd": 0.5}, "stats": sample.to_dict()}
                            for start in (1.0, 6.0)
                        ],
                        "min_window_acks_per_second": 60.0,
                        "acks_per_second": 60.0,
                        "cpu_percent_of_one_core": {"tdcap": 20.0, "tabdisplayd": 10.0},
                    }
                    for window in measurements[backend]["windows"]:
                        bodies[path] += (f"\n{hw.MOTION_WINDOW}{json.dumps(window)}\n").encode()
            for item, body in bodies.items():
                path = Path(root) / item
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
            report.record(hw.CheckOutcome(
                spec.number, spec.id, "pass", tablet_stats=samples, screenshots=screenshots,
                artifacts=artifacts + screenshots, measurements=measurements,
                identity={**hw.hardware_identity(facts), "commit": facts["git_commit"], "backend": backends},
                tablet=facts["tablet"], capabilities=hw.check_capabilities(spec, facts), stream_evidence=stream_evidence,
            ))
        return report

    def test_report_round_trip_and_atomic_overwrite(self):
        with TemporaryDirectory() as root, TemporaryDirectory() as artifacts:
            path = Path(root) / "results.json"
            report = self.sample_report(artifacts)
            report.save(path)
            self.assertEqual(hw.RunReport.load(path), report)
            self.assertEqual(json.loads(path.read_text())["outcomes"][0]["tablet_stats"][0][hw.ACK_LATENCY]["p50"], 39.6)
            report.outcomes = []
            report.save(path)
            self.assertEqual(hw.RunReport.load(path), report)
            self.assertEqual(list(Path(root).iterdir()), [path])

    def test_atomic_write_leaves_old_report_if_encoding_fails(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "results.json"
            report = hw.RunReport({}, root)
            report.save(path)
            original = path.read_text()
            report.machine_facts["not-serializable"] = object()
            with self.assertRaises(TypeError):
                report.save(path)
            self.assertEqual(path.read_text(), original)
            self.assertEqual(list(Path(root).iterdir()), [path])

    def test_cli_saves_a_check_before_quit_and_resumes_in_same_report(self):
        def first(ctx):
            path = ctx.directory / "daemon.log"
            path.write_text("tdcap: using x264 encoder\n" + STAT + " | backend x264")
            ctx.daemon_logs[path] = "tablet"
            return "first passed"

        def second(ctx):
            return ctx.judge("Confirm the second check?")

        specs = (hw.CheckSpec(1, "first", "test", "first", first),
                 hw.CheckSpec(2, "second", "test", "second", second))
        runner = FakeRunner()
        printed = []
        with TemporaryDirectory() as root, patch.object(hw, "CHECKS", specs):
            output = Path(root) / "results.json"
            artifacts = Path(root) / "logs"
            status = hw.main(["--output", str(output), "--artifacts-dir", str(artifacts)],
                             runner, lambda _prompt: "q", printed.append)
            self.assertEqual(status, 130)
            self.assertEqual([item.id for item in hw.RunReport.load(output).outcomes], ["first"])
            status = hw.main(["--resume", str(output)], runner, lambda _prompt: "p looks good", printed.append)
            self.assertEqual(status, 0)
            saved = hw.RunReport.load(output)
            self.assertEqual([item.id for item in saved.outcomes], ["first", "second"])
            attempt_dir = Path(saved.outcomes[0].artifacts[0]).parent
            self.assertEqual(saved.outcomes[0].tablet_stats,
                             hw.parse_stats(STAT, log_path=str(attempt_dir / "daemon.log"), backend="x264"))
            self.assertEqual(saved.outcomes[1].note, "looks good")
            self.assertIn("Results:", printed[-1])

    def test_check_outcome_error_and_skip_are_distinct(self):
        def probe(ctx):
            ctx.tablet()
            raise OSError("probe failed")

        with TemporaryDirectory() as root:
            spec = hw.CheckSpec(1, "probe", "test", "probe", probe)
            ctx = hw.CheckSession(spec, Path(root), None, FakeRunner(), None, None)
            self.assertEqual(hw.run_check(ctx).status, "skip")
            ctx.serial = "one"
            result = hw.run_check(ctx)
            self.assertEqual((result.status, result.detail), ("fail", "probe failed"))

    def test_failed_and_skipped_checks_can_be_retried_without_losing_attempts(self):
        for initial in ("fail", "skip"):
            with self.subTest(initial=initial), TemporaryDirectory() as root:
                handler = Mock(side_effect=[(initial, "first attempt"), "passed on retry"])
                spec = hw.CheckSpec(1, "probe", "test", "probe", handler)
                output = Path(root) / "results.json"
                printed = []
                start = ["--output", str(output), "--artifacts-dir", root, "--serial", "tablet"]
                with patch.object(hw, "CHECKS", (spec,)):
                    self.assertEqual(hw.main(start, FakeRunner(), say=printed.append), int(initial == "fail"))
                    self.assertTrue(any(f"{int(initial == 'fail')} failed" in line for line in printed))
                    resumed = ["--resume", str(output), "--only", "1", "--serial", "tablet"]
                    self.assertEqual(hw.main(resumed, FakeRunner(), say=printed.append), 0)
                    self.assertEqual(hw.main(resumed, FakeRunner(), say=printed.append), 0)
                    report = hw.RunReport.load(output)
                self.assertEqual(handler.call_count, 2)
                result, = report.outcomes
                self.assertEqual(result.status, "pass")
                self.assertEqual([attempt["status"] for attempt in result.attempts], [initial, "pass"])
                identity = result.attempts[0]["identity"]
                self.assertEqual(set(identity), {"host", "gpu", "commit", "tablet_serial", "backend"})
                self.assertEqual(identity["tablet_serial"], "tablet")

    def test_resume_rejects_different_host_gpu_or_tablet_before_running_checks(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "results.json"
            runner = FakeRunner({("adb", "devices", "-l"): (0, b"original device usb:1-2\n")})
            baseline = hw.machine_facts(runner, "original")
            hw.RunReport(baseline, root).save(path)
            original = path.read_bytes()
            for key, changed in (("hostname", "other"), ("gpu", {"different": True}),
                                 ("tablet", {"serial": "other"}), ("os", "OtherOS"),
                                 ("kernel", "other kernel"), ("cpu", "other CPU"),
                                 ("gnome_shell", "GNOME Shell 999"), ("session_type", "other session")):
                with self.subTest(key=key), patch.object(hw, "machine_facts", return_value={**baseline, key: changed}):
                    printed = []
                    self.assertEqual(hw.main(["--resume", str(path), "--only", "1"], runner, say=printed.append), 1)
                    self.assertIn("does not match the saved report", printed[-1])
                    self.assertEqual(path.read_bytes(), original)
            self.assertNotIn(("systemctl", "--user", "is-active", "tabdisplay.service"), runner.commands)

    def test_resume_compares_cpu_identity_without_frequency_scaling(self):
        lscpu = ("env", "LC_ALL=C", "lscpu")
        baseline = (b"Architecture: x86_64\nCPU(s): 8\nModel name: Example CPU\n"
                    b"CPU(s) scaling MHz: 20%\nCPU MHz: 1100.0\n")
        spec = hw.CheckSpec(1, "probe", "test", "probe", Mock(return_value="passed"))
        with TemporaryDirectory() as root, patch.object(hw, "CHECKS", (spec,)):
            path = Path(root) / "report.json"
            self.assertEqual(hw.main(["--output", str(path), "--artifacts-dir", root],
                                     FakeRunner({lscpu: (0, baseline)}), say=lambda _: None), 0)
            before = path.read_bytes()
            for old, new, status, message in (
                (b"20%", b"70%", 0, "1 passed"),
                (b"1100.0", b"3200.0", 0, "1 passed"),
                (b"Example CPU", b"Different CPU", 1, "cpu does not match"),
                (b"CPU(s): 8", b"CPU(s): 4", 1, "cpu does not match"),
            ):
                with self.subTest(field=old):
                    current = FakeRunner({lscpu: (0, baseline.replace(old, new))})
                    printed = []
                    self.assertEqual(hw.main(["--resume", str(path)], current, say=printed.append), status)
                    self.assertIn(message, printed[-1])
                    self.assertEqual(path.read_bytes(), before)
            spec.run.assert_called_once()

    def test_resume_rejects_revision_changes_before_reusing_passes(self):
        git_head = ("git", "rev-parse", "HEAD")
        git_status = ("git", "status", "--porcelain", "--untracked-files=no")
        spec = hw.CheckSpec(1, "probe", "test", "probe", Mock(return_value="passed"))
        with TemporaryDirectory() as root, patch.object(hw, "CHECKS", (spec,)):
            path = Path(root) / "report.json"
            self.assertEqual(hw.main(["--output", str(path), "--artifacts-dir", root],
                                     FakeRunner(), say=lambda _: None), 0)
            original = path.read_bytes()
            self.assertIs(json.loads(original)["machine_facts"]["git_dirty"], False)
            for command, changed, error in ((git_head, b"revision-two", "different git commit"),
                                             (git_status, b" M host/tdcap.c", "tracked Git modifications")):
                with self.subTest(command=command):
                    runner, printed = FakeRunner({command: (0, changed)}), []
                    self.assertEqual(hw.main(["--resume", str(path)], runner, say=printed.append), 1)
                    self.assertIn(error, printed[-1])
                    self.assertEqual(path.read_bytes(), original)
            spec.run.assert_called_once()

    def test_resume_reruns_tablet_checks_after_device_facts_change_and_preserves_history(self):
        api = ("adb", "-s", "tablet", "shell", "getprop", "ro.build.version.sdk")
        model = ("adb", "-s", "tablet", "shell", "getprop", "ro.product.model")
        for command, value, requested in ((api, b"35", 16), (model, b"new model", 18)):
            with self.subTest(command=command), TemporaryDirectory() as root:
                host, charger, shm = (hw.CHECKS[index] for index in (0, 15, 17))
                host = replace(host, run=Mock())
                shm = replace(shm, run=Mock(return_value=("skip", "Not tested")))
                specs = (host, charger, shm)
                registry = tuple({1: host, 11: replace(hw.CHECKS[10], id="unused-prerequisite"), 18: shm}.get(
                    spec.number, spec) for spec in hw.CHECKS)
                with patch.object(hw, "CHECKS", registry):
                    report = self.sample_report(root, specs)
                    original_attempt = report.outcomes[1 if requested == 16 else 2].attempts[0]
                    output = Path(root) / "report.json"
                    report.save(output)
                    runner = FakeRunner({api: (0, b"34"), command: (0, value)})
                    with patch.object(hw, "gpu_facts", return_value=report.machine_facts["gpu"]):
                        printed = []
                        self.assertEqual(hw.main(["--resume", str(output), "--only", f"1,{requested}"],
                                                 runner, say=printed.append), 0)
                    self.assertTrue(any("1 passed, 0 failed, 1 skipped" in line for line in printed))
                    loaded = hw.RunReport.load(output)
                    outcome = next(item for item in loaded.outcomes if item.number == requested)
                    self.assertEqual([attempt["status"] for attempt in outcome.attempts], ["pass", "skip"])
                    self.assertEqual(outcome.attempts[0], original_attempt)
                    self.assertEqual(outcome.tablet, loaded.machine_facts["tablet"])
                    host.run.assert_not_called()
                    if requested == 16:
                        self.assertIn("reports API 35", outcome.detail)
                        self.assertEqual(runner.commands.count(api), 2)
                    else:
                        shm.run.assert_called_once()

    def test_resume_only_retries_checks_affected_by_capability_changes(self):
        all_checks = set(range(1, 21))
        expected = {
            "desktop_wayland": all_checks, "pipewire": all_checks, "python_gi": all_checks,
            "xwayland": {4}, "gtk4": {1, 8, 17}, "uinput": {8}, "pipewire_cli": {2},
            "host_build": {11}, "android_build": {11}, "vaapi_h264": set(range(1, 18)),
            "vaapi_hevc": set(range(3, 15)) | {16, 17}, "x264": all_checks - {3},
        }

        def retry(ctx):
            ctx.build_install_succeeded = True
            return "skip", "Attempted on the changed host"

        for capability, pending in {None: set(), **expected}.items():
            with self.subTest(capability=capability), TemporaryDirectory() as root:
                specs = tuple(replace(spec, run=Mock(side_effect=retry)) for spec in hw.CHECKS)
                with patch.object(hw, "CHECKS", specs):
                    capabilities = dict.fromkeys(hw.CAPABILITY_KEYS, True)
                    baseline = self.sample_report(root, specs, capabilities)
                    output = Path(root) / "report.json"
                    baseline.save(output)
                    before = output.read_bytes()
                    current = dict(capabilities)
                    if capability:
                        current[capability] = False
                    checks = [{"name": "ADB", "status": "PASS", "detail": "transport_id:99", "hint": ""}]
                    api = ("adb", "-s", "tablet", "shell", "getprop", "ro.build.version.sdk")
                    runner = FakeRunner({api: (0, b"34"), (hw.PYTHON, "host/preflight.py", "--hardware-json"):
                                         (0, json.dumps({"checks": checks, "capabilities": current}).encode())})
                    with patch.object(hw, "gpu_facts", return_value=baseline.machine_facts["gpu"]):
                        printed = []
                        self.assertEqual(hw.main(["--resume", str(output)], runner, say=printed.append), 0)
                    retried = pending | ({11} if pending else set())
                    self.assertEqual({spec.number for spec in specs if spec.run.called}, retried)
                    if not pending:
                        self.assertIn("20 passed", printed[-1])
                        self.assertEqual(output.read_bytes(), before)
                    resumed = hw.RunReport.load(output)
                    for previous, outcome in zip(baseline.outcomes, resumed.outcomes):
                        self.assertEqual(outcome.attempts[0], previous.attempts[0])
                        self.assertEqual(outcome.status, "skip" if outcome.number in retried else "pass")

    def test_input_observer_failure_cannot_be_sealed_as_a_pass(self):
        spec = hw.CHECKS[7]
        for branch in ("startup", "late"):
            for bad in (b"no monitor matched 'meta'\n", b"inputwatch: attached to eDP-1\n",
                        b"inputwatch: attached to Meta-1\nno monitor matched 'meta'\n"):
                with self.subTest(branch=branch, evidence=bad), TemporaryDirectory() as root:
                    report = self.sample_report(root, (spec,))
                    outcome, = report.outcomes
                    self.assertEqual(outcome.status, "pass")
                    (Path(root) / "8" / f"{branch}-inputwatch.log").write_bytes(bad)
                    report.outcomes.clear()
                    report.record(replace(outcome, attempts=[], evidence_sha256=None))
                    result, = report.outcomes
                    self.assertEqual(result.status, "fail")
                    self.assertIn(f"see {branch}-inputwatch.log", result.detail)

    def test_resume_rejects_saved_dirty_build_regardless_of_current_dirty_state(self):
        git_status = ("git", "status", "--porcelain", "--untracked-files=no")
        spec = hw.CheckSpec(1, "probe", "test", "probe", Mock(return_value="passed"))
        with TemporaryDirectory() as root, patch.object(hw, "CHECKS", (spec,)):
            path = Path(root) / "report.json"
            saved = FakeRunner({git_status: (0, b" M host/tdcap.c")})
            self.assertEqual(hw.main(["--output", str(path), "--artifacts-dir", root],
                                     saved, say=lambda _: None), 0)
            original = path.read_bytes()
            self.assertIs(json.loads(original)["machine_facts"]["git_dirty"], True)
            for status in (b"", b" M host/tabdisplayd.py"):
                with self.subTest(status=status):
                    current, printed = FakeRunner({git_status: (0, status)}), []
                    self.assertEqual(hw.main(["--resume", str(path)], current, say=printed.append), 1)
                    self.assertIn("tracked Git modifications", printed[-1])
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(current.commands, [])
            spec.run.assert_called_once()

    def test_resume_reports_incompatible_saved_stats_schema(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "report.json"
            self.sample_report(root).save(path)
            current = path.read_bytes()
            for legacy_key in ("capture_to_decoder_release_ack_ms", None):
                with self.subTest(legacy_key=legacy_key):
                    data = json.loads(current)
                    stats = data["outcomes"][0]["tablet_stats"][0]
                    previous = stats.pop(hw.ACK_LATENCY)
                    if legacy_key:
                        stats[legacy_key] = previous
                    path.write_text(json.dumps(data))
                    original = path.read_bytes()
                    printed, runner = [], FakeRunner()
                    self.assertEqual(hw.main(["--resume", str(path)], runner, say=printed.append), 1)
                    self.assertIn("Incompatible report schema; start a new report.", printed[-1])
                    self.assertEqual(runner.commands, [])
                    self.assertEqual(path.read_bytes(), original)

    def test_resume_rejects_other_missing_or_malformed_report_fields(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "report.json"
            self.sample_report(root).save(path)
            baseline = path.read_text()
            for bad_field in ("service_restore_errors", "artifacts_dir", "machine_facts", "outcomes", "latency"):
                with self.subTest(bad_field=bad_field):
                    data = json.loads(baseline)
                    if bad_field == "service_restore_errors":
                        del data[bad_field]
                    elif bad_field == "artifacts_dir":
                        data[bad_field] = 4
                    elif bad_field == "machine_facts":
                        del data[bad_field]["tablet"]["serial"]
                    elif bad_field == "outcomes":
                        data[bad_field][0]["status"] = {}
                    else:
                        data["outcomes"][0]["tablet_stats"][0][hw.ACK_LATENCY]["p95"] = "unknown"
                    path.write_text(json.dumps(data))
                    runner, printed = FakeRunner(), []
                    self.assertEqual(hw.main(["--resume", str(path)], runner, say=printed.append), 1)
                    self.assertIn("Incompatible report schema; start a new report.", printed[-1])
                    self.assertEqual(runner.commands, [])

    def test_resume_rejects_malformed_nested_data_before_running_anything(self):
        outcome = ("outcomes", 0)
        attempt = (*outcome, "attempts", 0)
        facts = ("machine_facts",)
        window = (*attempt, "measurements", "vaapi", "windows", 0)
        spec = hw.CheckSpec(17, "motion-benchmark", "test", "benchmark", Mock(return_value="passed"))
        pending = hw.CheckSpec(18, "shm-x264", "test", "pending", Mock(return_value="passed"))
        with TemporaryDirectory() as root, patch.object(hw, "CHECKS", (spec, pending)):
            path = Path(root) / "report.json"
            self.sample_report(root, [spec]).save(path)
            baseline = path.read_bytes()
            for keys, invalid in (
                (("service_restore_errors",), [{}]),
                ((*facts, "encoder_backend"), [{}]),
                ((*facts, "tablet", "model"), []),
                ((*facts, "tablet", "api"), "999"),
                ((*facts, "gpu", "render_nodes", "/dev/dri/renderD128", "device_path"), []),
                ((*facts, "preflight"), ["invalid"]),
                ((*facts, "preflight_summary", "PASS"), False),
                ((*facts, "capabilities", "pipewire"), "PASS"),
                ((*outcome, "status"), "passed"),
                ((*outcome, "screenshots"), [43]),
                ((*outcome, "identity", "backend"), [{}]),
                ((*outcome, "attempts"), ["bad"]),
                ((*attempt, "artifacts"), [None]),
                ((*attempt, "tablet_stats", 0, "log_path"), {}),
                ((*attempt, "tablet_stats", 0, "peer_type"), "fakeclient"),
                ((*attempt, "tablet_stats", 0, hw.ACK_LATENCY, "p95"), True),
                ((*attempt, "tablet_stats", 0), "legacy"),
                ((*window, "stats"), "legacy"),
                ((*window, "cpu_seconds", "tdcap"), "unknown"),
            ):
                with self.subTest(keys=keys):
                    data = json.loads(baseline)
                    target = data
                    for key in keys[:-1]:
                        target = target[key]
                    if invalid == "legacy":
                        sample = target[keys[-1]]
                        sample["capture_to_decoder_release_ack_ms"] = sample.pop(hw.ACK_LATENCY)
                    else:
                        target[keys[-1]] = invalid
                    original = json.dumps(data).encode()
                    path.write_bytes(original)
                    runner, printed = FakeRunner(), []
                    self.assertEqual(hw.main(["--resume", str(path)], runner, say=printed.append), 1)
                    self.assertIn("Incompatible report schema; start a new report.", printed[-1])
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(runner.commands, [])
            spec.run.assert_not_called()
            pending.run.assert_not_called()

    def test_resume_requires_consistent_pass_evidence_for_every_registered_check(self):
        specs = tuple(replace(spec, run=Mock()) for spec in hw.CHECKS)
        with TemporaryDirectory() as root, patch.object(hw, "CHECKS", specs):
            report = self.sample_report(root, specs)
            path = Path(root) / "report.json"
            report.save(path)
            original = path.read_bytes()
            self.assertEqual(hw.RunReport.load(path), report)
            lines = []
            with patch.object(hw, "gpu_facts", return_value=report.machine_facts["gpu"]):
                runner = FakeRunner({("adb", "-s", "tablet", "shell", "getprop", "ro.build.version.sdk"): (0, b"34")})
                self.assertEqual(hw.main(["--resume", str(path)], runner, say=lines.append), 0)
            self.assertIn("20 passed", lines[-1])
            self.assertEqual(path.read_bytes(), original)
            baseline = json.loads(original)

            def resume_rejects(number=None):
                before = path.read_bytes()
                runner, printed = FakeRunner(), []
                args = ["--resume", str(path)] + (["--only", str(number)] if number else [])
                self.assertEqual(hw.main(args, runner, say=printed.append), 1)
                self.assertIn("Incompatible report schema; start a new report.", printed[-1])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(runner.commands, [])

            def reject(number, key, value, *, latest=True):
                data = json.loads(original)
                outcome = data["outcomes"][number - 1]
                outcome[key] = value
                if latest:
                    outcome["attempts"][-1][key] = value
                path.write_text(json.dumps(data))
                resume_rejects(number)

            def reseal(outcome):
                attempt = outcome["attempts"][-1]
                snapshot = {key: value for key, value in attempt.items() if key != "evidence_sha256"}
                digests = {item: hashlib.sha256((Path(root) / item).read_bytes()).hexdigest()
                           for item in attempt["artifacts"]}
                payload = [outcome["id"], outcome["number"], snapshot, digests]
                outcome["evidence_sha256"] = attempt["evidence_sha256"] = hashlib.sha256(
                    json.dumps(payload, sort_keys=True).encode()).hexdigest()

            def replace_evidence(item, replacement, number, *, fresh_digest=False):
                artifact = Path(root) / item
                contents = artifact.read_bytes()
                try:
                    if replacement is None:
                        artifact.unlink()
                    else:
                        artifact.write_bytes(replacement)
                    data = json.loads(original)
                    if fresh_digest:
                        reseal(data["outcomes"][number - 1])
                    path.write_text(json.dumps(data))
                    resume_rejects(number)
                finally:
                    artifact.write_bytes(contents)

            for spec in specs:
                with self.subTest(check=spec.id, error="missing log"):
                    outcome = baseline["outcomes"][spec.number - 1]
                    self.assertTrue(spec.logs)
                    missing = f"{spec.number}/{spec.logs[0]}"
                    reject(spec.number, "artifacts", [path for path in outcome["artifacts"] if path != missing])
                with self.subTest(check=spec.id, error="wrong revision"):
                    reject(spec.number, "identity", {**outcome["identity"], "commit": "different"})
                with self.subTest(check=spec.id, error="contradictory latest attempt"):
                    reject(spec.number, "status", "fail", latest=False)
                for item in outcome["artifacts"]:
                    with self.subTest(check=spec.id, artifact=item, error="missing file"):
                        replace_evidence(item, None, spec.number)
                with self.subTest(check=spec.id, error="modified non-empty evidence"):
                    replace_evidence(f"{spec.number}/{spec.logs[0]}", b"overwritten log\n", spec.number)
                if spec.backends:
                    with self.subTest(check=spec.id, error="no encoder recorded"):
                        data = json.loads(original)
                        changed = data["outcomes"][spec.number - 1]
                        changed["attempts"][-1]["identity"]["backend"] = changed["identity"]["backend"] = []
                        reseal(changed)
                        path.write_text(json.dumps(data))
                        resume_rejects(spec.number)
                if spec.fresh_streams:
                    with self.subTest(check=spec.id, error="no post-prompt observations"):
                        data = json.loads(original)
                        changed = data["outcomes"][spec.number - 1]
                        changed["attempts"][-1]["stream_evidence"] = changed["stream_evidence"] = []
                        reseal(changed)
                        path.write_text(json.dumps(data))
                        resume_rejects(spec.number)

            reject(17, "attempts", [], latest=False)
            reject(17, "number", 16, latest=False)
            reject(17, "id", "unknown", latest=False)
            reject(17, "measurements", {})
            reject(17, "identity", {**baseline["outcomes"][16]["identity"], "host": "different"})
            reject(13, "screenshots", baseline["outcomes"][12]["screenshots"][:-1])
            reject(13, "identity", {**baseline["outcomes"][12]["identity"], "tablet_serial": "different"})
            replace_evidence("13/screenshots/resize.png", b"invalid PNG", 13, fresh_digest=True)
            replace_evidence("1/daemon.log", b"", 1, fresh_digest=True)
            replace_evidence("20/hevc-refusal.log", b"", 20, fresh_digest=True)
            replace_evidence("20/hevc-refusal.log", b"tablet disconnected\nno captures", 20, fresh_digest=True)
            refusal_log = (Path(root) / "20/hevc-refusal.log").read_bytes()
            replace_evidence("20/hevc-refusal.log", refusal_log.replace(b"rejected connection", b"accepted connection"),
                             20, fresh_digest=True)
            replace_evidence("20/hevc-refusal.log", refusal_log.replace(b"captured_us=102", b"captured_us=101"),
                             20, fresh_digest=True)
            forced_log = (Path(root) / "19/forced-x264.log").read_bytes()
            replace_evidence("19/forced-x264.log", forced_log.replace(b"using x264 encoder", b"using none encoder"),
                             19, fresh_digest=True)
            android_log = (Path(root) / "14/h264-logcat.log").read_bytes()
            replace_evidence("14/h264-logcat.log", android_log.replace(b" (tuned)", b""), 14, fresh_digest=True)
            for key in ("duplicate", "backend subset", "API 33", "API 999"):
                with self.subTest(error=key):
                    data = json.loads(original)
                    if key == "duplicate":
                        data["outcomes"].append(data["outcomes"][0])
                    elif key == "backend subset":
                        data["machine_facts"]["encoder_backend"] = []
                    else:
                        data["machine_facts"]["tablet"]["api"] = key.split()[-1]
                        if key == "API 33":
                            charger = data["outcomes"][15]
                            charger["attempts"][-1]["tablet"] = charger["tablet"] = data["machine_facts"]["tablet"]
                            reseal(charger)
                    path.write_text(json.dumps(data))
                    resume_rejects()

            for invalid in ("negative CPU", "negative latency", "unordered latency", "zero FPS", "excessive FPS"):
                with self.subTest(error=invalid):
                    data = json.loads(original)
                    motion = data["outcomes"][16]
                    trial = motion["measurements"]["x264"]
                    if invalid == "negative CPU":
                        trial = motion["measurements"]["vaapi"]
                        trial["windows"][0]["cpu_seconds"]["tdcap"] = -1.0
                        trial["cpu_percent_of_one_core"]["tdcap"] = 0.0
                    else:
                        for window in trial["windows"]:
                            if invalid.endswith("FPS"):
                                window["stats"]["fps"] = trial["fps"] = 0.0 if invalid == "zero FPS" else 1001.0
                            else:
                                bad_p50 = -1.0 if invalid == "negative latency" else 57.0
                                window["stats"][hw.ACK_LATENCY]["p50"] = trial[hw.ACK_LATENCY]["p50"] = bad_p50
                    motion["attempts"][-1]["measurements"] = motion["measurements"]
                    reseal(motion)
                    path.write_text(json.dumps(data))
                    resume_rejects(17)
            for spec in specs:
                spec.run.assert_not_called()

    def test_incomplete_failed_attempt_can_resume_without_claiming_its_evidence(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "report.json"
            report = self.sample_report(root)
            outcome, = report.outcomes
            report.outcomes.clear()
            report.record(replace(outcome, status="fail", attempts=[], measurements={"vaapi": {"error": "failed"}}))
            report.save(path)
            self.assertEqual(hw.RunReport.load(path), report)
            self.assertIn(17, [spec.number for spec in hw.selected_checks({17}, 1, report.outcomes, report.machine_facts)])

    def test_recording_a_pass_requires_preserving_the_live_evidence(self):
        with TemporaryDirectory() as root:
            report = self.sample_report(root)
            live_pass, = report.outcomes
            (Path(root) / "17/vaapi.log").unlink()
            report.outcomes.clear()
            report.record(replace(live_pass, attempts=[], evidence_sha256=None))
            outcome, = report.outcomes
            self.assertEqual(outcome.status, "fail")
            self.assertIn("Could not preserve pass evidence", outcome.detail)
            self.assertIsNone(outcome.evidence_sha256)
            path = Path(root) / "report.json"
            report.save(path)
            self.assertEqual(hw.RunReport.load(path), report)

    def test_recording_rechecks_machine_observations_on_the_sealed_snapshot(self):
        mutations = {
            1: ("daemon.log", b"holding its body read", b"no blocked write"),
            2: ("tdcap-processes.log", b"command exit 1", b"command exit 0"),
            3: ("hevc.log", b"modifier 0x123", b"no modifier"),
            5: ("changed-size.log", b"tablet size changed", b"tablet unplugged"),
            6: ("stall.log", b"timed out", b"connection reset"),
            7: ("saved-layout.json", b"[100, 0]", b"[200, 0]"),
            8: ("late.log", b"touch and pen devices created", b"no input"),
            9: ("reverse-list.log", hw.ADB_PORT.encode(), b"tcp:1"),
            11: ("apk-install.log", b"command exit 0", b"command exit 1"),
            12: ("version-sockets.log", b"v4 host closed", b"v4 host still open"),
            15: ("decoder-sockets.log", b"near-limit ACK received", b"no near-limit ACK"),
            16: ("charger-logcat.log", b"power disconnected; closing", b"charger still connected"),
            17: ("vaapi.log", hw.MOTION_WINDOW.encode(), b"not a motion window "),
            18: ("shm-x264.log", b"captured 12 dropped", b"captured 0 dropped"),
        }
        for number, (name, before, after) in mutations.items():
            with self.subTest(check=number), TemporaryDirectory() as root:
                report = self.sample_report(root, (hw.CHECKS[number - 1],))
                live_pass, = report.outcomes
                self.assertEqual(live_pass.status, "pass", live_pass.detail)
                artifact = Path(root) / str(number) / name
                contents = artifact.read_bytes()
                self.assertIn(before, contents)
                if number == 18:
                    # A truncated log can still contain a valid encoder marker, format and ACK stats.
                    contents = b"\n".join(line for line in contents.splitlines() if before not in line)
                else:
                    contents = contents.replace(before, after.ljust(len(before)))
                artifact.write_bytes(contents)
                report.outcomes.clear()
                report.record(replace(live_pass, attempts=[], evidence_sha256=None))
                outcome, = report.outcomes
                self.assertEqual(outcome.status, "fail")
                self.assertIn("Could not preserve pass evidence", outcome.detail)
                self.assertIsNone(outcome.evidence_sha256)

    def test_recording_requires_log_prefixes_seen_by_the_live_runner(self):
        def exercise(ctx):
            path = ctx.directory / "test.log"
            path.write_text("original stream\nstream verified\n")
            ctx.wait(path, "stream verified")
            return "passed"

        spec = hw.CheckSpec(1, "probe", "test", "probe", exercise, logs=("test.log",))
        with TemporaryDirectory() as root, patch.object(hw, "CHECKS", (spec,)):
            directory = Path(root) / "attempt"
            directory.mkdir()
            facts = hw.machine_facts(FakeRunner(), None)
            report = hw.RunReport(facts, root)
            ctx = hw.CheckSession(spec, directory, None, FakeRunner(), None, None, facts)
            outcome = hw.run_check(ctx)
            artifact = directory / "test.log"
            with artifact.open("a") as stream:
                stream.write("normal daemon shutdown\n")
            report.record(outcome)
            self.assertEqual(outcome.status, "pass")
            artifact.write_text(artifact.read_text().replace("original stream", "changed stream!"))
            changed = replace(outcome, attempts=[], evidence_sha256=None)
            report.record(changed)
            self.assertEqual(changed.status, "fail")
            self.assertIn("Observed evidence changed", changed.detail)

    def test_host_only_warns_before_stopping_user_service(self):
        service = ("systemctl", "--user")
        name = "tabdisplay.service"
        stop, start = (*service, "stop", name), (*service, "start", name)
        printed = []

        class LoggingRunner(FakeRunner):
            def command(self, *args, **kwargs):
                if args == stop:
                    self_outer.assertTrue(any("Warning:" in line and "stops tabdisplay.service" in line
                                              and "restart" in line for line in printed), printed)
                return super().command(*args, **kwargs)

        self_outer = self
        runner = LoggingRunner({("adb", "devices", "-l"): (0, b"192.0.2.5:5555 device"),
                                (*service, "is-active", name): (0, b"active"),
                                stop: (0, b""), start: (0, b"")})
        spec = hw.CheckSpec(1, "probe", "test", "host", Mock(return_value="passed"))
        with TemporaryDirectory() as root, patch.object(hw, "CHECKS", (spec,)):
            self.assertEqual(hw.main(["--output", str(Path(root) / "report.json"), "--artifacts-dir", root,
                                      "--serial", "192.0.2.5:5555"], runner, say=printed.append), 0)
        spec.run.assert_called_once()
        self.assertIn(stop, runner.commands)
        self.assertIn(start, runner.commands)

    def test_no_tablet_commands_for_network_emulator_or_invalid_explicit_serial(self):
        for listing, explicit in ((b"192.0.2.5:5555 device transport_id:1", []),
                                  (b"emulator-5554 device transport_id:2", []),
                                  (b"tablet device usb:1-2 transport_id:3", ["--serial", "unknown"]),
                                  (b"192.0.2.5:5555 device transport_id:1", ["--serial", "192.0.2.5:5555"])):
            with self.subTest(listing=listing, explicit=explicit), TemporaryDirectory() as root:
                path = Path(root) / "report.json"
                runner = FakeRunner({("adb", "devices", "-l"): (0, listing), ("make", "-C", "host"): (0, b"")})
                host = Mock(return_value="host check passed")
                with patch.dict(hw.os.environ, {"ADB_SERIAL": ""}), patch.object(hw, "CHECKS", (
                    hw.CheckSpec(1, "host", "test", "host check", host),
                    hw.CheckSpec(2, "build-install-together", "test", "install", hw.check_install),
                )):
                    self.assertEqual(hw.main(["--output", str(path), "--artifacts-dir", root, *explicit],
                                             runner, say=lambda _: None), 0)
                    self.assertIsNone(hw.RunReport.load(path).machine_facts["tablet"])
                host.assert_called_once()
                self.assertEqual([cmd for cmd in runner.commands if cmd[0] == "adb"], [("adb", "devices", "-l")])
                self.assertNotIn(("./gradlew", "assembleDebug"), runner.commands)

    def test_prerequisite_runs_before_filtered_check_and_prevents_checks_on_failure(self):
        for prerequisite_status in ("pass", "fail"):
            with self.subTest(status=prerequisite_status), TemporaryDirectory() as root:
                called, printed = [], []

                def capture(ctx):
                    called.append("capture")
                    return "capture passed"

                def install(ctx):
                    self.assertTrue(any("replaces the installed APK" in line for line in printed))
                    called.append("install")
                    ctx.build_install_succeeded = prerequisite_status == "pass"
                    return prerequisite_status, ""

                specs = (hw.CheckSpec(1, "capture", "test", "capture", capture),
                         hw.CheckSpec(2, "build-install-together", "test", "install", install))
                args = ["--output", str(Path(root) / "report.json"), "--artifacts-dir", root, "--only", "1"]
                with patch.object(hw, "CHECKS", specs):
                    self.assertEqual(hw.main(args, FakeRunner(), say=printed.append), int(prerequisite_status == "fail"))
                self.assertEqual(called, ["install", "capture"] if prerequisite_status == "pass" else ["install"])

    def test_default_playback_failure_does_not_block_checks_after_successful_install(self):
        apk = hw.ROOT / "android/app/build/outputs/apk/debug/app-debug.apk"
        runner = FakeRunner({
            ("make", "-C", "host"): (0, b""),
            ("./gradlew", "assembleDebug"): (0, b""),
            ("adb", "-s", "tablet", "install", "-r", str(apk)): (0, b""),
        })
        capture = Mock(return_value="Forced x264 passed")
        specs = (hw.CheckSpec(1, "forced-x264", "test", "forced x264", capture),
                 hw.CheckSpec(2, "build-install-together", "test", "install", hw.check_install))
        for requested, exit_code in (("1", 0), ("1,2", 1)):
            with self.subTest(requested=requested), TemporaryDirectory() as root:
                output = Path(root) / "results.json"
                args = ["--output", str(output), "--artifacts-dir", root, "--only", requested,
                        "--serial", "tablet"]
                with patch.object(hw, "CHECKS", specs), \
                        patch.object(hw.CheckSession, "daemon", return_value=nullcontext(Path("daemon.log"))), \
                        patch.object(hw, "wait_stream", side_effect=OSError("Default playback failed")):
                    self.assertEqual(hw.main(args, runner, say=lambda _: None), exit_code)
                    outcomes = hw.RunReport.load(output).outcomes
                self.assertEqual([(outcome.id, outcome.status) for outcome in outcomes],
                                 [("forced-x264", "pass"), ("build-install-together", "fail")])
                self.assertEqual(outcomes[1].detail, "Default playback failed")
        self.assertEqual(capture.call_count, 2)

    def test_service_restore_error_is_saved(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "report.json"
            spec = hw.CheckSpec(1, "probe", "test", "probe", lambda _ctx: "yes")
            runner = FakeRunner({("systemctl", "--user", "is-active", "tabdisplay.service"): (0, b"active"),
                                 ("systemctl", "--user", "stop", "tabdisplay.service"): (0, b"")})
            with patch.object(hw, "CHECKS", (spec,)):
                self.assertEqual(hw.main(["--output", str(path), "--artifacts-dir", root],
                                         runner, say=lambda _: None), 0)
                error, = hw.RunReport.load(path).service_restore_errors
            self.assertIn("Could not restart tabdisplay.service", error)

    def test_samples_are_classified_by_daemon_peer_not_log_text(self):
        with TemporaryDirectory() as root:
            runner = Mock()

            def daemon_process(_args, path):
                backend = "VAAPI" if path.stem == "vaapi" else "x264"
                path.write_text(f"tdcap: using {backend} encoder\n{STAT} | backend {backend.lower()}")
                return nullcontext(Mock(returncode=0))

            runner.process.side_effect = daemon_process

            def exercise(ctx):
                with ctx.daemon("vaapi"):
                    pass
                with ctx.daemon("x264"):
                    pass
                with ctx.daemon("fake", local=True):
                    pass
                (ctx.directory / "unrelated.log").write_text(STAT)
                return "yes"

            spec = hw.CheckSpec(1, "probe", "test", "probe", exercise)
            directory = Path(root) / "check"
            directory.mkdir()
            ctx = hw.CheckSession(spec, directory, "tablet", runner, None, None)
            with patch.object(ctx, "wait"):
                outcome = hw.run_check(ctx)
            command_ports = [args[args.index("--port") + 1] for args, _ in
                             (item.args for item in runner.process.call_args_list)]
            self.assertEqual(command_ports, [str(hw.PORT), str(hw.PORT), str(hw.SYNTHETIC_PORT)])
            self.assertNotEqual(hw.PORT, hw.SYNTHETIC_PORT)
            self.assertEqual(hw.fakeclient_command("5", "1280x720")[-1], str(hw.SYNTHETIC_PORT))
            self.assertEqual(outcome.tablet_stats,
                             [*hw.parse_stats(STAT, log_path="check/vaapi.log", backend="vaapi"),
                              *hw.parse_stats(STAT, log_path="check/x264.log", backend="x264")])
            self.assertEqual(outcome.synthetic_stats,
                             hw.parse_stats(STAT, "fakeclient", log_path="check/fake.log", backend="x264"))
            self.assertIn(hw.ACK_LATENCY, outcome.to_dict()["tablet_stats"][0])
            self.assertNotIn(hw.ACK_LATENCY, outcome.to_dict()["synthetic_stats"][0])
            self.assertEqual(outcome.synthetic_stats[0].source, "daemon")
            self.assertEqual(outcome.identity["backend"], ["vaapi", "x264"])

    def test_quit_prints_resume_command_with_original_selection_and_serial(self):
        printed = []
        with TemporaryDirectory() as root, patch.object(hw, "run_check", side_effect=hw.QuitRun):
            output = Path(root) / "my results.json"
            args = ["--output", str(output), "--artifacts-dir", root,
                    "--only", "17,3", "--from", "1", "--serial", "test-tablet"]
            self.assertEqual(hw.main(args, runner=FakeRunner(), say=printed.append), 130)
            line = printed[-1]
            self.assertTrue(line.startswith("Stopped. Resume with: "))
            self.assertEqual(hw.shlex.split(line.removeprefix("Stopped. Resume with: ")),
                             [hw.PYTHON, "bench/hwcheck.py", "--resume", str(output),
                              "--only", "3,17", "--from", "1", "--serial", "test-tablet"])


class HardwareHelpersTest(unittest.TestCase):
    def test_install_build_and_apk_install_precede_daemon(self):
        ctx = Mock(spec=hw.CheckSession)
        ctx.say = Mock()
        success = subprocess.CompletedProcess([], 0, b"", b"")
        ctx.command.return_value = ctx.adb.return_value = success
        ctx.daemon.return_value = nullcontext(Path("daemon.log"))
        hw.check_install(ctx)
        operations = [item.args[0] for item in ctx.mock_calls
                      if item[0] in {"command", "adb", "wait"}]
        self.assertEqual(operations[:3], ["host-build", "apk-build", "apk-install"])
        self.assertEqual(ctx.command.call_args_list[0].args[1:], ("make", "-C", "host"))
        self.assertEqual(ctx.command.call_args_list[1].args[1:], ("./gradlew", "assembleDebug"))
        self.assertEqual(ctx.adb.call_args.args[1:3], ("install", "-r"))
        ctx.reset_mock()
        ctx.adb.return_value = subprocess.CompletedProcess([], 1, b"", b"install failed")
        with self.assertRaisesRegex(OSError, "APK installation failed"):
            hw.check_install(ctx)
        ctx.daemon.assert_not_called()

    def test_cursor_checks_overlay_and_embedded_and_keeps_their_verdicts(self):
        ctx = Mock(spec=hw.CheckSession)
        ctx.daemon.side_effect = [nullcontext(Path(mode + ".log")) for mode in ("overlay", "embedded")]
        ctx.judge.side_effect = [("pass", ""), ("fail", "stayed visible")]
        with patch.object(hw, "wait_connected_stream", side_effect=["1", "2"]) as connected, \
                patch.object(hw, "restart_stream", side_effect=["3", "4"]) as restart, \
                patch.object(hw, "verify_stream") as verify:
            status, note = hw.check_cursor(ctx)
        self.assertEqual(ctx.daemon.call_args_list, [call("overlay", "--cursor", "overlay", trace="cursor"),
                                                    call("embedded", "--cursor", "embedded", trace="cursor")])
        self.assertEqual(connected.call_args_list, [call(ctx, Path("overlay.log")), call(ctx, Path("embedded.log"))])
        self.assertEqual(restart.call_args_list, [
            call(ctx, Path("overlay.log"), "overlay-hidden-reconnect", "1"),
            call(ctx, Path("embedded.log"), "embedded-hidden-reconnect", "2"),
        ])
        self.assertEqual(status, "fail")
        self.assertIn("embedded: fail (stayed visible)", note)
        self.assertEqual(verify.call_args_list, [call(ctx, Path("overlay.log"), "1"),
                                                call(ctx, Path("overlay.log"), "3"),
                                                call(ctx, Path("embedded.log"), "2")])

    def test_skipping_embedded_readiness_preserves_overlay_failure(self):
        with TemporaryDirectory() as root:
            ctx = hw.CheckSession(hw.CHECKS[3], Path(root), "tablet", FakeRunner(),
                                  Mock(side_effect=["", "", "", "f overlay stayed visible", "s"]), None)
            with patch.object(ctx, "daemon", side_effect=[
                nullcontext(Path(mode + ".log")) for mode in ("overlay", "embedded")
            ]), patch.object(hw, "wait_connected_stream"), patch.object(hw, "restart_stream"), \
                    patch.object(hw, "verify_stream"):
                outcome = hw.run_check(ctx)
            self.assertEqual(outcome.status, "fail")
            self.assertIn("overlay: fail (overlay stayed visible)", outcome.note)
            self.assertIn("embedded: skip", outcome.note)

    def test_reconnect_rejects_delayed_stats_and_acks_from_the_previous_connection(self):
        log = Path("daemon.log")
        old = f"{hw.CONNECTION}1\n{hw.DECODER_ACK}1\n"
        valid = f"{hw.CONNECTION}2\n{hw.DECODER_ACK}2\n"
        for suffix, expected in (
            (STAT + "\n" + old, "accepted connection"),
            (STAT + f"\n{hw.CONNECTION}2\n{hw.DECODER_ACK}1\n", "first decoder ACK"),
            (valid, None),
        ):
            with self.subTest(suffix=suffix):
                ctx = Mock(spec=hw.CheckSession)

                def wait(_log, pattern, offset=0, **_kwargs):
                    if match := re.search(pattern, (old + suffix)[offset:]):
                        return match
                    raise OSError(pattern)

                ctx.wait.side_effect = wait
                with patch.object(hw, "read_log", return_value=old), patch.object(hw, "stop_app"), \
                        patch.object(hw, "launch_app"):
                    if expected:
                        with self.assertRaisesRegex(OSError, expected):
                            hw.restart_stream(ctx, log, "reconnect", "1")
                    else:
                        self.assertEqual(hw.restart_stream(ctx, log, "reconnect", "1"), "2")

    def test_reconnect_accepts_a_later_attempt_within_one_deadline(self):
        log = Path("daemon.log")
        previous = f"{hw.CONNECTION}1\n{hw.DECODER_ACK}1\n"
        after_restart = (f"{hw.CONNECTION}2\n{STAT}\n{hw.DECODER_ACK}1\n"
                         f"{hw.CONNECTION}3\n{hw.DECODER_ACK}2\n{hw.DECODER_ACK}3\n")
        ctx = Mock(spec=hw.CheckSession)

        def wait(_log, pattern, offset, timeout):
            if match := re.search(pattern, (previous + after_restart)[offset:]):
                return match
            raise OSError("No matching event before the deadline")

        ctx.wait.side_effect = wait
        with patch.object(hw.time, "monotonic", side_effect=[100, 100, 101, 102, 103, 104]):
            self.assertEqual(hw.wait_connected_stream(ctx, log, len(previous), previous="1"), "3")
        self.assertEqual([request.kwargs["timeout"] for request in ctx.wait.call_args_list],
                         [25, 24, 23, 22, 21])

    def test_connection_trace_ignores_ack_from_a_replaced_socket(self):
        class Daemon:
            ack_cond = Condition()
            client = None

            def handle_client(self, conn):
                td.read_msg(conn)
                self.client = conn
                for _ in range(2):
                    _, origin = td.read_msg(conn)
                    if self.client is conn:
                        self.on_video_ack(origin)

        def read(conn):
            kind, payload, replace_peer = next(conn)
            if replace_peer:
                daemon.client = object()
            return kind, payload

        td = SimpleNamespace(Daemon=Daemon, read_msg=read, log=Mock(), GLib=Mock())
        hw.trace_connections(td, all_acks=True)
        daemon = td.Daemon()
        hello, ack = ("H", None, False), ("A", 1234, False)
        daemon.handle_client(iter([hello, ("A", 0, True), ack]))
        daemon.handle_client(iter([hello, ack, ("A", 0, False)]))
        self.assertEqual(td.log.info.call_args_list, [
            call("%s%d", hw.CONNECTION, 1),
            call("%s%d", hw.CONNECTION, 2),
            call("%s%d", hw.DECODER_ACK, 2),
            call("%s%d captured_us=%d", hw.STREAM_ACK, 2, 1234),
            call("%s%d captured_us=%d", hw.STREAM_ACK, 2, 0),
        ])
        _, registered_signal, callback = td.GLib.unix_signal_add.call_args.args
        self.assertEqual(registered_signal, hw.signal.SIGUSR1)
        daemon.capture = Mock()
        daemon.layout = SimpleNamespace(virtual_rect=(10, 20, 30, 40))
        daemon.scrubber = Mock()
        self.assertTrue(callback())
        daemon.scrubber.scrub.assert_called_once_with(10, 20, 30, 40)
        daemon.capture.command.assert_not_called()

    def test_forced_x264_requires_backend_then_decoder_ack_before_owner_verdict(self):
        for error in ("backend missing", "decoder ACK missing"):
            with self.subTest(error=error):
                ctx = Mock(spec=hw.CheckSession)
                log = Path("forced-x264.log")
                ctx.daemon.return_value = nullcontext(log)
                ctx.wait.side_effect = ([OSError(error)] if error == "backend missing"
                                        else [None, OSError(error)])
                with self.assertRaisesRegex(OSError, error):
                    hw.check_forced_x264(ctx)
                self.assertEqual(ctx.wait.call_args_list[0], call(log, "tdcap: using x264 encoder"))
                if error == "decoder ACK missing":
                    self.assertIn(hw.DECODER_ACK, ctx.wait.call_args.args[1])
                ctx.judge.assert_not_called()

    def test_x264_checks_require_backend_capture_and_decoder_evidence(self):
        ctx = Mock(spec=hw.CheckSession)
        log = Path("daemon.log")
        ctx.daemon.return_value = nullcontext(log)
        ctx.judge.return_value = ("pass", "")
        self.assertIn("shared-memory", hw.check_shm_x264(ctx))
        ctx.daemon.assert_called_once_with("shm-x264", "--encoder", "x264")
        self.assertEqual([item.args[1] for item in ctx.wait.call_args_list[:3]], [
            "tdcap: using x264 encoder", "tdcap: format .*", r"tdcap: captured [1-9]\d* dropped "])
        self.assertIn("dequeue->ack", ctx.wait.call_args.args[1])
        with patch.object(hw, "wait_connected_stream", return_value="4"), patch.object(hw, "verify_stream") as verify:
            self.assertEqual(hw.check_forced_x264(ctx), ("pass", ""))
        ctx.daemon.assert_called_with("forced-x264", "--encoder", "x264", trace="continuity")
        verify.assert_called_once_with(ctx, log, "4")
        ctx.wait.side_effect = OSError("No decoder-release ACK")
        with self.assertRaises(OSError):
            hw.check_shm_x264(ctx)

    def test_hevc_refusal_requires_eof_and_two_fresh_acks_from_the_original_tablet(self):
        td = hw.daemon_module()
        mask = 1 << td.CODEC_IDS["hevc"]
        log = Path("hevc-refusal.log")
        start = f"{hw.CONNECTION}1\n{hw.DECODER_ACK}1\n{hw.STREAM_ACK}1 captured_us=80\n"
        refusal = f"rejected connection: no common video codec (tablet mask 0x{mask:x}; x264: h264)\n"
        fresh = f"{hw.STREAM_ACK}1 captured_us=101\n{hw.STREAM_ACK}1 captured_us=102\n"
        queued = f"{hw.STREAM_ACK}1 captured_us=99\n{hw.STREAM_ACK}1 captured_us=100\n"
        replayed = f"{hw.STREAM_ACK}1 captured_us=0\n" * 2
        for initial, reply, suffix, error in (
            (start, b"", refusal + queued + fresh, None),
            (start, b"C", refusal + fresh, "did not close"),
            (start, b"", fresh, "rejected connection"),
            (start, b"", refusal + f"{hw.CONNECTION}3\n{hw.STREAM_ACK}3 captured_us=101\n" * 2,
             "disconnected or was replaced"),
            (start, b"", refusal + queued + fresh.splitlines()[0] + "\n", "decoder ACK on connection 1"),
            (start, b"", refusal + queued, "decoder ACK on connection 1"),
            (start, b"", refusal + replayed, "decoder ACK on connection 1"),
            (start, b"", refusal + fresh.splitlines(keepends=True)[0] * 2, "decoder ACK on connection 1"),
            (start, b"", refusal + "tablet disconnected (connection closed)\n" + fresh,
             "disconnected or was replaced"),
            (f"{hw.CONNECTION}1\n", b"", refusal + fresh, "first decoder ACK"),
        ):
            with self.subTest(reply=reply, suffix=suffix):
                ctx = Mock(spec=hw.CheckSession)
                ctx.say = Mock()
                ctx.daemon.return_value = nullcontext(log)
                synthetic = Mock()
                synthetic.recv.return_value = reply

                def wait(_log, pattern, offset=0, **_kwargs):
                    text = initial if not synthetic.sendall.called else initial + suffix
                    if found := re.search(pattern, text[offset:]):
                        return found
                    raise OSError(pattern)

                ctx.wait.side_effect = wait
                def read(_log):
                    return initial + (refusal if synthetic.sendall.called and refusal in suffix else "")

                with patch.object(hw, "connect_peer", return_value=nullcontext(synthetic)) as connect, \
                        patch.object(hw, "launch_app"), patch.object(hw, "read_log", side_effect=read), \
                        patch.object(hw.time, "monotonic_ns", return_value=100_000):
                    if error:
                        with self.assertRaisesRegex(OSError, error):
                            hw.check_hevc_refusal(ctx)
                    else:
                        self.assertIn("original tablet continued", hw.check_hevc_refusal(ctx))
                ctx.daemon.assert_called_once_with("hevc-refusal", "--encoder", "x264", trace="hevc-refusal")
                if initial != start:
                    connect.assert_not_called()
                    ctx.say.assert_not_called()
                    continue
                ctx.say.assert_called_once_with("Injecting a synthetic HEVC-only peer; the real tablet should stay connected.")
                connect.assert_called_once_with(port=hw.PORT)
                frame, = synthetic.sendall.call_args.args
                self.assertEqual(td.parse_hello(frame[5:])[-1], mask)

    def test_codec_check_uses_negotiation_and_current_tuned_decoder_with_fresh_ack(self):
        def session(label, decoder):
            return f"I tabdisplay: connected: 1920x1080 {label}\nI tabdisplay: decoder {decoder}\n"

        tuned = session("HEVC", "c2.vendor.hevc.decoder (tuned)")
        plain = session("HEVC", "c2.vendor.low_latency.decoder")
        h264 = session("H.264", "c2.vendor.avc.decoder (tuned)")
        for negotiated, evidence, later_host, ack_error, expected in (
            ("hevc", tuned, "", None, "pass"),
            ("hevc", plain, "", None, "skip"),
            ("h264", tuned, "", None, "negotiated h264"),
            ("hevc", h264, "", None, "current HEVC session"),
            ("hevc", tuned.splitlines()[0] + "\n", "", None, "one started HEVC decoder"),
            ("hevc", plain + tuned, f"\ntablet disconnected (connection closed)\n{hw.CONNECTION}2\n",
             None, "one uninterrupted"),
            ("hevc", tuned, f"\n{hw.CONNECTION}2\n", None, "one uninterrupted"),
            ("hevc", plain + tuned, "", None, "one uninterrupted"),
            ("hevc", tuned, "", OSError("No fresh ACK"), "No fresh ACK"),
        ):
            with self.subTest(negotiated=negotiated, evidence=evidence, ack_error=ack_error):
                ctx = Mock(spec=hw.CheckSession)
                ctx.daemon.side_effect = [nullcontext(Path(f"{codec}.log")) for codec in ("h264", "hevc")]
                ctx.judge.return_value = ("pass", "")

                def daemon_log(path):
                    selected = "h264" if path.stem == "h264" else negotiated
                    connection = (f"tablet connected: 1920x1080, 244 dpi; selected codec {selected} "
                                  f"(requested {path.stem}, tablet mask 0x3)\n{hw.CONNECTION}1\n{hw.DECODER_ACK}1\n")
                    return connection if path.stem == "h264" else connection + later_host

                with patch.object(hw, "stop_app"), patch.object(hw, "launch_app"), \
                        patch.object(hw, "tablet_time", return_value="now"), \
                        patch.object(hw, "logcat", side_effect=[h264, evidence]), \
                        patch.object(hw, "read_log", side_effect=daemon_log), \
                        patch.object(hw, "verify_stream"), \
                        patch.object(hw, "wait_connected_stream", side_effect=["1", ack_error or "1"]) as ack:
                    if expected in {"pass", "skip"}:
                        self.assertEqual(hw.check_tablet_codecs(ctx)[0], expected)
                    else:
                        with self.assertRaisesRegex(OSError, expected):
                            hw.check_tablet_codecs(ctx)
                self.assertEqual(ack.call_args_list, [call(ctx, Path("h264.log")), call(ctx, Path("hevc.log"))])

    def test_idle_refinement_uses_the_owners_verdict_for_both_modes(self):
        ctx = Mock(spec=hw.CheckSession)
        ctx.daemon.side_effect = [nullcontext(Path(mode + ".log")) for mode in ("vbr", "cbr")]
        ctx.judge.return_value = ("fail", "Only VBR sharpened.")
        with patch.object(hw, "wait_connected_stream", side_effect=["1", "2"]), \
                patch.object(hw, "verify_stream") as verify:
            self.assertEqual(hw.check_refinement(ctx), ("fail", "Only VBR sharpened."))
        self.assertEqual([call.args[0] for call in ctx.daemon.call_args_list], ["vbr", "cbr"])
        self.assertEqual(ctx.daemon.call_args_list, [call("vbr", "--rc", "vbr", trace="refine"),
                                                    call("cbr", "--rc", "cbr", trace="refine")])
        self.assertEqual([call.args[0].split(":")[0] for call in ctx.ready.call_args_list], ["VBR", "CBR"])
        self.assertEqual(verify.call_args_list, [call(ctx, Path("vbr.log"), "1"), call(ctx, Path("cbr.log"), "2")])
        ctx.judge.assert_called_once()

    def test_visual_checks_reject_disconnect_during_each_live_prompt(self):
        for check, args, prompt in (
            (hw.check_cursor_mode, ("overlay",), "Move the cursor off"),
            (hw.check_cursor_mode, ("overlay",), "Were alpha"),
            (hw.check_idle_stall, (), "Leave the tablet and mouse idle"),
            (hw.check_hotplug, (), "In Settings"),
            (hw.check_input, (), "Startup mapping"),
            (hw.check_input, (), "The startup deadline was forced"),
            (hw.check_input, (), "Late mapping"),
            (hw.check_refinement, (), "VBR:"),
            (hw.check_refinement, (), "CBR:"),
            (hw.check_pointer, (), "Park the cursor"),
            (hw.check_pointer, (), "Inspect the stationary pointer"),
            (hw.check_pointer, (), "Inspect the pointer after leaving"),
            (hw.check_pointer, (), "Inspect the pointer after restarting"),
            (hw.check_tablet_codecs, (), "inspect H.264"),
            (hw.check_tablet_codecs, (), "inspect HEVC"),
            (hw.check_forced_x264, (), "Do moving windows"),
        ):
            with self.subTest(check=check.__name__, prompt=prompt), TemporaryDirectory() as root:
                ctx = Mock(spec=hw.CheckSession)
                ctx.directory = Path(root)
                (ctx.directory / "layout-hotplug.json").write_text("{}")
                ctx.runner = Mock()
                ctx.adb.return_value = subprocess.CompletedProcess([], 0, b"")
                logs = {}
                active = None
                seen = []
                prompts = []
                scroll = iter(range(1, 25))

                def connect(log):
                    peer = str(next(scroll))
                    logs[log] += f"{hw.CONNECTION}{peer}\n{hw.DECODER_ACK}{peer}\n"
                    return peer

                def daemon(name="daemon", *_options, **_kwargs):
                    nonlocal active
                    active = Path(name + ".log")
                    logs[active] = f"tablet connected: 1x1; selected codec {name} (requested {name})\n"
                    return nullcontext(active)

                def read(log):
                    return logs[log]

                def process(_command, log):
                    logs[log] = "inputwatch: attached to Meta-1\n"
                    return nullcontext()

                def answer(message):
                    prompts.append(message)
                    if prompt in message:
                        seen.append(message)
                        logs[active] += "tablet disconnected (connection closed)\n"
                    return "pass", ""

                def request_frame(log):
                    peer = re.findall(rf"{hw.CONNECTION}(\d+)\b", logs[log])[-1]
                    logs[log] += f"{hw.STREAM_ACK}{peer} captured_us=101\n"

                def wait(log, pattern, offset=0, **_kwargs):
                    if pattern.startswith(hw.STREAM_ACK):
                        match = re.search(pattern, read(log)[offset:])
                        if match is None:
                            raise OSError("No fresh decoder ACK")
                        return match
                    return re.search(r"(\[.*\])", "[]")

                def android_log(_ctx, label, _since):
                    codec = "H.264" if label == "h264-logcat" else "HEVC"
                    return f"I tabdisplay: connected: 1920x1080 {codec}\nI tabdisplay: decoder vendor.decoder (tuned)\n"

                ctx.daemon.side_effect = daemon
                ctx.runner.process.side_effect = process
                ctx.ready.side_effect = ctx.judge.side_effect = answer
                ctx.wait.side_effect = wait
                ctx.request_frame.side_effect = request_frame
                with patch.multiple(hw, read_log=read,
                                    wait_connected_stream=lambda _ctx, log, *_args: connect(log),
                                    restart_stream=lambda _ctx, log, *_args: connect(log),
                                    tablet_hotplug=Mock(return_value=0), layout_matches=Mock(return_value=True),
                                    resize_tablet=Mock(side_effect=lambda _ctx: nullcontext()),
                                    stop_app=Mock(), launch_app=Mock(), tablet_time=Mock(return_value="now"),
                                    logcat=android_log, connect_peer=Mock(return_value=nullcontext(Mock())),
                                    fakeclient=Mock()), patch.object(hw.time, "sleep"), \
                        patch.object(hw.time, "monotonic_ns", return_value=100_000):
                    with self.assertRaisesRegex(OSError, "disconnected or was replaced"):
                        check(ctx, *args)
                self.assertEqual(len(seen), 1)
                self.assertEqual(prompts[-1], seen[0])

    def test_post_prompt_probe_rejects_stale_acks_and_rechecks_after_the_ack(self):
        log = Path("codec.log")
        start = f"{hw.CONNECTION}1\n{hw.DECODER_ACK}1\n"
        fresh = f"{hw.STREAM_ACK}1 captured_us=101\n"
        stale = f"{hw.STREAM_ACK}1 captured_us=100\n"
        replay = f"{hw.STREAM_ACK}1 captured_us=0\n"
        for during, ending, expected in (
            (fresh, "", None),
            (stale, "", "No fresh decoder ACK"),
            (replay * 2, "", "No fresh decoder ACK"),
            (replay + stale + fresh, "", None),
            (fresh, "tablet disconnected (connection closed)\n", "disconnected or was replaced"),
        ):
            with self.subTest(during=during, ending=ending):
                ctx = Mock(spec=hw.CheckSession)

                def wait(_log, pattern, offset, **_kwargs):
                    if match := re.search(pattern, (start + during)[offset:]):
                        return match
                    raise OSError("No fresh decoder ACK")

                ctx.wait.side_effect = wait
                with patch.object(hw, "read_log", side_effect=[start, start + during + ending]), \
                        patch.object(hw.time, "monotonic_ns", return_value=100_000):
                    if expected:
                        with self.assertRaisesRegex(OSError, expected):
                            hw.verify_stream(ctx, log, "1")
                    else:
                        hw.verify_stream(ctx, log, "1")
                ctx.request_frame.assert_called_once_with(log)

    def test_daemon_uses_layout_file_inside_check_artifacts(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            runner = Mock()
            runner.process.return_value = nullcontext(Mock(returncode=0))
            ctx = hw.CheckSession(hw.CHECKS[0], directory, "tablet", runner, None, None)
            with patch.object(ctx, "wait"):
                with ctx.daemon(local=True, trace="shutdown"):
                    pass
                self.assertEqual(runner.process.call_args.args[0][-2:],
                                 ["--layout-file", str(directory / "layout.json")])
                self.assertEqual(runner.process.call_args.args[0][-4:-2],
                                 ["--sprite-file", str(directory / "daemon-sprite.bin")])
                with ctx.daemon(layout_name="layout-hotplug.json"):
                    pass
                self.assertEqual(runner.process.call_args.args[0][-2:],
                                 ["--layout-file", str(directory / "layout-hotplug.json")])

    def test_charger_expects_activity_exit_with_diagnostics(self):
        with TemporaryDirectory() as root:
            log = Path(root) / "daemon.log"
            log.write_text(STAT)
            ctx = Mock(spec=hw.CheckSession)
            ctx.daemon.return_value = nullcontext(log)
            ctx.judge.return_value = ("pass", "")
            ctx.adb.side_effect = [
                subprocess.CompletedProcess([], 0, b"34\n"),
                subprocess.CompletedProcess([], 0, b"12-14 05:03:53.123456789\n"),
                subprocess.CompletedProcess([], 0, b"I tabdisplay: power disconnected; closing\n"),
            ]
            self.assertEqual(hw.check_charger(ctx), ("pass", ""))
            self.assertIn("DisplayActivity should close", ctx.ready.call_args.args[0])
            ctx.wait.assert_called_with(log, "tablet disconnected", len(STAT), timeout=15)
            self.assertIn("am_anr:I", ctx.adb.call_args.args)

    def test_charger_reports_missing_exit_and_android_failures(self):
        for evidence, message in (
            (b"", "did not log the expected power-disconnect exit"),
            (b"I tabdisplay: power disconnected; closing\nANR in com.tabdisplay", "crash, SecurityException, or ANR"),
            (b"E AndroidRuntime: Process: com.tabdisplay, PID: 123\n"
             b"E AndroidRuntime: java.lang.SecurityException", "crash, SecurityException, or ANR"),
            (b"I am_anr: [0,123,com.tabdisplay,0,reason]", "crash, SecurityException, or ANR"),
        ):
            with self.subTest(evidence=evidence), TemporaryDirectory() as root:
                log = Path(root) / "daemon.log"
                log.write_text(STAT)
                ctx = Mock(spec=hw.CheckSession)
                ctx.daemon.return_value = nullcontext(log)
                ctx.adb.side_effect = [
                    subprocess.CompletedProcess([], 0, b"34"),
                    subprocess.CompletedProcess([], 0, b"12-14 05:03:53.123"),
                    subprocess.CompletedProcess([], 0, evidence),
                ]
                with self.assertRaisesRegex(OSError, message):
                    hw.check_charger(ctx)
                ctx.judge.assert_not_called()

    def test_charger_skips_non_api34_and_ignores_unrelated_crashes(self):
        ctx = Mock(spec=hw.CheckSession)
        ctx.adb.return_value = subprocess.CompletedProcess([], 0, b"35")
        with self.assertRaisesRegex(hw.CheckSkipped, "Needs Android API 34"):
            hw.check_charger(ctx)
        ctx.daemon.assert_not_called()
        hw.require_clean_android_exit("ANR in com.tabdisplay.other\nProcess: com.example.other, PID: 123")

    def test_service_restored_on_interrupt_only_if_active(self):
        service = ("systemctl", "--user")
        name = "tabdisplay.service"
        active = (*service, "is-active", name)
        stop, start = (*service, "stop", name), (*service, "start", name)
        loaded = (*service, "show", "--property=LoadState", "--value", name)
        reload = (*service, "daemon-reload")
        runner = FakeRunner({active: (0, b"active"), stop: (0, b""), start: (0, b""),
                             loaded: (0, b"loaded"), reload: (0, b"")})
        with TemporaryDirectory() as root, patch.dict(hw.os.environ, XDG_RUNTIME_DIR=root):
            with self.assertRaises(hw.QuitRun), hw.paused_service(runner, lambda _message: None):
                self.assertEqual(len(list(Path(root).rglob("*.conf"))), 1)
                raise hw.QuitRun
            self.assertEqual(list(Path(root).rglob("*.conf")), [])
        self.assertEqual(runner.commands, [active, loaded, reload, stop, reload, start])
        runner = FakeRunner()
        with hw.paused_service(runner, lambda _message: None):
            pass
        self.assertEqual(runner.commands, [active, loaded])

    def test_tablet_selection_requires_a_unique_authorized_device(self):
        args = ("adb", "devices", "-l")
        runner = FakeRunner({args: (0, b"List of devices attached\nfirst device usb:1-2\nsecond unauthorized usb:1-3\n")})
        self.assertEqual(hw.select_serial(runner, None), "first")
        runner.responses[args] = (0, b"first device usb:1-2\nsecond device usb:1-3\n")
        self.assertIsNone(hw.select_serial(runner, None))
        self.assertEqual(hw.select_serial(runner, "second"), "second")

    def test_failed_preflight_json_is_still_a_machine_fact(self):
        payload = {"checks": [{"name": "Test", "status": "FAIL", "detail": "", "hint": ""}],
                   "capabilities": dict.fromkeys(hw.CAPABILITY_KEYS, False)}
        runner = FakeRunner({(hw.PYTHON, "host/preflight.py", "--hardware-json"):
                             (1, json.dumps(payload).encode())})
        facts = hw.machine_facts(runner, None)
        self.assertEqual(facts["preflight_summary"], {"PASS": 0, "WARN": 0, "FAIL": 1})
        self.assertIsNone(facts["tablet"])

    def test_input_mapping_requires_observer_attachment_before_asking_operator(self):
        for missing in ({"startup", "late"}, {"late"}, set()):
            with self.subTest(missing=missing), TemporaryDirectory() as root:
                ctx = Mock(spec=hw.CheckSession)
                ctx.directory = Path(root)
                ctx.daemon.side_effect = lambda branch, **_: nullcontext(ctx.directory / f"{branch}.log")
                (ctx.directory / "late.log").write_text("touch and pen devices created")
                ctx.runner = Mock()
                ctx.judge.return_value = ("pass", "yes")

                def process(_args, log):
                    branch = log.stem.split("-")[0]
                    log.write_text("no monitor matched 'meta'\n" if branch in missing
                                   else "inputwatch: attached to Meta-1\n")
                    return nullcontext()

                ctx.runner.process.side_effect = process
                with patch.object(hw, "wait_connected_stream", return_value="1"), patch.object(hw, "verify_stream"):
                    if missing:
                        with self.assertRaisesRegex(OSError, "Input observer did not attach"):
                            hw.check_input(ctx)
                        ctx.judge.assert_not_called()
                    else:
                        self.assertEqual(hw.check_input(ctx), ("pass", "yes"))
                        ctx.judge.assert_called_once()

    def test_wire_framing_and_padded_boundary(self):
        kind, hello = hw.read_record(BytesIO(hw.hello(version=4)))
        self.assertEqual((kind, hello[:6]), (b"H", b"TABD\x04\x00"))
        kind, config = hw.read_record(BytesIO(hw.config(4, 1280, 720)))
        self.assertEqual((kind, struct.unpack("<HIIB", config)), (b"C", (4, 1280, 720, 0)))
        with patch.object(hw.daemon_module(), "MAX_MSG", 24):
            padded = hw.padded_keyframe(b"data")
            self.assertEqual(len(padded), 24)
            self.assertEqual(padded[:9], b"data\0\0\0\1\x0c")
            self.assertEqual(padded[-1:], b"\x80")
            with self.assertRaises(OSError):
                hw.read_record(BytesIO(hw.record(b"V", padded + b" ")))
        with self.assertRaises(OSError):
            hw.read_record(BytesIO(hw.record(b"V", b"data")[:-1]))

    def test_restored_layout_matches_saved_positions_and_scale(self):
        saved = {"eDP-1": {"pos": {"eDP-1": [0, 0], "virtual": [1920, 0]}, "scale": 1.75}}
        applied = [("eDP-1", 0, 0, 1.0), ("Meta-0", 1920, 0, 1.75)]
        self.assertTrue(hw.layout_matches(saved, applied))
        self.assertFalse(hw.layout_matches({}, applied))
        self.assertFalse(hw.layout_matches(saved, applied[:1]))
        self.assertFalse(hw.layout_matches(saved, [applied[0], ("Meta-0", 1920, 0, 1.0)]))
        self.assertFalse(hw.layout_matches(saved, [applied[0], ("Meta-0", 1800, 0, 1.75)]))

    def test_shutdown_requires_zero_status_without_fallback(self):
        ok = "hwcheck: tdcap exit after EOF: 0"
        self.assertTrue(hw.clean_capture_shutdown(ok))
        self.assertFalse(hw.clean_capture_shutdown(ok + "\n hwcheck: tdcap kill fallback"))
        self.assertFalse(hw.clean_capture_shutdown(""))
        self.assertFalse(hw.clean_capture_shutdown("hwcheck: tdcap exit after EOF: 1"))
        ctx = Mock(spec=hw.CheckSession)
        ctx.daemon.return_value = nullcontext(Path("daemon.log"))
        with patch.object(hw, "fakeclient"), patch.object(hw, "read_log", return_value=ok[:-1] + "1"):
            with self.assertRaisesRegex(OSError, "No clean tdcap exit"):
                hw.check_clean_shutdown(ctx)

    def test_screenshot_saves_only_valid_png_and_records_filename(self):
        args = ("adb", "-s", "tablet", "exec-out", "screencap", "-p")
        png = b"\x89PNG\r\n\x1a\nimage"
        runner = FakeRunner({args: (0, png)})
        with TemporaryDirectory() as root:
            check_dir = Path(root) / "13-pointer"
            check_dir.mkdir()
            ctx = hw.CheckSession(hw.CHECKS[12], check_dir, "tablet", runner, None, None)
            ctx.screenshot("resize")
            self.assertEqual(ctx.screenshots, ["13-pointer/screenshots/resize.png"])
            self.assertEqual((Path(root) / ctx.screenshots[0]).read_bytes(), png)
            runner.responses[args] = 0, b"not a PNG"
            with self.assertRaises(OSError):
                ctx.screenshot("reconnect")
            runner.responses[args] = 1, png
            with self.assertRaises(OSError):
                ctx.screenshot("nonzero")
            self.assertEqual(len(ctx.screenshots), 1)
