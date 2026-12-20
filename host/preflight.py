#!/usr/bin/env python3
"""Report tabdisplay host prerequisites without installing anything."""
import argparse
import ctypes
import importlib
import json
import os
import re
import shutil
import socket
import subprocess
from dataclasses import asdict, dataclass
from enum import Enum
from glob import glob
from pathlib import Path


class Status(str, Enum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"


class XDisplay(Enum):
    UNREACHABLE = "Could not open DISPLAY."
    NOT_XWAYLAND = "The X server does not advertise the XWAYLAND extension."
    NO_XFIXES = "The Xwayland display does not advertise XFixes."
    READY = "Opened the Xwayland display and confirmed XFixes."


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str
    hint: str = ""
    capabilities: dict[str, bool] | None = None


class SystemProbe:
    env = staticmethod(os.environ.get)
    which = staticmethod(shutil.which)
    path_exists = staticmethod(os.path.exists)
    import_module = staticmethod(importlib.import_module)

    @staticmethod
    def run_cmd(*args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(args, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True,
                                  errors="replace", timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return subprocess.CompletedProcess(args, 1, str(exc))

    @staticmethod
    def glob(pattern: str) -> list[str]:
        return sorted(glob(pattern))

    @staticmethod
    def path_readable(path: str) -> bool:
        return os.access(path, os.R_OK)

    @staticmethod
    def path_writable(path: str) -> bool:
        return os.access(path, os.W_OK)

    @staticmethod
    def library_available(name: str) -> bool:
        try:
            ctypes.CDLL(name)
        except OSError:
            return False
        return True

    @staticmethod
    def socket_reachable(path: Path) -> bool:
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                client.connect(str(path))
        except OSError:
            return False
        return True

    @staticmethod
    def x_display(display: str) -> XDisplay:
        try:
            x11 = ctypes.CDLL("libX11.so.6")
        except OSError:
            return XDisplay.UNREACHABLE
        x11.XOpenDisplay.argtypes = (ctypes.c_char_p,)
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = (ctypes.c_void_p,)
        int_pointer = ctypes.POINTER(ctypes.c_int)
        x11.XQueryExtension.argtypes = (ctypes.c_void_p, ctypes.c_char_p, int_pointer, int_pointer, int_pointer)
        connection = x11.XOpenDisplay(os.fsencode(display))
        if not connection:
            return XDisplay.UNREACHABLE
        try:
            outputs = [ctypes.byref(ctypes.c_int()) for _ in range(3)]
            if not x11.XQueryExtension(connection, b"XWAYLAND", *outputs):
                return XDisplay.NOT_XWAYLAND
            if not x11.XQueryExtension(connection, b"XFIXES", *outputs):
                return XDisplay.NO_XFIXES
            return XDisplay.READY
        finally:
            x11.XCloseDisplay(connection)

    def avcodec_has_encoder(self, name: str) -> bool:
        libdir = self.run_cmd("pkg-config", "--variable=libdir", "libavcodec")
        path = Path(libdir.stdout.strip())
        if libdir.returncode or not path.is_absolute():
            return False
        try:
            lookup = ctypes.CDLL(str(path / "libavcodec.so")).avcodec_find_encoder_by_name
        except (OSError, AttributeError):
            return False
        lookup.argtypes = (ctypes.c_char_p,)
        lookup.restype = ctypes.c_void_p
        return bool(lookup(name.encode("ascii")))


APT_INSTALL = (
    "sudo apt-get install -y build-essential pkg-config adb python3-gi "
    "gir1.2-glib-2.0 libpipewire-0.3-dev libavcodec-dev libavfilter-dev "
    "libavutil-dev libdrm-dev libx11-6 libxfixes3"
)
BUILD_TOOLS = ("gcc", "make", "pkg-config")
BUILD_LIBRARIES = ("libpipewire-0.3", "libavcodec", "libavfilter", "libavutil", "libdrm")
X11_LIBRARIES = ("libX11.so.6", "libXfixes.so.3")
RENDER_NODES = "/dev/dri/renderD*"
DEFAULT_RENDER_NODE = "/dev/dri/renderD128"
MUTTER_SCREENCAST = "org.gnome.Mutter.ScreenCast"
USB_DEBUGGING = "Plug in the tablet, enable USB debugging, and accept the authorization prompt."


def check_desktop(probe: SystemProbe) -> CheckResult:
    name = "Desktop / compositor"
    hint = "Log in to a GNOME Shell session on Wayland."
    session = (probe.env("XDG_SESSION_TYPE") or "").lower()
    if session != "wayland":
        return CheckResult(name, Status.FAIL, f"Wayland session not detected ({session or 'unset'}).", hint)
    desktop = ":".join(probe.env(key) or "" for key in ("XDG_CURRENT_DESKTOP", "DESKTOP_SESSION"))
    if not probe.which("gdbus"):
        return CheckResult(name, Status.WARN, "Wayland session hints are unverified; gdbus is not available.",
                           "Install libglib2.0-bin to check for Mutter ScreenCast on the session bus.")
    result = probe.run_cmd("gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
                           "--object-path", "/org/freedesktop/DBus",
                           "--method", "org.freedesktop.DBus.NameHasOwner", MUTTER_SCREENCAST)
    if result.returncode == 0 and result.stdout.strip() == "(true,)":
        return CheckResult(name, Status.PASS, "Wayland session with a Mutter ScreenCast owner on the session bus.")
    status = Status.FAIL if "gnome" in re.split(r"[^a-z0-9]+", desktop.lower()) else Status.WARN
    detail = ("Wayland desktop hints are unverified; found no Mutter ScreenCast owner on the session bus."
              if result.returncode == 0 else
              "Wayland desktop hints are unverified; could not query the session bus for Mutter ScreenCast.")
    return CheckResult(name, status, detail, hint)


def check_xwayland(probe: SystemProbe) -> CheckResult:
    name = "Xwayland"
    hint = "Cursor scrubbing requires a reachable Xwayland session with XFixes."
    display = probe.env("DISPLAY")
    if not display:
        return CheckResult(name, Status.WARN, "DISPLAY is unset; Xwayland was not verified.", hint)
    observed = probe.x_display(display)
    if observed is XDisplay.READY and probe.library_available("libXfixes.so.3"):
        return CheckResult(name, Status.PASS, observed.value)
    detail = observed.value if observed is not XDisplay.READY else "The XFixes client library is unavailable."
    return CheckResult(name, Status.WARN, detail, hint)


def check_pipewire(probe: SystemProbe) -> CheckResult:
    name = "PipeWire"
    service = (probe.run_cmd("systemctl", "--user", "is-active", "pipewire")
               if probe.which("systemctl") else None)
    state = service.stdout.strip() if service else ""
    known_states = {"active", "inactive", "failed", "activating", "deactivating", "reloading", "maintenance"}
    service_detail = f"User service state: {state if state in known_states else 'unverified'}."
    has_client = probe.which("pw-cli")
    if has_client and probe.run_cmd("pw-cli", "info", "0").returncode == 0:
        return CheckResult(name, Status.PASS, f"PipeWire responded to pw-cli. {service_detail}",
                           capabilities={"pipewire": True, "pipewire_cli": True})
    detail = "pw-cli could not reach the PipeWire session." if has_client else "pw-cli not found; protocol unverified."
    runtime = probe.env("XDG_RUNTIME_DIR")
    reachable_socket = not has_client and runtime and probe.socket_reachable(Path(runtime) / "pipewire-0")
    if reachable_socket:
        detail += " The session socket is reachable."
    status = Status.WARN if state == "active" or reachable_socket else Status.FAIL
    return CheckResult(name, status, f"{detail} {service_detail}",
                       "Run pw-cli info 0 in the desktop session to verify the connection.",
                       {"pipewire": bool(reachable_socket), "pipewire_cli": False})


def vaapi_codecs(output: str) -> list[str]:
    profiles = re.findall(
        r"^\s*VAProfile(H264|HEVC)\w*\s*:\s*VAEntrypointEncSlice(?:LP)?\s*$",
        output, re.MULTILINE,
    )
    return [label for profile, label in (("H264", "H.264"), ("HEVC", "HEVC")) if profile in profiles]


def check_encoder(probe: SystemProbe) -> CheckResult:
    name = "Video encoder"
    software = probe.avcodec_has_encoder("libx264")
    capabilities = {"vaapi_h264": False, "vaapi_hevc": False, "x264": software}
    nodes = probe.glob(RENDER_NODES)
    if not nodes:
        unavailable = "No DRM render nodes found."
    elif not probe.which("vainfo"):
        unavailable = "vainfo not found; VAAPI encode unverified."
    else:
        unavailable = f"No VAAPI H.264 or HEVC encode advertised on {DEFAULT_RENDER_NODE}."
        for node in sorted(nodes, key=lambda node: node != DEFAULT_RENDER_NODE):
            info = probe.run_cmd("vainfo", "--display", "drm", "--device", node)
            codecs = vaapi_codecs(info.stdout) if info.returncode == 0 else []
            if codecs:
                detail = f"VAAPI {' and '.join(codecs)} encode advertised by vainfo on {node} (live encode not run)."
                if node != DEFAULT_RENDER_NODE:
                    unavailable = f"{detail} tdcap uses {DEFAULT_RENDER_NODE}."
                    break
                capabilities.update(vaapi_h264="H.264" in codecs, vaapi_hevc="HEVC" in codecs)
                if "H.264" in codecs:
                    return CheckResult(name, Status.PASS, detail, capabilities=capabilities)
                fallback = ("tdcap can fall back to libx264 for H.264." if software
                            else "Default H.264 needs VAAPI H.264 or libavcodec with libx264.")
                return CheckResult(name, Status.WARN, detail, f"Select --codec hevc for HEVC. {fallback}", capabilities)
    if software:
        return CheckResult(name, Status.WARN, f"{unavailable} libavcodec provides libx264.",
                           "tdcap can fall back to H.264 software encoding with higher CPU use. "
                           "HEVC needs VAAPI, which is also recommended for 60 fps.", capabilities)
    return CheckResult(name, Status.FAIL, f"{unavailable} libx264 was not found in tdcap's libavcodec.",
                       "Install vainfo and a VAAPI encode driver, or libavcodec with libx264 for H.264.", capabilities)


def adb_device_rows(output):
    return {fields[0]: fields[1:] for line in output.splitlines()
            if not line.startswith(("List of devices", "*")) and len(fields := line.split()) >= 2}


def authorized_usb_device(row):
    state, *transport = row
    return state == "device" and any(field.startswith("usb:") and len(field) > 4 for field in transport)


def check_adb(probe: SystemProbe) -> CheckResult:
    name = "ADB / tablet"
    if not probe.which("adb"):
        return CheckResult(name, Status.FAIL, "adb not found in PATH.", "sudo apt-get install -y adb")
    devices = probe.run_cmd("adb", "devices", "-l")
    if devices.returncode != 0:
        return CheckResult(name, Status.WARN, "adb installed, but adb devices failed.",
                           "Run adb devices -l to diagnose the connection. " + USB_DEBUGGING)
    rows = adb_device_rows(devices.stdout)
    selected = probe.env("ADB_SERIAL")
    if selected and rows.get(selected, [""])[0] != "device":
        return CheckResult(name, Status.WARN, "ADB_SERIAL does not select an authorized device.",
                           "Set ADB_SERIAL to an authorized USB serial from adb devices -l, or unset it. " + USB_DEBUGGING)
    if not selected and len(rows) > 1:
        return CheckResult(name, Status.WARN, "adb sees multiple devices.",
                           "Set ADB_SERIAL to the tablet's authorized USB serial before running ./install.sh.")
    row = rows[selected] if selected else next(iter(rows.values()), [""])
    state = row[0]
    if state != "device":
        detail = ("adb sees an unauthorized device." if state == "unauthorized"
                  else "adb is installed; no authorized device is connected.")
        return CheckResult(name, Status.WARN, detail, USB_DEBUGGING)
    if not authorized_usb_device(row):
        return CheckResult(name, Status.WARN, "ADB authorization is present, but no USB transport was reported.",
                           "Connect the tablet by USB; install.sh and tabdisplay.service need its USB serial.")
    detail = ("ADB_SERIAL selects an authorized device over USB." if selected
              else "adb is installed and an authorized device is connected over USB.")
    return CheckResult(name, Status.PASS, detail)


def check_build_tools(probe: SystemProbe) -> CheckResult:
    name = "Host build tools"
    missing = [tool for tool in BUILD_TOOLS if not probe.which(tool)]
    if missing:
        return CheckResult(name, Status.FAIL, f"Not found in PATH: {', '.join(missing)}.", APT_INSTALL)
    return CheckResult(name, Status.PASS, "gcc, make and pkg-config are available.")


def check_build_libraries(probe: SystemProbe) -> CheckResult:
    name = "Host build libraries"
    if not probe.which("pkg-config"):
        return CheckResult(name, Status.FAIL, "Cannot check build libraries without pkg-config.", APT_INSTALL)
    missing = [lib for lib in BUILD_LIBRARIES if probe.run_cmd("pkg-config", "--exists", lib).returncode]
    if missing:
        return CheckResult(name, Status.FAIL, f"Not found by pkg-config: {', '.join(missing)}.", APT_INSTALL)
    return CheckResult(name, Status.PASS, "PipeWire, FFmpeg and DRM development libraries are available.")


def check_x11_libraries(probe: SystemProbe) -> CheckResult:
    name = "X11 runtime libraries"
    missing = [lib for lib in X11_LIBRARIES if not probe.library_available(lib)]
    if missing:
        return CheckResult(name, Status.FAIL, f"Could not load: {', '.join(missing)}.", APT_INSTALL)
    return CheckResult(name, Status.PASS, "X11 and Xfixes runtime libraries are available.")


def check_python_gi(probe: SystemProbe) -> CheckResult:
    name = "Python GI"
    try:
        for module in ("gi", "gi.repository.GLib", "gi.repository.Gio"):
            probe.import_module(module)
    except (ImportError, ValueError):
        return CheckResult(name, Status.FAIL, f"Cannot import {module}.",
                           "Install python3-gi and gir1.2-glib-2.0; rerun with /usr/bin/python3.")
    return CheckResult(name, Status.PASS, "PyGObject, GLib and Gio are available.")


def check_gtk(probe: SystemProbe) -> CheckResult:
    name = "GTK 4 (optional)"
    try:
        probe.import_module("gi").require_version("Gtk", "4.0")
        probe.import_module("gi.repository.Gtk")
    except (ImportError, ValueError):
        return CheckResult(name, Status.WARN, "GTK 4 is not available to Python.",
                           "Install gir1.2-gtk-4.0 if you plan to run the GTK bench tools.")
    return CheckResult(name, Status.PASS, "GTK 4 is available to Python.")


def check_uinput(probe: SystemProbe) -> CheckResult:
    name = "Touch / pen input"
    path = "/dev/uinput"
    if not probe.path_exists(path):
        return CheckResult(name, Status.WARN, f"{path} is missing.",
                           "Enable the kernel uinput module for touch and pen support.")
    if not (probe.path_readable(path) and probe.path_writable(path)):
        return CheckResult(name, Status.WARN, f"{path} is not readable and writable by this user.",
                           "./install.sh installs a udev uaccess rule.")
    return CheckResult(name, Status.PASS, f"{path} is readable and writable.")


def check_jdk(probe: SystemProbe) -> CheckResult:
    name = "JDK 17 (optional)"
    home = probe.env("JAVA_HOME")
    javac = str(Path(home) / "bin/javac") if home else probe.which("javac")
    if javac:
        version = probe.run_cmd(javac, "-version")
        if version.returncode == 0 and re.search(r"^javac 17(?:[.\s]|$)", version.stdout):
            return CheckResult(name, Status.PASS, "JDK 17 is available.",
                               "" if home else "Set JAVA_HOME to this JDK when building the APK.")
    return CheckResult(name, Status.WARN, "JDK 17 not detected in JAVA_HOME or on PATH.",
                       "Install JDK 17 and set JAVA_HOME only if building the APK from source.")


def check_android_sdk(probe: SystemProbe) -> CheckResult:
    name = "Android SDK (optional)"
    hint = "Set ANDROID_HOME and install Platform 34 and Build-Tools 34.0.0 only if building the APK."
    home = probe.env("ANDROID_HOME")
    if not home:
        return CheckResult(name, Status.WARN, "ANDROID_HOME is not set.", hint)
    sdk = Path(home)
    components = {"Platform 34": "platforms/android-34/android.jar",
                  "Build-Tools 34.0.0": "build-tools/34.0.0/aapt2"}
    missing = [label for label, path in components.items() if not probe.path_exists(str(sdk / path))]
    if missing:
        return CheckResult(name, Status.WARN, f"Missing from ANDROID_HOME: {', '.join(missing)}.", hint)
    return CheckResult(name, Status.PASS, "Android SDK Platform 34 and Build-Tools 34.0.0 are available.")


def run_checks(probe: SystemProbe) -> list[CheckResult]:
    checks = (check_desktop, check_xwayland, check_pipewire, check_encoder, check_adb,
              check_build_tools, check_build_libraries, check_x11_libraries,
              check_python_gi, check_gtk, check_uinput, check_jdk, check_android_sdk)
    return [check(probe) for check in checks]


def print_report(results: list[CheckResult]) -> None:
    width = max(len(result.name) for result in results)
    for result in results:
        print(f"[{result.status.value}] {result.name:<{width}}  {result.detail}")
        if result.hint:
            print(f"       Hint: {result.hint}")
    passed, warnings, failed = (sum(result.status == status for result in results)
                                for status in (Status.PASS, Status.WARN, Status.FAIL))
    print(f"\nSummary: {passed} passed, {warnings} warnings, {failed} failed.")


CAPABILITY_CHECKS = {
    "desktop_wayland": ("Desktop / compositor",),
    "python_gi": ("Python GI",),
    "xwayland": ("Xwayland", "X11 runtime libraries"),
    "gtk4": ("GTK 4 (optional)",),
    "uinput": ("Touch / pen input",),
    "host_build": ("Host build tools", "Host build libraries"),
    "android_build": ("JDK 17 (optional)", "Android SDK (optional)"),
}
CAPABILITY_KEYS = (*CAPABILITY_CHECKS, "pipewire", "pipewire_cli", "vaapi_h264", "vaapi_hevc", "x264")


def hardware_capabilities(results):
    statuses = {result.name: result.status for result in results}
    capabilities = {key: all(statuses.get(name) == Status.PASS for name in names)
                    for key, names in CAPABILITY_CHECKS.items()}
    for result in results:
        if result.capabilities:
            capabilities.update(result.capabilities)
    return capabilities


def main(argv: list[str] | None = None, probe: SystemProbe | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    formats = parser.add_mutually_exclusive_group()
    formats.add_argument("--json", action="store_true", help="Output a JSON array of check results.")
    formats.add_argument("--hardware-json", action="store_true", help="Output check results and stable hardware capabilities.")
    args = parser.parse_args(argv)
    results = run_checks(probe if probe is not None else SystemProbe())
    if args.json or args.hardware_json:
        checks = [{key: value for key, value in asdict(result).items() if key != "capabilities"} for result in results]
        print(json.dumps({"checks": checks, "capabilities": hardware_capabilities(results)}
                         if args.hardware_json else checks, indent=2))
    else:
        print_report(results)
    return int(any(result.status == Status.FAIL for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
