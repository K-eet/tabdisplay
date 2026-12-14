#!/usr/bin/env python3
"""Summarise tdcap's stdout: fps, bitrate, capture->packet time.

    tdcap --pipe-version 2 ... | bench/readcap.py [dump.h264]
"""
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from capturepipe import CAPTURE_PIPE_VERSION, VIDEO_HEADER, read_capture_backend

inp = sys.stdin.buffer
try:
    read_capture_backend(inp)
except TimeoutError:
    sys.exit(f"timed out waiting for tdcap capture pipe version {CAPTURE_PIPE_VERSION} handshake")
except (EOFError, ValueError):
    sys.exit(f"incompatible tdcap stream (expected capture pipe version {CAPTURE_PIPE_VERSION})")
except OSError as exc:
    sys.exit(f"could not read tdcap capture pipe handshake: {exc}")
dump = open(sys.argv[1], "wb") if len(sys.argv) > 1 else None
n = size = 0
spent = []
other = {}
gaps = {}
prev = None
t0 = time.monotonic()
while True:
    head = inp.read(5)
    if not head:
        break
    if len(head) < 5:
        sys.exit("truncated tdcap record header")
    kind, ln = chr(head[0]), struct.unpack("<I", head[1:])[0]
    body = inp.read(ln)
    if len(body) != ln:
        sys.exit("truncated tdcap record body")
    if kind == "V":
        if len(body) < VIDEO_HEADER.size:
            sys.exit("short tdcap video record")
        ts, sp, flags, _ = VIDEO_HEADER.unpack_from(body)
        video = body[VIDEO_HEADER.size:]
        n += 1
        if prev is not None:
            g = round((ts - prev) / 1000)
            gaps[g] = gaps.get(g, 0) + 1
        prev = ts
        size += len(video)
        spent.append(sp / 1000)
        if dump:
            dump.write(video)
        if flags & 1:
            print(f"keyframe {len(video)} B", flush=True)
    else:
        other[kind] = other.get(kind, 0) + 1
    now = time.monotonic()
    if now - t0 >= 2 and n:
        spent.sort()
        print(f"{n / (now - t0):5.1f} fps  {size * 8 / (now - t0) / 1e6:6.2f} Mbit/s  "
              f"avg {size / n / 1024:6.1f} KiB  capture->packet ms: "
              f"p50 {spent[len(spent) // 2]:.1f} max {spent[-1]:.1f}  other {other}",
              flush=True)
        print("   gaps ms:", dict(sorted(gaps.items())), flush=True)
        n = size = 0
        spent = []
        other = {}
        gaps = {}
        t0 = now
