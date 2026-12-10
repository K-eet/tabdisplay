# Mutter ScreenCast API as an evdi replacement — investigation, 2026-10-05

Question: would mutter's `org.gnome.Mutter.ScreenCast` virtual monitors fix
the pointer on the tablet trailing the mouse?

Method: D-Bus introspection on this machine plus reading mutter 46.2
source (`meta-screen-cast-virtual-stream-src.c`,
`meta-screen-cast-stream-src.c`, the interface XML). **No session was
created and no virtual monitor was added** — nothing below has run
end to end here.

## Short answer

The trailing is the encode → transport → decode path (100–150 ms for
cursor motion, `phase5_log.md`), which every pixel carrying the cursor
must cross. ScreenCast does not shorten that path. What fixes trailing
is taking the cursor *out* of the video: send its position and sprite on
a side channel and draw it on the tablet as an overlay.

ScreenCast can supply that cursor data. So can evdi, and Phase 5 already
had evdi's cursor events flowing. The overlay is the fix; the display
backend is a separate, optional decision.

## What this machine has

| Thing | Value |
|---|---|
| Session | GNOME Shell 46.0, Wayland, mutter 46.2 |
| `org.gnome.Mutter.ScreenCast` | present, `Version = 4` |
| `org.gnome.Mutter.RemoteDesktop` | present, `Version = 1` |
| PipeWire | 1.0.5; `gstreamer1.0-pipewire` 1.0.5 installed |
| GStreamer | 1.24.2, `vaapih264enc` available |
| `libpipewire-0.3-dev` | **not installed** |
| Python | `gi` and `dbus` bindings present |

## What the API offers (mutter 46.2)

* `Session.RecordVirtual(properties)` creates a virtual monitor that
  lives as long as the session. Supported since API 2; this is API 4.
* `cursor-mode`: 0 hidden, 1 embedded, 2 **metadata** (cursor delivered
  as `SPA_META_Cursor` on PipeWire buffers, sprite as RGBA).
* `is-platform` (API 3): treat the output as a real monitor, not as
  "screen is being shared".
* Size and refresh rate are not D-Bus arguments. The PipeWire *consumer*
  picks them in format negotiation; mutter creates the monitor from the
  negotiated size and `max_framerate` (`create_virtual_monitor`).
* Frames are offered as dmabuf or memfd, BGRx/BGRA.
* In metadata mode a pointer move with no redraw pending produces a
  **cursor-only buffer** (`META_SCREEN_CAST_RECORD_FLAG_CURSOR_ONLY`), so
  cursor updates do not wait for screen damage. They are still throttled
  to the negotiated `max_framerate`.
* The monitor is identified as vendor `MetaVendor`, product
  `Virtual remote monitor`, serial a per-process counter.

## What it would buy over evdi

* No kernel module, no DKMS, no patched pyevdi, no EDID file.
* No kernel-blended cursor, so the stale-sprite ghost cannot occur.
* dmabuf frames could go to VAAPI without the 16 MB/frame copy through
  ffmpeg's stdin. Unmeasured here; the current cost is the
  `write … ms/f` figure in the daemon log.

## What it would cost

* The interface XML says: "This API is private … No compatibility
  between versions are promised." A GNOME upgrade can break it.
* `gstreamer1.0-pipewire` 1.0.5 has no cursor-metadata support (no
  cursor symbols in `libgstpipewire.so`), so metadata mode needs a native
  libpipewire consumer. Python has no usable binding; this means a C or
  Rust helper, and `libpipewire-0.3-dev`. gnome-remote-desktop's
  `grd-rdp-pipewire-stream.c` is the reference.
* The capture half of `daemon_v2.py` is rewritten, and ffmpeg-over-stdin
  either stays (losing the dmabuf gain) or is replaced by a GStreamer or
  libva pipeline.
* Open questions that need a live probe: whether GNOME Settings lets the
  virtual monitor be scaled and positioned, whether that layout persists
  across sessions, and how auto video mode's dirty-rect ratio maps onto
  `SPA_META_VideoDamage`.

## Recommendation

1. **Cursor overlay on the existing evdi backend.** Re-enable
   `evdi_enable_cursor_events` (bindings described in `phase5_log.md`),
   but forward `cursor_set` / `cursor_move` to the tablet instead of
   blending in the daemon. The receiver draws the sprite in a view above
   the video surface. This removes the encoder and decoder from the
   cursor's path, removes the kernel blend (and with it the ghost), and
   moves Phase 5's unsolved sprite pixel-format bug to a place where it
   can be checked by eye against a known bitmap. Needs a protocol change:
   the wire format gains a message type.
2. **ScreenCast migration only if evdi itself becomes the problem**
   (DKMS breakage, the pyevdi patch, the frame copy showing up in
   profiles). It is a larger rewrite on a private API and does not by
   itself reduce trailing.

Known side effect of any overlay cursor: the pointer runs ahead of the
content it is dragging, since the window still crosses the video path.

## Next step if ScreenCast is still wanted

A ~5 s live probe: create a `RecordVirtual` session at 2560×1600@60,
consume it with `pipewiresrc`, and record negotiated caps, buffer type
(dmabuf or memfd) and delivered fps. It adds a monitor to the live
desktop for those seconds.
