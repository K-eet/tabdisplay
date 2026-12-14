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


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str
    hint: str = ""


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
USB_DEBUGGING = "Plug in the tablet, enable USB debugging, and accept the authorization prompt."


def check_desktop(probe: SystemProbe) -> CheckResult:
    name = "Desktop / compositor"
    hint = "Log in to a GNOME Shell session on Wayland."
    session = (probe.env("XDG_SESSION_TYPE") or "").lower()
    if session != "wayland":
        return CheckResult(name, Status.FAIL, f"Wayland session not detected ({session or 'unset'}).", hint)
    desktop = ":".join(probe.env(key) or "" for key in ("XDG_CURRENT_DESKTOP", "DESKTOP_SESSION"))
    if "gnome" in re.split(r"[^a-z0-9]+", desktop.lower()):
        return CheckResult(name, Status.PASS, "GNOME on Wayland detected.")
    return CheckResult(name, Status.WARN, "Wayland detected, but tabdisplay requires GNOME Shell.", hint)


def check_xwayland(probe: SystemProbe) -> CheckResult:
    name = "Xwayland"
    if probe.env("DISPLAY") or probe.which("Xwayland"):
        return CheckResult(name, Status.PASS, "DISPLAY or the Xwayland binary is available.")
    return CheckResult(name, Status.WARN, "No DISPLAY or Xwayland binary found.",
                       "Enable Xwayland for cursor scrubbing.")


def check_pipewire(probe: SystemProbe) -> CheckResult:
    name = "PipeWire"
    if probe.which("pw-cli"):
        if probe.run_cmd("pw-cli", "info", "0").returncode == 0:
            return CheckResult(name, Status.PASS, "PipeWire responded to pw-cli.")
    else:
        runtime = probe.env("XDG_RUNTIME_DIR")
        if runtime and probe.socket_reachable(Path(runtime) / "pipewire-0"):
            return CheckResult(name, Status.PASS, "The PipeWire session socket is reachable.")
        if (probe.which("systemctl")
                and probe.run_cmd("systemctl", "--user", "is-active", "pipewire").returncode == 0):
            return CheckResult(name, Status.PASS, "The PipeWire user service is active.")
    return CheckResult(name, Status.FAIL, "Could not reach PipeWire in this session.",
                       "Install and start PipeWire in the desktop session, then rerun preflight.")


def vaapi_codecs(output: str) -> list[str]:
    profiles = re.findall(
        r"^\s*VAProfile(H264|HEVC)\w*\s*:\s*VAEntrypointEncSlice(?:LP)?\s*$",
        output, re.MULTILINE,
    )
    return [label for profile, label in (("H264", "H.264"), ("HEVC", "HEVC")) if profile in profiles]


def check_encoder(probe: SystemProbe) -> CheckResult:
    name = "Video encoder"
    nodes = probe.glob(RENDER_NODES)
    if not nodes:
        unavailable = "No DRM render nodes found."
    elif not probe.which("vainfo"):
        unavailable = "vainfo not found; VAAPI encode unverified."
    else:
        unavailable = "No VAAPI H.264 or HEVC encode support detected on the render nodes."
        for node in sorted(nodes, key=lambda node: node != DEFAULT_RENDER_NODE):
            info = probe.run_cmd("vainfo", "--display", "drm", "--device", node)
            codecs = vaapi_codecs(info.stdout) if info.returncode == 0 else []
            if codecs:
                detail = f"VAAPI {' and '.join(codecs)} encode on {node}."
                if node != DEFAULT_RENDER_NODE:
                    return CheckResult(name, Status.WARN, detail,
                                       f"tdcap uses {DEFAULT_RENDER_NODE}, where encode support was not detected.")
                hint = "The daemon defaults to H.264; select --codec hevc for HEVC." if "H.264" not in codecs else ""
                return CheckResult(name, Status.PASS, detail, hint)
    if probe.which("ffmpeg"):
        result = probe.run_cmd("ffmpeg", "-hide_banner", "-encoders")
        if result.returncode == 0:
            encoders = re.findall(r"^\s*V\S{5}\s+(libx26[45])\s", result.stdout, re.MULTILINE)
            if encoders:
                return CheckResult(name, Status.WARN, f"{unavailable} FFmpeg lists {', '.join(encoders)}.",
                                   "VAAPI is recommended for 60 fps. Software encoding needs a compatible tdcap build.")
    return CheckResult(name, Status.FAIL, f"{unavailable} No FFmpeg libx264 or libx265 encoder detected.",
                       "Install vainfo and a VAAPI driver with encode support, or FFmpeg with a software encoder.")


def check_adb(probe: SystemProbe) -> CheckResult:
    name = "ADB / tablet"
    if not probe.which("adb"):
        return CheckResult(name, Status.FAIL, "adb not found in PATH.", "sudo apt-get install -y adb")
    devices = probe.run_cmd("adb", "devices")
    if devices.returncode != 0:
        return CheckResult(name, Status.WARN, "adb installed, but adb devices failed.",
                           "Run adb devices to diagnose the connection. " + USB_DEBUGGING)
    states = [fields[1] for line in devices.stdout.splitlines()
              if len(fields := line.split()) >= 2 and not line.startswith(("List of devices", "*"))]
    if "device" in states:
        return CheckResult(name, Status.PASS, "adb is installed and an authorized device is connected.")
    if "unauthorized" in states:
        return CheckResult(name, Status.WARN, "adb sees an unauthorized device.", USB_DEBUGGING)
    return CheckResult(name, Status.WARN, "adb is installed; no authorized device is connected.", USB_DEBUGGING)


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


def main(argv: list[str] | None = None, probe: SystemProbe | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Output a JSON array of check results.")
    args = parser.parse_args(argv)
    results = run_checks(probe if probe is not None else SystemProbe())
    if args.json:
        print(json.dumps([asdict(result) for result in results], indent=2))
    else:
        print_report(results)
    return int(any(result.status == Status.FAIL for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
