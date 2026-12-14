# tabdisplay

Use an Android tablet as a second monitor for a GNOME/Wayland desktop, over USB.

```
mutter virtual monitor ──dmabuf──► host/tdcap (VAAPI H.264) ──pipe──► host/tabdisplayd.py
                                                                            │
tablet: MediaCodec + pointer overlay ◄── DisplayActivity ◄── adb reverse ◄── TCP :7070
```

Plug the tablet in: a monitor appears in Settings → Displays and the tablet
shows it. Unplug: the monitor goes away and its windows return to the laptop.

Touching the tablet works as a touchscreen (multitouch gestures included) and
the stylus as a pen tablet: pressure, tilt, hover, side button, eraser. A hand
resting on the glass is ignored while the pen is near.

| Piece | What it does |
|---|---|
| `host/tabdisplayd.py` | Daemon: adb link, virtual monitor lifecycle, layout, stream relay, stats |
| `host/tdcap.c` | PipeWire screencast → VAAPI encoder, zero-copy; paces frames to 60 Hz |
| `host/inputdev.py` | Virtual touchscreen and pen (uinput) fed by the tablet's touch and stylus |
| `host/scrub.py` | Forces a repaint to clear a mutter stale-pointer bug |
| `android/` | Receiver app (`DisplayActivity`, `Wire`) |
| `install.sh` | Builds everything, installs the udev rule and systemd user service |
| `bench/` | Load generator, fake client, and capture probes |
| `tests/test_host.py` | Host tests (no tablet, no compositor needed) |
| [Architecture](docs/architecture.md) | Design tradeoffs, measurements, and what was verified |

## Requirements

GNOME Shell 46 on Wayland, a GPU with VAAPI H.264 encode, PipeWire, Xwayland.

```sh
sudo apt-get install -y build-essential pkg-config adb python3-gi gir1.2-glib-2.0 \
    libpipewire-0.3-dev libavcodec-dev libavfilter-dev libavutil-dev libdrm-dev \
    libx11-6 libxfixes3
```

Use the distro's `python3` with these system packages, not a virtual
environment or a separately installed interpreter.
The GTK bench tools also need `gir1.2-gtk-4.0`.

Android app: JDK 17 and Android SDK Platform 34 and Build-Tools 34.0.0.
Set `JAVA_HOME` to the JDK and `ANDROID_HOME` to the SDK.
Tablet: USB debugging on, this computer authorised.

## Install

```sh
./install.sh              # tablet plugged in
./install.sh --remove     # undo the service and udev rule
```

After that the service starts when this tablet (matched by USB serial) is
plugged in and stops when it is unplugged.
Logs: `journalctl --user -u tabdisplay -f`.

## Run by hand

Stop the user service first if it is already running; it uses port 7070.

```sh
make -C host
python3 host/tabdisplayd.py --help
python3 host/tabdisplayd.py --serial "$(adb get-serialno)"
```

Useful options: `--no-input` (display only), `--scale 1.75` (initial display scale), `--cursor embedded`
(pointer inside the video instead of drawn by the tablet), `--codec hevc`,
`--size 1920x1200` (render smaller, tablet scales up), `--rc vbr --bitrate 20000`.

Position and scale set in Settings → Displays are remembered in
`~/.config/tabdisplay/layout.json` and restored on the next plug.

Every 5 s the daemon logs frame rate, bitrate and the time from a frame being
captured to the tablet handing it to its display.

## Test

Build and unit-test without a tablet or compositor, from the repo root:

```sh
make -C host
python3 -m unittest discover -s tests
(cd android && ./gradlew assembleDebug testDebugUnitTest)
```

For video end to end without a tablet, run the following in separate
terminals on a supported GNOME Wayland session with VAAPI. Start the client
after the daemon logs that it is listening:

```sh
python3 host/tabdisplayd.py --no-adb --no-input
python3 bench/fakeclient.py 5
```

To check touch and pen, start the app with input enabled and wait for its
virtual monitor to appear. Run `python3 bench/inputwatch.py meta` on the host,
then touch and draw on the tablet.

## Wire protocol (v4)

Both directions: `[u8 type][u32 LE length][payload]`. The message catalogue is
in the docstring of `host/tabdisplayd.py`; video, pointer and sprite records
are defined in `host/tdcap.c`. Daemon and app must be the same version; a
mismatch is refused at the hello.

For a wire change, bump `VERSION` in `host/tabdisplayd.py` and `Wire.java`,
rebuild the daemon and app together, then reinstall the APK.

The daemon listens on `127.0.0.1` only; the stream is unauthenticated.

## License

Tabdisplay's own code is licensed under the MIT License; see [LICENSE](LICENSE).
The bundled Gradle wrapper (`android/gradlew`, `android/gradlew.bat`, and
`android/gradle/wrapper/gradle-wrapper.jar`) retains its Apache-2.0 license
and existing notices.
