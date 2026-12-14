import json
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from host import preflight as pf

MUTTER_OWNER = (
    "gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
    "--object-path", "/org/freedesktop/DBus", "--method",
    "org.freedesktop.DBus.NameHasOwner", "org.gnome.Mutter.ScreenCast",
)


class FakeProbe(pf.SystemProbe):
    def __init__(self):
        self.environment = {}
        self.tools = set()
        self.commands = {}
        self.nodes = []
        self.paths = set()
        self.readable = set()
        self.writable = set()
        self.libraries = set()
        self.sockets = set()
        self.modules = {}
        self.displays = {}
        self.encoders = set()

    def env(self, name):
        return self.environment.get(name)

    def which(self, name):
        return f"/usr/bin/{name}" if name in self.tools else None

    def run_cmd(self, *args):
        code, output = self.commands.get(args, (1, ""))
        return subprocess.CompletedProcess(args, code, output)

    def glob(self, pattern):
        return self.nodes if pattern == "/dev/dri/renderD*" else []

    def path_exists(self, path):
        return path in self.paths

    def path_readable(self, path):
        return path in self.readable

    def path_writable(self, path):
        return path in self.writable

    def library_available(self, name):
        return name in self.libraries

    def socket_reachable(self, path):
        return path in self.sockets

    def x_display(self, display):
        return self.displays.get(display, pf.XDisplay.UNREACHABLE)

    def avcodec_has_encoder(self, name):
        return name in self.encoders

    def import_module(self, name):
        if name not in self.modules:
            raise ImportError(name)
        return self.modules[name]


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.probe = FakeProbe()

    def assert_status(self, check, status, detail=""):
        result = check(self.probe)
        self.assertEqual(result.status, status)
        self.assertIn(detail, result.detail)
        return result

    def test_desktop_requires_gnome_wayland(self):
        self.assert_status(pf.check_desktop, pf.Status.FAIL, "unset")
        self.probe.environment.update(XDG_SESSION_TYPE="x11", XDG_CURRENT_DESKTOP="ubuntu:GNOME")
        self.assert_status(pf.check_desktop, pf.Status.FAIL, "x11")
        self.probe.environment["XDG_SESSION_TYPE"] = "wayland"
        self.assert_status(pf.check_desktop, pf.Status.WARN, "gdbus is not available")
        self.probe.tools.add("gdbus")
        self.probe.commands[MUTTER_OWNER] = (0, "(false,)\n")
        self.assert_status(pf.check_desktop, pf.Status.FAIL, "no Mutter ScreenCast owner")
        self.probe.commands[MUTTER_OWNER] = (1, "Could not connect")
        self.assert_status(pf.check_desktop, pf.Status.FAIL, "could not query the session bus")
        self.probe.environment["XDG_CURRENT_DESKTOP"] = "KDE"
        self.assert_status(pf.check_desktop, pf.Status.WARN, "unverified")
        self.probe.environment["DESKTOP_SESSION"] = "gnome-wayland"
        self.assert_status(pf.check_desktop, pf.Status.FAIL, "could not query")
        self.probe.commands[MUTTER_OWNER] = (0, "(true,)\n")
        self.assert_status(pf.check_desktop, pf.Status.PASS, "Mutter ScreenCast owner")

    def test_xwayland_requires_a_reachable_xwayland_display_with_xfixes(self):
        self.probe.tools.add("Xwayland")
        self.assert_status(pf.check_xwayland, pf.Status.WARN)
        self.probe.environment["DISPLAY"] = ":999"
        self.assert_status(pf.check_xwayland, pf.Status.WARN, "Could not open DISPLAY")
        self.probe.environment["DISPLAY"] = ":0"
        self.probe.displays[":0"] = pf.XDisplay.NOT_XWAYLAND
        self.assert_status(pf.check_xwayland, pf.Status.WARN, "does not advertise the XWAYLAND extension")
        self.probe.displays[":0"] = pf.XDisplay.NO_XFIXES
        self.assert_status(pf.check_xwayland, pf.Status.WARN, "does not advertise XFixes")
        self.probe.displays[":0"] = pf.XDisplay.READY
        self.assert_status(pf.check_xwayland, pf.Status.WARN, "client library is unavailable")
        self.probe.libraries.add("libXfixes.so.3")
        self.assert_status(pf.check_xwayland, pf.Status.PASS)

    def test_system_x_display_queries_extensions_on_the_open_connection(self):
        with patch.object(pf.ctypes, "CDLL") as load:
            x11 = load.return_value
            x11.XOpenDisplay.return_value = 42
            for advertised, expected in (
                ([False], pf.XDisplay.NOT_XWAYLAND),
                ([True, False], pf.XDisplay.NO_XFIXES),
                ([True, True], pf.XDisplay.READY),
            ):
                with self.subTest(advertised=advertised):
                    x11.XQueryExtension.reset_mock()
                    x11.XCloseDisplay.reset_mock()
                    x11.XQueryExtension.side_effect = advertised
                    self.assertIs(pf.SystemProbe().x_display(":0"), expected)
                    names = [call.args[:2] for call in x11.XQueryExtension.call_args_list]
                    self.assertEqual(names, [(42, b"XWAYLAND"), (42, b"XFIXES")][:len(advertised)])
                    x11.XCloseDisplay.assert_called_once_with(42)

    def test_pipewire_client_answer(self):
        self.probe.tools.update(("pw-cli", "systemctl"))
        self.assert_status(pf.check_pipewire, pf.Status.FAIL)
        self.probe.commands["systemctl", "--user", "is-active", "pipewire"] = (0, "active")
        result = self.assert_status(pf.check_pipewire, pf.Status.WARN, "pw-cli could not reach")
        self.assertIn("User service state: active", result.detail)
        self.probe.commands["pw-cli", "info", "0"] = (0, "Core")
        self.assert_status(pf.check_pipewire, pf.Status.PASS, "responded")

    def test_pipewire_without_pw_cli(self):
        self.probe.environment["XDG_RUNTIME_DIR"] = "/run/user/1000"
        self.probe.tools.add("systemctl")
        self.assert_status(pf.check_pipewire, pf.Status.FAIL)
        self.probe.commands["systemctl", "--user", "is-active", "pipewire"] = (0, "active")
        self.assert_status(pf.check_pipewire, pf.Status.WARN, "User service state: active")
        self.probe.commands.clear()
        self.probe.sockets.add(Path("/run/user/1000/pipewire-0"))
        self.assert_status(pf.check_pipewire, pf.Status.WARN, "socket")

    def test_hardware_pipewire_capabilities_distinguish_reachability_from_active_service(self):
        self.probe.environment["XDG_RUNTIME_DIR"] = "/run/user/1000"
        self.probe.tools.add("systemctl")
        self.probe.commands["systemctl", "--user", "is-active", "pipewire"] = (0, "active")
        socket = Path("/run/user/1000/pipewire-0")
        for has_cli, reachable, responds, expected in (
            (False, True, False, (True, False)),
            (False, False, False, (False, False)),
            (True, True, False, (False, False)),
            (True, True, True, (True, True)),
        ):
            with self.subTest(has_cli=has_cli, reachable=reachable, responds=responds):
                self.probe.tools = {"systemctl", "pw-cli"} if has_cli else {"systemctl"}
                self.probe.sockets = {socket} if reachable else set()
                self.probe.commands["pw-cli", "info", "0"] = (0 if responds else 1, "")
                with redirect_stdout(output := StringIO()):
                    pf.main(["--hardware-json"], self.probe)
                caps = json.loads(output.getvalue())["capabilities"]
                self.assertEqual((caps["pipewire"], caps["pipewire_cli"]), expected)

    def test_secondary_vaapi_encoders_warn_when_default_is_unavailable(self):
        first, second = "/dev/dri/renderD128", "/dev/dri/renderD129"
        self.probe.nodes = [first, second]
        self.probe.tools.add("vainfo")
        self.probe.commands["vainfo", "--display", "drm", "--device", first] = (1, "permission denied")
        self.probe.commands["vainfo", "--display", "drm", "--device", second] = (
            0, "    VAProfileH264Main : VAEntrypointEncSlice\n"
               "    VAProfileHEVCMain : VAEntrypointEncSliceLP\n",
        )
        self.assert_status(pf.check_encoder, pf.Status.FAIL, f"tdcap uses {first}")
        self.probe.encoders.add("libx264")
        result = self.assert_status(pf.check_encoder, pf.Status.WARN, f"advertised by vainfo on {second}")
        self.assertIn(f"tdcap uses {first}", result.detail)

    def test_default_vaapi_encoder_passes_even_if_listed_after_secondary(self):
        first, second = "/dev/dri/renderD128", "/dev/dri/renderD129"
        self.probe.nodes = [second, first]
        self.probe.tools.add("vainfo")
        for node in self.probe.nodes:
            self.probe.commands["vainfo", "--display", "drm", "--device", node] = (
                0, "    VAProfileH264Main : VAEntrypointEncSlice\n"
            )
        result = self.assert_status(pf.check_encoder, pf.Status.PASS, f"H.264 encode advertised by vainfo on {first}")
        self.assertIn("live encode not run", result.detail)

    def test_hevc_only_points_out_the_daemon_default(self):
        node = "/dev/dri/renderD128"
        self.probe.nodes = [node]
        self.probe.tools.add("vainfo")
        self.probe.commands["vainfo", "--display", "drm", "--device", node] = (
            0, "    VAProfileH264Main : VAEntrypointVLD\n"
               "    VAProfileHEVCMain : VAEntrypointEncSliceLP\n",
        )
        result = self.assert_status(pf.check_encoder, pf.Status.WARN, "VAAPI HEVC encode")
        self.assertIn("--codec hevc", result.hint)
        self.assertIn("Default H.264 needs", result.hint)
        self.probe.encoders.add("libx264")
        result = self.assert_status(pf.check_encoder, pf.Status.WARN, "VAAPI HEVC encode")
        self.assertIn("fall back to libx264", result.hint)

    def test_software_encoders_with_no_render_nodes_or_no_vainfo(self):
        self.probe.encoders.add("libx264")
        result = self.assert_status(pf.check_encoder, pf.Status.WARN, "No DRM render nodes")
        self.assertIn("libavcodec provides libx264", result.detail)
        self.assertIn("higher CPU", result.hint)
        self.assertIn("60 fps", result.hint)
        self.probe.nodes = ["/dev/dri/renderD128"]
        self.assert_status(pf.check_encoder, pf.Status.WARN, "vainfo not found")

    def test_libx265_is_not_a_tdcap_fallback_and_ffmpeg_cli_is_not_evidence(self):
        self.probe.encoders.add("libx265")
        self.probe.tools.add("ffmpeg")
        cmd = ("ffmpeg", "-hide_banner", "-encoders")
        for encoder in ("libx265", "libx264"):
            with self.subTest(encoder=encoder):
                self.probe.commands[cmd] = (0, f" V....D {encoder} valid command output\n")
                self.assert_status(pf.check_encoder, pf.Status.FAIL, "libx264 was not found")

    def test_system_avcodec_lookup_uses_the_library_selected_for_tdcap(self):
        result = subprocess.CompletedProcess([], 0, "/opt/ffmpeg/lib\n")
        with patch.object(pf.SystemProbe, "run_cmd", return_value=result) as cmd, patch.object(pf.ctypes, "CDLL") as load:
            lookup = load.return_value.avcodec_find_encoder_by_name
            lookup.side_effect = [None, 42]
            self.assertFalse(pf.SystemProbe().avcodec_has_encoder("libx264"))
            self.assertTrue(pf.SystemProbe().avcodec_has_encoder("libx264"))
            cmd.assert_called_with("pkg-config", "--variable=libdir", "libavcodec")
            load.assert_called_with("/opt/ffmpeg/lib/libavcodec.so")
            lookup.assert_called_with(b"libx264")

    def test_decoder_only_vaapi_and_unrelated_software_encoders_fail(self):
        node = "/dev/dri/renderD128"
        self.probe.nodes = [node]
        self.probe.tools.add("vainfo")
        self.probe.commands["vainfo", "--display", "drm", "--device", node] = (
            0, "    VAProfileH264Main : VAEntrypointVLD\n"
               "    VAProfileAV1Profile0 : VAEntrypointEncSlice\n"
               "    VAProfileHEVCMain : VAEntrypointEncSliceLP_unrecognized\n",
        )
        self.probe.encoders.add("libx264rgb")
        self.assert_status(pf.check_encoder, pf.Status.FAIL, "No VAAPI")

    def test_adb_missing_disconnected_unauthorized_and_authorized(self):
        self.assert_status(pf.check_adb, pf.Status.FAIL, "not found")
        self.probe.tools.add("adb")
        self.assert_status(pf.check_adb, pf.Status.WARN, "adb devices failed")
        cmd = ("adb", "devices", "-l")
        header = "List of devices attached\n"
        self.probe.commands[cmd] = (0, header + "\n")
        self.assert_status(pf.check_adb, pf.Status.WARN, "no authorized device")
        self.probe.commands[cmd] = (0, header + "serial1\toffline\n")
        self.assert_status(pf.check_adb, pf.Status.WARN, "no authorized device")
        self.probe.commands[cmd] = (0, header + "serial1\tunauthorized\n")
        self.assert_status(pf.check_adb, pf.Status.WARN, "unauthorized")
        self.probe.commands[cmd] = (0, header + "serial2    device usb:1-4 transport_id:2\n")
        result = self.assert_status(pf.check_adb, pf.Status.PASS, "connected")
        self.assertNotIn("serial2", result.detail)

    def test_adb_requires_a_unique_device_or_authorized_serial_override(self):
        self.probe.tools.add("adb")
        command = ("adb", "devices", "-l")
        self.probe.commands[command] = (0, "List of devices attached\nfirst    device usb:1-4\nsecond    device usb:1-5\n")
        result = self.assert_status(pf.check_adb, pf.Status.WARN, "multiple devices")
        self.assertIn("ADB_SERIAL", result.hint)
        self.probe.environment["ADB_SERIAL"] = "missing"
        self.assert_status(pf.check_adb, pf.Status.WARN, "does not select an authorized device")
        self.probe.environment["ADB_SERIAL"] = "second"
        self.assert_status(pf.check_adb, pf.Status.PASS, "selects an authorized device")
        self.probe.commands[command] = (0, "List of devices attached\nfirst\tdevice\nsecond\tunauthorized\n")
        self.assert_status(pf.check_adb, pf.Status.WARN, "does not select an authorized device")
        del self.probe.environment["ADB_SERIAL"]
        self.assert_status(pf.check_adb, pf.Status.WARN, "multiple devices")

    def test_adb_authorized_network_transport_does_not_pass_as_usb(self):
        self.probe.tools.add("adb")
        for serial in ("192.168.1.50:5555", "adb-example._adb-tls-connect._tcp", "emulator-5554"):
            self.probe.commands["adb", "devices", "-l"] = (
                0, f"List of devices attached\n{serial}    device product:tablet transport_id:2\n",
            )
            for override in (None, serial):
                with self.subTest(serial=serial, override=override):
                    if override:
                        self.probe.environment["ADB_SERIAL"] = override
                    else:
                        self.probe.environment.pop("ADB_SERIAL", None)
                    result = self.assert_status(pf.check_adb, pf.Status.WARN, "no USB transport")
                    self.assertIn("USB serial", result.hint)

    def test_build_tools_list_missing_commands(self):
        self.probe.tools.add("gcc")
        result = self.assert_status(pf.check_build_tools, pf.Status.FAIL, "make, pkg-config")
        self.assertIn("sudo apt-get install", result.hint)
        self.probe.tools.update(("make", "pkg-config"))
        self.assert_status(pf.check_build_tools, pf.Status.PASS)

    def test_build_libraries_list_missing_pkg_config_modules(self):
        self.assert_status(pf.check_build_libraries, pf.Status.FAIL, "without pkg-config")
        self.probe.tools.add("pkg-config")
        for lib in ("libpipewire-0.3", "libavcodec", "libavfilter", "libavutil"):
            self.probe.commands["pkg-config", "--exists", lib] = (0, "")
        self.assert_status(pf.check_build_libraries, pf.Status.FAIL, "libdrm")
        self.probe.commands["pkg-config", "--exists", "libdrm"] = (0, "")
        self.assert_status(pf.check_build_libraries, pf.Status.PASS)

    def test_x11_checks_runtime_libraries_not_headers(self):
        self.probe.libraries.add("libX11.so.6")
        self.assert_status(pf.check_x11_libraries, pf.Status.FAIL, "libXfixes.so.3")
        self.probe.libraries.add("libXfixes.so.3")
        self.assert_status(pf.check_x11_libraries, pf.Status.PASS)

    def test_python_gi_requires_glib_and_gio(self):
        self.assert_status(pf.check_python_gi, pf.Status.FAIL, "Cannot import gi.")
        self.probe.modules["gi"] = Mock()
        result = self.assert_status(pf.check_python_gi, pf.Status.FAIL, "GLib")
        self.assertIn("/usr/bin/python3", result.hint)
        self.probe.modules["gi.repository.GLib"] = object()
        self.assert_status(pf.check_python_gi, pf.Status.FAIL, "Gio")
        self.probe.modules["gi.repository.Gio"] = object()
        self.assert_status(pf.check_python_gi, pf.Status.PASS)

    def test_gtk_requires_version_four(self):
        self.assert_status(pf.check_gtk, pf.Status.WARN)
        gi = self.probe.modules["gi"] = Mock()
        gi.require_version.side_effect = ValueError("Namespace Gtk not available")
        self.assert_status(pf.check_gtk, pf.Status.WARN)
        gi.require_version.side_effect = None
        self.probe.modules["gi.repository.Gtk"] = object()
        self.assert_status(pf.check_gtk, pf.Status.PASS)
        gi.require_version.assert_called_with("Gtk", "4.0")

    def test_uinput_requires_read_and_write_access(self):
        path = "/dev/uinput"
        self.assert_status(pf.check_uinput, pf.Status.WARN, "missing")
        self.probe.paths.add(path)
        self.probe.readable.add(path)
        self.assert_status(pf.check_uinput, pf.Status.WARN, "not readable and writable")
        self.probe.writable.add(path)
        self.assert_status(pf.check_uinput, pf.Status.PASS)
        self.probe.readable.remove(path)
        self.assert_status(pf.check_uinput, pf.Status.WARN, "not readable and writable")

    def test_jdk_is_optional_but_requires_version_seventeen(self):
        self.assert_status(pf.check_jdk, pf.Status.WARN)
        self.probe.tools.add("javac")
        self.probe.commands["/usr/bin/javac", "-version"] = (0, "javac 17.0.13\n")
        self.assert_status(pf.check_jdk, pf.Status.PASS)
        self.probe.environment["JAVA_HOME"] = "/opt/jdk"
        self.probe.commands["/opt/jdk/bin/javac", "-version"] = (0, "javac 21.0.3\n")
        self.assert_status(pf.check_jdk, pf.Status.WARN)
        self.probe.commands["/opt/jdk/bin/javac", "-version"] = (0, "javac 17\n")
        self.assert_status(pf.check_jdk, pf.Status.PASS)

    def test_android_sdk_is_optional_but_needs_required_components(self):
        self.assert_status(pf.check_android_sdk, pf.Status.WARN, "not set")
        self.probe.environment["ANDROID_HOME"] = "/opt/sdk"
        self.probe.paths.add("/opt/sdk/platforms/android-34/android.jar")
        self.assert_status(pf.check_android_sdk, pf.Status.WARN, "Build-Tools 34.0.0")
        self.probe.paths.add("/opt/sdk/build-tools/34.0.0/aapt2")
        self.assert_status(pf.check_android_sdk, pf.Status.PASS)

    def test_cli_json_and_failure_exit_code(self):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(pf.main(["--json"], self.probe), 1)
        results = json.loads(output.getvalue())
        self.assertEqual(len(results), 13)
        self.assertEqual(results[0], {
            "name": "Desktop / compositor", "status": "FAIL",
            "detail": "Wayland session not detected (unset).",
            "hint": "Log in to a GNOME Shell session on Wayland.",
        })

    def populate_required_host(self):
        self.probe.environment.update(XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP="GNOME")
        self.probe.tools.update(("adb", "gcc", "gdbus", "make", "pkg-config", "pw-cli", "vainfo"))
        self.probe.commands[MUTTER_OWNER] = (0, "(true,)\n")
        self.probe.commands["pw-cli", "info", "0"] = (0, "Core")
        node = "/dev/dri/renderD128"
        self.probe.nodes = [node]
        self.probe.commands["vainfo", "--display", "drm", "--device", node] = (
            0, " VAProfileH264Main : VAEntrypointEncSlice\n",
        )
        self.probe.commands["adb", "devices", "-l"] = (0, "List of devices attached\n\n")
        for lib in pf.BUILD_LIBRARIES:
            self.probe.commands["pkg-config", "--exists", lib] = (0, "")
        self.probe.libraries.update(pf.X11_LIBRARIES)
        self.probe.modules.update({name: Mock() for name in ("gi", "gi.repository.GLib", "gi.repository.Gio")})

    def test_cli_json_returns_zero_when_every_check_passes(self):
        self.populate_required_host()
        self.probe.environment.update(DISPLAY=":0", ANDROID_HOME="/opt/sdk")
        self.probe.displays[":0"] = pf.XDisplay.READY
        self.probe.commands["adb", "devices", "-l"] = (0, "List of devices attached\nserial    device usb:1-4\n")
        self.probe.modules["gi.repository.Gtk"] = Mock()
        self.probe.paths.update(("/dev/uinput", "/opt/sdk/platforms/android-34/android.jar",
                                 "/opt/sdk/build-tools/34.0.0/aapt2"))
        self.probe.readable.add("/dev/uinput")
        self.probe.writable.add("/dev/uinput")
        self.probe.tools.add("javac")
        self.probe.commands["/usr/bin/javac", "-version"] = (0, "javac 17\n")
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(pf.main(["--json"], self.probe), 0)
        statuses = [item["status"] for item in json.loads(output.getvalue())]
        self.assertEqual(statuses, ["PASS"] * 13)

    def test_hardware_json_reports_independent_encoder_capabilities_and_status_only_dependencies(self):
        self.populate_required_host()
        node = "/dev/dri/renderD128"
        vainfo = ("vainfo", "--display", "drm", "--device", node)
        self.probe.commands[vainfo] = (0, "VAProfileH264Main : VAEntrypointEncSlice\n"
                                         "VAProfileHEVCMain : VAEntrypointEncSliceLP\n")

        def capabilities():
            output = StringIO()
            with redirect_stdout(output):
                pf.main(["--hardware-json"], self.probe)
            return json.loads(output.getvalue())["capabilities"]

        first = capabilities()
        self.assertTrue(first["vaapi_h264"])
        self.assertTrue(first["vaapi_hevc"])
        self.assertFalse(first["x264"])
        self.assertTrue(first["pipewire"])
        self.assertTrue(first["host_build"])
        self.assertFalse(first["uinput"])
        self.probe.encoders.add("libx264")
        self.probe.commands[vainfo] = (0, "VAProfileH264Main : VAEntrypointEncSlice\n")
        self.probe.commands["adb", "devices", "-l"] = (0, "serial device usb:3-7 transport_id:88\n")
        self.assertEqual(capabilities(), {**first, "vaapi_hevc": False, "x264": True})

    def test_cli_human_report_and_warnings_do_not_fail(self):
        self.populate_required_host()
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(pf.main([], self.probe), 0)
        self.assertIn("[PASS] Desktop / compositor", output.getvalue())
        self.assertIn("[WARN] ADB / tablet", output.getvalue())
        self.assertIn("Hint: Plug in the tablet", output.getvalue())
        self.assertIn("Summary: 7 passed, 6 warnings, 0 failed.", output.getvalue())

    def test_system_probe_preserves_command_failures_without_raising(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("test", 5)):
            with self.subTest(error=type(error)), patch.object(subprocess, "run", side_effect=error):
                self.assertNotEqual(pf.SystemProbe().run_cmd("test").returncode, 0)
