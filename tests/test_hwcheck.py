import json
import struct
import subprocess
import unittest
from contextlib import nullcontext
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from bench import hwcheck as hw


STAT = ("60.0 fps, 8.3 Mbit/s | capture->on-screen ms: p50 39.6 p95 56.9 max 62.1"
        " | encode 11.2, relay 0.1, tablet 15.6, link rtt 2.9")


class FakeRunner:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.commands = []

    def command(self, *args, **kwargs):
        self.commands.append(args)
        code, out = self.responses.get(args, (1, b""))
        return subprocess.CompletedProcess(args, code, out, b"")


class CheckRegistryTest(unittest.TestCase):
    def test_all_17_checks_are_registered_in_order(self):
        self.assertEqual([check.number for check in hw.CHECKS], list(range(1, 18)))
        self.assertEqual([check.id for check in hw.CHECKS], [
            "repeated-eof", "clean-shutdown", "codecs-dmabuf", "cursor-metadata",
            "reconnect-resize", "idle-and-stalled-write", "hotplug-layout",
            "input-mapping", "adb-reverse-recovery", "idle-refinement-rc",
            "build-install-together", "version-mismatch", "pointer-placement",
            "tablet-decode-codecs", "decoder-buffer-limit", "charger-disconnect-api34",
            "motion-benchmark",
        ])

    def test_number_selection_and_resume_ignore_completed_but_keep_skips(self):
        args = hw.parse_args(["--only", "1,3,9,17", "--from", "3", "--resume", "record.json"])
        history = [hw.CheckOutcome(3, "codecs-dmabuf", "pass"),
                   hw.CheckOutcome(9, "adb-reverse-recovery", "skip"),
                   hw.CheckOutcome(17, "motion-benchmark", "fail")]
        self.assertEqual([item.number for item in hw.selected_checks(args.only, args.first, history)], [9])
        self.assertEqual(hw.selected_checks({1}, 2, []), [])
        self.assertEqual(args.resume, Path("record.json"))

    def test_invalid_check_number(self):
        for value in ("0", "1,18", "not-a-number", "1,"):
            with self.subTest(value=value):
                with self.assertRaises(hw.argparse.ArgumentTypeError):
                    hw.check_numbers(value)

    def test_list_prints_all_checks_without_touching_system(self):
        printed = []
        runner = FakeRunner()
        self.assertEqual(hw.main(["--list"], runner=runner, say=printed.append), 0)
        self.assertEqual(len(printed), 21)
        self.assertIn("  1. repeated-eof:", printed[1])
        self.assertIn(" 17. motion-benchmark:", printed[-1])
        self.assertEqual(runner.commands, [])


class StatsTest(unittest.TestCase):
    def test_parse_real_log_prefix_and_optional_in_flight_suffix(self):
        log = f"2026-11-25 12:00:00,417 INFO  {STAT} | in flight 1\nnot a stats line\n{STAT}\n"
        self.assertEqual(hw.parse_stats(log), [
            hw.StatsSample(60.0, 8.3, 39.6, 56.9, 62.1, 11.2, 0.1, 15.6, 2.9)
        ] * 2)

    def test_ignore_incomplete_or_malformed_stats(self):
        for text in ("", "60 fps", STAT.replace("p50", "median"),
                     STAT.replace("60.0", "-60.0"), STAT.replace("39.6", "39..6")):
            self.assertEqual(hw.parse_stats(text), [], text)

    def test_motion_only_compares_full_windows_from_during_the_load(self):
        log = "\n".join(f"2026-11-25 12:00:{second:02},100 INFO {STAT}" for second in (0, 5, 10, 15, 20))
        samples = hw.motion_samples(log, datetime(2026, 11, 25, 12), datetime(2026, 11, 25, 12, 0, 16))
        self.assertEqual(samples, hw.parse_stats(STAT) * 2)
        self.assertEqual(hw.motion_samples("", datetime.min, datetime.max), [])

    def test_baseline_uses_lowest_fps_and_highest_latencies_in_full_windows(self):
        reference, = hw.parse_stats(STAT)
        self.assertTrue(hw.meets_baseline(hw.benchmark_measurements([reference])))
        for field, bad in (("60.0", "59.9"), ("39.6", "41.1"), ("56.9", "57.1"), ("39.6", "0.0")):
            with self.subTest(field=field, bad=bad):
                samples = [reference, *hw.parse_stats(STAT.replace(field, bad))]
                self.assertFalse(hw.meets_baseline(hw.benchmark_measurements(samples)))
        self.assertFalse(hw.meets_baseline(hw.benchmark_measurements([])))
        self.assertEqual(hw.benchmark_measurements([reference])["max_ms"], 62.1)

    def test_motion_check_requires_two_complete_windows(self):
        reference, = hw.parse_stats(STAT)
        for count in (0, 1, 2):
            with self.subTest(count=count), patch.object(hw, "motion") as motion, patch.object(hw, "read_log"), \
                    patch.object(hw, "motion_samples", return_value=[reference] * count):
                ctx = Mock(spec=hw.CheckSession)
                ctx.daemon.return_value = nullcontext(Path("daemon.log"))
                ctx.measurements = {}
                if count < 2:
                    with self.assertRaisesRegex(OSError, f"at least two .* recorded {count}"):
                        hw.check_motion(ctx)
                else:
                    self.assertIn("60.0 fps", hw.check_motion(ctx))
                motion.assert_called_once_with(ctx, "motion", 20)
                self.assertEqual(ctx.measurements["complete_windows"], count)


