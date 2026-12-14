import json
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from host import preflight as pf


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
        self.assert_status(pf.check_desktop, pf.Status.PASS, "GNOME")
        self.probe.environment["XDG_CURRENT_DESKTOP"] = "KDE"
        self.assert_status(pf.check_desktop, pf.Status.WARN, "requires GNOME")
        self.probe.environment["DESKTOP_SESSION"] = "gnome-wayland"
        self.assert_status(pf.check_desktop, pf.Status.PASS)

    def test_xwayland_can_be_detected_by_display_or_binary(self):
        self.assert_status(pf.check_xwayland, pf.Status.WARN)
        self.probe.environment["DISPLAY"] = ":0"
        self.assert_status(pf.check_xwayland, pf.Status.PASS)
        self.probe.environment.clear()
        self.probe.tools.add("Xwayland")
        self.assert_status(pf.check_xwayland, pf.Status.PASS)

    def test_pipewire_client_answer(self):
        self.probe.tools.add("pw-cli")
        self.assert_status(pf.check_pipewire, pf.Status.FAIL)
        self.probe.commands["pw-cli", "info", "0"] = (0, "Core")
        self.assert_status(pf.check_pipewire, pf.Status.PASS, "responded")

    def test_pipewire_without_pw_cli(self):
        self.probe.environment["XDG_RUNTIME_DIR"] = "/run/user/1000"
        self.probe.tools.add("systemctl")
        self.assert_status(pf.check_pipewire, pf.Status.FAIL)
        self.probe.commands["systemctl", "--user", "is-active", "pipewire"] = (0, "active")
        self.assert_status(pf.check_pipewire, pf.Status.PASS, "service")
        self.probe.commands.clear()
        self.probe.sockets.add(Path("/run/user/1000/pipewire-0"))
        self.assert_status(pf.check_pipewire, pf.Status.PASS, "socket")

    def test_secondary_vaapi_encoders_warn_when_default_is_unavailable(self):
        first, second = "/dev/dri/renderD128", "/dev/dri/renderD129"
        self.probe.nodes = [first, second]
        self.probe.tools.add("vainfo")
        self.probe.commands["vainfo", "--display", "drm", "--device", first] = (1, "permission denied")
        self.probe.commands["vainfo", "--display", "drm", "--device", second] = (
            0, "    VAProfileH264Main : VAEntrypointEncSlice\n"
               "    VAProfileHEVCMain : VAEntrypointEncSliceLP\n",
        )
        result = self.assert_status(pf.check_encoder, pf.Status.WARN, f"H.264 and HEVC encode on {second}")
        self.assertIn(f"tdcap uses {first}", result.hint)

    def test_default_vaapi_encoder_passes_even_if_listed_after_secondary(self):
        first, second = "/dev/dri/renderD128", "/dev/dri/renderD129"
        self.probe.nodes = [second, first]
        self.probe.tools.add("vainfo")
        for node in self.probe.nodes:
            self.probe.commands["vainfo", "--display", "drm", "--device", node] = (
                0, "    VAProfileH264Main : VAEntrypointEncSlice\n"
            )
        self.assert_status(pf.check_encoder, pf.Status.PASS, f"H.264 encode on {first}")

    def test_hevc_only_points_out_the_daemon_default(self):
        node = "/dev/dri/renderD128"
        self.probe.nodes = [node]
        self.probe.tools.add("vainfo")
        self.probe.commands["vainfo", "--display", "drm", "--device", node] = (
            0, "    VAProfileH264Main : VAEntrypointVLD\n"
               "    VAProfileHEVCMain : VAEntrypointEncSliceLP\n",
        )
        result = self.assert_status(pf.check_encoder, pf.Status.PASS, "VAAPI HEVC encode")
        self.assertIn("--codec hevc", result.hint)

    def test_software_encoders_with_no_render_nodes_or_no_vainfo(self):
        self.probe.tools.add("ffmpeg")
        self.probe.commands["ffmpeg", "-hide_banner", "-encoders"] = (
            0, " V....D libx264              libx264 H.264 / AVC\n"
               " V....D libx265              libx265 H.265 / HEVC\n",
        )
        result = self.assert_status(pf.check_encoder, pf.Status.WARN, "No DRM render nodes")
        self.assertIn("libx264, libx265", result.detail)
        self.assertIn("60 fps", result.hint)
        self.probe.nodes = ["/dev/dri/renderD128"]
        self.assert_status(pf.check_encoder, pf.Status.WARN, "vainfo not found")

    def test_decoder_only_vaapi_and_unrelated_software_encoders_fail(self):
        node = "/dev/dri/renderD128"
        self.probe.nodes = [node]
        self.probe.tools.update(("vainfo", "ffmpeg"))
        self.probe.commands["vainfo", "--display", "drm", "--device", node] = (
            0, "    VAProfileH264Main : VAEntrypointVLD\n"
               "    VAProfileAV1Profile0 : VAEntrypointEncSlice\n"
               "    VAProfileHEVCMain : VAEntrypointEncSliceLP_unrecognized\n",
        )
        cmd = ("ffmpeg", "-hide_banner", "-encoders")
        self.probe.commands[cmd] = (0, " V....D libx264rgb  description mentions libx264\n")
        self.assert_status(pf.check_encoder, pf.Status.FAIL, "No VAAPI")
        self.probe.commands[cmd] = (1, " V....D libx264  invalid command output\n")
        self.assert_status(pf.check_encoder, pf.Status.FAIL)

    def test_adb_missing_disconnected_unauthorized_and_authorized(self):
        self.assert_status(pf.check_adb, pf.Status.FAIL, "not found")
        self.probe.tools.add("adb")
        self.assert_status(pf.check_adb, pf.Status.WARN, "adb devices failed")
        cmd = ("adb", "devices")
        header = "List of devices attached\n"
        self.probe.commands[cmd] = (0, header + "\n")
        self.assert_status(pf.check_adb, pf.Status.WARN, "no authorized device")
        self.probe.commands[cmd] = (0, header + "serial1\toffline\n")
        self.assert_status(pf.check_adb, pf.Status.WARN, "no authorized device")
        self.probe.commands[cmd] = (0, header + "serial1\tunauthorized\n")
        self.assert_status(pf.check_adb, pf.Status.WARN, "unauthorized")
        self.probe.commands[cmd] = (0, header + "serial1\tunauthorized\nserial2\tdevice\n")
        result = self.assert_status(pf.check_adb, pf.Status.PASS, "connected")
        self.assertNotIn("serial2", result.detail)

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

    def test_cli_human_report_and_warnings_do_not_fail(self):
        self.probe.environment.update(XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP="GNOME")
        self.probe.tools.update(("adb", "gcc", "make", "pkg-config", "pw-cli", "vainfo"))
        self.probe.commands["pw-cli", "info", "0"] = (0, "Core")
        node = "/dev/dri/renderD128"
        self.probe.nodes = [node]
        self.probe.commands["vainfo", "--display", "drm", "--device", node] = (
            0, " VAProfileH264Main : VAEntrypointEncSlice\n",
        )
        self.probe.commands["adb", "devices"] = (0, "List of devices attached\n\n")
        for lib in pf.BUILD_LIBRARIES:
            self.probe.commands["pkg-config", "--exists", lib] = (0, "")
        self.probe.libraries.update(pf.X11_LIBRARIES)
        self.probe.modules.update({name: Mock() for name in ("gi", "gi.repository.GLib", "gi.repository.Gio")})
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
