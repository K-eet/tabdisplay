# tabdisplay

Use an Android tablet as a second monitor for a GNOME/Wayland desktop, over USB.

```
mutter virtual monitor ──PipeWire──► host/tdcap ──pipe──► host/tabdisplayd.py
                                                                           │
tablet: MediaCodec + pointer overlay ◄── DisplayActivity ◄── adb reverse ◄── TCP :7070
```

Plug the tablet in: a monitor appears in Settings → Displays and the tablet
shows it. Unplug: the monitor goes away and its windows return to the laptop.

Touching the tablet works as a touchscreen (multitouch gestures included) and
the stylus as a pen tablet: pressure, tilt, hover, side button, eraser. The
Android app suppresses finger events while it sees the pen in range.

| Piece | What it does |
|---|---|
| `host/tabdisplayd.py` | Daemon: adb link, virtual monitor lifecycle, layout, stream relay, stats |
| `host/tdcap.c` | PipeWire screencast → VAAPI (zero-copy capture) or x264 (CPU); paces frames to 60 Hz by default |
| `host/inputdev.py` | Virtual touchscreen and pen (uinput) fed by the tablet's touch and stylus |
| `host/scrub.py` | Uses an Xwayland repaint to mitigate stale pointer images |
| `android/` | Receiver app (`DisplayActivity`, `Wire`) |
| `install.sh` | Builds everything, installs the udev rule and systemd user service |
| `bench/` | Load generator, fake client, and capture probes |
| `tests/test_host.py` | Host tests (no tablet, no compositor needed) |
| [Architecture](docs/architecture.md) | Design tradeoffs, measurements, and what was verified |

## Requirements

GNOME Shell 46 on Wayland, PipeWire, Xwayland, and either VAAPI encoding
support or a build of FFmpeg's libavcodec with libx264 enabled (as in Ubuntu's
packages). HEVC still requires VAAPI.

```sh
sudo apt-get install -y build-essential pkg-config adb python3-gi gir1.2-glib-2.0 \
    libpipewire-0.3-dev libavcodec-dev libavfilter-dev libavutil-dev libdrm-dev \
    libx11-6 libxfixes3
```

The Python commands below use `/usr/bin/python3` so they can load the
distro's PyGObject packages.
The GTK bench tools also need `gir1.2-gtk-4.0`.

Android app: JDK 17 and Android SDK Platform 34 and Build-Tools 34.0.0.
Set `JAVA_HOME` to the JDK and `ANDROID_HOME` to the SDK.
Tablet: USB debugging on, this computer authorised.

### Preflight check

Before installing, report `PASS`, `WARN`, or `FAIL` for the desktop/compositor, PipeWire, VAAPI/software encoder, `adb`, and required packages. Add `--json` for machine-readable output.

```sh
/usr/bin/python3 host/preflight.py
```

## Install

With the tablet plugged in:

```sh
./install.sh
```

After that the service starts when this tablet (matched by USB serial) is
plugged in and stops when it is unplugged.
Logs: `journalctl --user -u tabdisplay -f`.

To remove the service and udev rule:

```sh
./install.sh --remove
```

## Run by hand

Stop the user service first if it is already running; it uses port 7070.

```sh
make -C host
/usr/bin/python3 host/tabdisplayd.py --help
/usr/bin/python3 host/tabdisplayd.py --serial "$(adb get-serialno)"
```

Useful options: `--no-input` (display only), `--scale 1.75` (initial display scale), `--cursor embedded`
(pointer inside the video instead of drawn by the tablet), `--codec hevc`,
`--size 1920x1200` (render smaller, tablet scales up), `--rc vbr --bitrate 20000`.

Position and scale set in Settings → Displays are restored on the next plug.
The layout is saved to `~/.config/tabdisplay/layout.json` by default;
`XDG_CONFIG_HOME` changes the config directory and `--layout-file` overrides
the path.

Every 5 s the daemon logs frame rate, bitrate and latency from the helper's
frame timestamp (dequeue or replay) to host receipt of the tablet's
decoder-release acknowledgement.
This includes the acknowledgement's return trip, not panel scan-out.

### Encoder selection

The daemon and capture helper accept `--encoder auto|vaapi|x264`. The default,
`auto`, tries to open the VAAPI conversion pipeline and encoder at capture
startup. If that fails for H.264, it uses shared-memory capture and software
encoding instead. The helper logs the choice and any fallback to stderr.
`--encoder vaapi` requires hardware; `--encoder x264` skips the hardware probe.
`--codec hevc` prefers HEVC during negotiation; the daemon can select H.264 if
the tablet only advertises H.264. If HEVC is negotiated, the capture helper
requires VAAPI; it does not fall back to x264 for an HEVC stream.

x264 uses `ultrafast`, `zerolatency` and no B-frames, and needs even video
dimensions for YUV420P. As with VAAPI, the
daemon can request an IDR when a tablet connects. The choice is made before
PipeWire negotiates buffers; it does not switch encoders after streaming starts.

## Test

### Guided hardware verification

Walk through 20 hardware checks and write a JSON report with machine facts,
results, and paths to daemon logs and `adb` screenshots. Checks 18–20 cover
Mutter shared-memory capture with x264, forced x264 playback on the tablet,
and HEVC-only peer refusal. Check 20 uses forced x264, injects a synthetic
HEVC-only peer, and checks that the original tablet still acknowledges decoded
frames after the refusal. Check 14 checks the negotiated codec, fresh decoder
ACKs, and whether Android logged a decoder started with low-latency tuning.

```sh
/usr/bin/python3 bench/hwcheck.py
```

