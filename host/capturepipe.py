"""The startup handshake for tdcap's internal capture pipe."""
import errno
import math
import os
import select
import struct
import time


CAPTURE_PIPE_VERSION = "2"
HANDSHAKE_TIMEOUT_S = 15
PREFIX = CAPTURE_PIPE_VERSION.encode("ascii") + b":"
BACKENDS = {PREFIX + backend: backend for backend in (b"x264", b"vaapi")}
BACKEND_SIZES = {len(value) for value in BACKENDS}
HEADER = struct.Struct("<cI")
VIDEO_HEADER = struct.Struct("<QIBQ")


def read_capture_backend(stream):
    deadline = time.monotonic() + HANDSHAKE_TIMEOUT_S
    fd = stream.fileno()
    poller = select.poll()
    poller.register(fd, select.POLLIN)

    def read_exact(size):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            events = poller.poll(math.ceil(remaining * 1000))
            if not events:
                raise TimeoutError
            flags = events[0][1]
            if flags & select.POLLNVAL:
                raise OSError(errno.EBADF, "invalid tdcap pipe descriptor")
            if flags & select.POLLERR:
                raise OSError(errno.EIO, "tdcap pipe poll error")
            chunk = os.read(fd, size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return bytes(data)

    kind, size = HEADER.unpack(read_exact(HEADER.size))
    if kind != b"E" or size not in BACKEND_SIZES:
        raise ValueError
    backend = BACKENDS.get(read_exact(size))
    if backend is None:
        raise ValueError
    return backend