class ReportTest(unittest.TestCase):
    def test_report_round_trip_and_atomic_overwrite(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "results.json"
            sample, = hw.parse_stats(STAT)
            report = hw.RunReport({"os": "Ubuntu"}, "./artifacts", [
                hw.CheckOutcome(17, "motion-benchmark", "pass", stats=[sample],
                                screenshots=["resize.png"], measurements={"fps": 60.0})
            ])
            report.save(path)
            self.assertEqual(hw.RunReport.load(path), report)
            self.assertEqual(json.loads(path.read_text())["outcomes"][0]["stats"][0]["p50_ms"], 39.6)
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
            report.machine["not-serializable"] = object()
            with self.assertRaises(TypeError):
                report.save(path)
            self.assertEqual(path.read_text(), original)
            self.assertEqual(list(Path(root).iterdir()), [path])

    def test_cli_saves_a_check_before_quit_and_resumes_in_same_report(self):
        def first(ctx):
            (ctx.directory / "daemon.log").write_text(STAT)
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
            self.assertEqual(saved.outcomes[0].stats, hw.parse_stats(STAT))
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
    def test_idle_refinement_uses_the_owners_verdict_for_both_modes(self):
        ctx = Mock(spec=hw.CheckSession)
        ctx.daemon.side_effect = [nullcontext(Path(mode + ".log")) for mode in ("vbr", "cbr")]
        ctx.judge.return_value = ("fail", "Only VBR sharpened.")
        self.assertEqual(hw.check_refinement(ctx), ("fail", "Only VBR sharpened."))
        self.assertEqual([call.args[0] for call in ctx.daemon.call_args_list], ["vbr", "cbr"])
        self.assertEqual([call.args[0].split(":")[0] for call in ctx.ready.call_args_list], ["VBR", "CBR"])
        self.assertEqual(ctx.wait.call_count, 2)
        ctx.judge.assert_called_once()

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
        args = ("adb", "devices")
        runner = FakeRunner({args: (0, b"List of devices attached\nfirst\tdevice\nsecond\tunauthorized\n")})
        self.assertEqual(hw.select_serial(runner, None), "first")
        runner.responses[args] = (0, b"first\tdevice\nsecond\tdevice\n")
        self.assertIsNone(hw.select_serial(runner, None))
        self.assertEqual(hw.select_serial(runner, "second"), "second")

    def test_failed_preflight_json_is_still_a_machine_fact(self):
        runner = FakeRunner({(hw.PYTHON, "host/preflight.py", "--json"):
                             (1, b'[{"name":"Test","status":"FAIL"}]')})
        facts = hw.machine_facts(runner, None)
        self.assertEqual(facts["preflight_summary"], {"PASS": 0, "WARN": 0, "FAIL": 1})
        self.assertIsNone(facts["tablet"])

    def test_wire_framing_and_padded_boundary(self):
        kind, hello = hw.read_record(BytesIO(hw.hello(version=4)))
        self.assertEqual((kind, hello[:6]), (b"H", b"TABD\x04\x00"))
        kind, config = hw.read_record(BytesIO(hw.config(4, 1280, 720)))
        self.assertEqual((kind, struct.unpack("<HIIB", config)), (b"C", (4, 1280, 720, 0)))
        with patch.object(hw, "MAX_RECORD", 24):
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

    def test_shutdown_requires_zero_status_without_fallback(self):
        ok = "hwcheck: tdcap exit after EOF: 0"
        self.assertTrue(hw.clean_capture_shutdown(ok))
        self.assertFalse(hw.clean_capture_shutdown(ok + "\n hwcheck: tdcap kill fallback"))
        self.assertFalse(hw.clean_capture_shutdown(""))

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
            self.assertEqual(len(ctx.screenshots), 1)