**Before running:** Connect and authorize the tablet over USB. This run stops
`tabdisplay.service`, replaces the installed APK, and temporarily changes
tablet display settings. Check 11 builds the host and APK and installs the APK
before any other check, even with `--only` or `--from`. Without an authorized
USB tablet, only the host build and host-side checks run. The script attempts to
restore the user service if it was running and records restoration errors.

Use `--list` to see the numbered checks. Use `--resume <report.json> --only N`
to retry a failed or skipped check on the same hardware and Git commit without
losing earlier attempts. Both runs must have no tracked Git modifications;
untracked reports and artifacts do not prevent resuming. A failed requested
check exits with status 1.
Resume checks that saved passes and their evidence files are intact and match
the recorded run, guarding against stale, partial, corrupted, or mismatched
reports. It does not authenticate a deliberately forged report. If the same
tablet's model, Android release, or API level changes, tablet checks must
pass again. A change in a probed host capability makes only dependent checks
pending. Earlier attempts remain in the report. Resume does not fingerprint
tablet geometry, codec support, ABI, or an APK's installed version.

The motion check measures VAAPI and x264 separately: FPS, ACKs per second,
CPU use for `tdcap` and `tabdisplayd` (100% = one CPU core; validation checks
for finite, non-negative values, not a host-capacity ceiling), and
`dequeue_to_decoder_release_ack_ms`, from the helper's frame timestamp
(dequeue or replay) to the host receiving the decoder-release ACK. This is
not producer capture or panel scan-out latency. The summary takes the highest
p50, p95, and maximum across the observed windows.
The documented 60 fps and latency baseline applies only to VAAPI; that trial
also requires at least 59 decoder-release ACKs per second in every complete
window, allowing for frames in flight at the window boundaries. Tablet
measurements and synthetic fake-client ACKs are stored separately.

Known limitations of `bench/hwcheck.py`:
- **Input observer target and liveness (check 8):** `bench/inputwatch.py` matches the first monitor whose connector, model, or manufacturer contains `meta` rather than binding to the virtual connector directly, and does not verify that the observer stays alive for the full exercise.
- **Motion benchmark target (check 17):** `bench/motion.py` uses the same broad `meta` monitor substring match rather than proving attachment to the virtual connector before timing.
- **Conditional Xwayland/XFixes repaint dependency (checks 6, 8, 10, 13, 14, 19, 20):** fresh-ACK verification uses the same Xwayland/XFixes scripted repaint path as check 4 when available.
- **Resume capability and selection semantics:** capability groups detect host changes rather than acting as strict live requirements (auto H.264 can pass on VAAPI or x264), any pending check still runs check 11 first on an active run, and check 7 also requires a replacement-decoder ACK after replug.

### Build and unit tests

Build and unit-test without a tablet or compositor, from the repo root:

```sh
CFLAGS='-O2 -g -Wall -Wextra -Werror' make -C host
/usr/bin/python3 -m unittest discover -s tests
(cd android && ./gradlew assembleDebug testDebugUnitTest)
```

Host CI tests the fallback with an unavailable VAAPI device: it checks the
shared-memory buffer request, feeds six synthetic frames through the capture
helper, and decodes its video records to check the pixels. It also checks that
a fresh decoder can start at a requested IDR. This does not measure latency,
CPU load, or the frame rate of a live capture.

### Host streaming smoke test

On a supported GNOME Wayland session, stop the user service if it
is running so port 7070 is free. Run these commands in separate terminals;
start the client after the daemon logs that it is listening:

```sh
/usr/bin/python3 host/tabdisplayd.py --no-adb --no-input
/usr/bin/python3 bench/fakeclient.py 5
```

`fakeclient.py` exercises host capture, encoding, and wire framing. Expect
a nonzero `V` count and `first frame is a keyframe: True`. It does not decode
or display pixels; verify end-to-end video on the tablet.

Still to verify on real hardware: VAAPI selection and live DMA-BUF import on a
supported GPU; live Mutter shared-memory capture on a laptop without working
VAAPI (and with `--encoder x264` on a VAAPI-capable laptop); tablet playback,
reconnects, and cursor behavior with either backend. Use a representative
resolution and workload to measure sustained frame rate, CPU use and
end-to-end latency; no figures for the fallback were measured on the VM.

### Tablet input check

Stop the smoke-test daemon and use the normal daemon or service with input
enabled; the `--no-input` example above cannot replay events. With an attached,
authorised tablet and `gir1.2-gtk-4.0` installed, wait for the app's virtual
monitor. Run `/usr/bin/python3 bench/inputwatch.py meta` on the host (replace
`meta` if needed to match the monitor's connector, model, or manufacturer),
then touch and draw on the tablet.

## Wire protocol (v5)

Both directions: `[u8 type][u32 LE length][payload]`. The message catalogue is
in the docstring of `host/tabdisplayd.py`; cursor record layouts and the
internal capture pipe are defined in `host/tdcap.c`. Wire payloads are limited
to 8 MiB in either direction. Daemon and app must be the same version; a
mismatch is refused at the hello.

Build and install `tdcap` and `tabdisplayd.py` together. Their internal pipe
version is checked separately from the tablet wire version.

For a wire change, bump `VERSION` in `host/tabdisplayd.py` and `Wire.java`,
rebuild the daemon and app together, then reinstall the APK.

The daemon listens on `127.0.0.1` by default. Although `--bind` can override
that, keep the unauthenticated stream on loopback.

## License

Tabdisplay's own code is licensed under the MIT License; see [LICENSE](LICENSE).
The bundled Gradle wrapper (`android/gradlew`, `android/gradlew.bat`, and
`android/gradle/wrapper/gradle-wrapper.jar`) retains its Apache-2.0 license
and existing notices.
