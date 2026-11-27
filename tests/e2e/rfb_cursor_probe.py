#!/usr/bin/env python3
"""Read the cursor a VNC server shows at a given pointer position.

A minimal RFB 3.8 client that moves the pointer to (X, Y) and reads what the
server shows there. By default it advertises the cursor pseudo-encodings the
image's noVNC advertises (VMware cursor, then Cursor, then the viewer cursor
encoding -524289), and writes the cursor shown at (X, Y) as raw R, G, B, A
bytes to OUT.rgba. It prints a JSON summary: {"w", "h", "hotx", "hoty",
"encoding"}. A server that knows -524289 (the image's Xvnc) adds a last row
to the cursor picture of a client that advertises it, carrying the cursor's
CSS name; the picture is cropped to its opaque area, so its size varies.

--plain advertises the same encodings without -524289, as a viewer that does
not know it: such a client must get the picture without the name row.

--no-local-cursor advertises no cursor encoding at all (only Raw and
DesktopSize), so the server draws the cursor into the screen itself. The
probe then writes the screen around (X, Y) to OUT.fb: a square of side
2 * FB_RADIUS centered on (X, Y), clipped to the screen, as B, G, R, X bytes
row by row. It prints {"w", "h", "x0", "y0", "encoding": "framebuffer"},
where (x0, y0) is the square's top left corner on the screen.

TigerVNC sends an empty cursor first and a real one only after the pointer
moves, so until a real cursor arrives each empty update nudges the pointer by
one pixel (staying at the requested spot to within 1px). The first real
cursor is usually the one from the pointer's previous position, because the
application changes its cursor only after it sees the motion, so the probe
keeps reading until the cursor has not changed for SETTLE_S and reports it.
An empty last update, or EMPTY_LIMIT empty updates and nothing else, is
reported as w = h = 0: what an invisible cursor (CSS "none") looks like.
--no-local-cursor nudges the pointer by one pixel and back for the same
reason before it reads the screen. The nudge goes along x; --nudge-y makes it
go along y, for a target one pixel wide (a window's side border).

Usage: rfb_cursor_probe.py [--plain | --no-local-cursor] [--nudge-y] HOST PORT X Y OUT
Exit status: 0 when the probe printed its summary, 2 for a usage error; any
other failure (the server closing the connection, an unexpected message or
encoding, a cursor that never settles) ends it with a traceback and status 1.
"""

import json
import socket
import struct
import sys
import time
from pathlib import Path

VMWARE_CURSOR = 0x574D5664
RICH_CURSOR = -239
VIEWER_CURSOR = -524289
DESKTOP_SIZE = -223
RAW = 0
CAPABLE_ENCODINGS = [RAW, DESKTOP_SIZE, VMWARE_CURSOR, RICH_CURSOR, VIEWER_CURSOR]
PLAIN_ENCODINGS = [RAW, DESKTOP_SIZE, VMWARE_CURSOR, RICH_CURSOR]
FRAMEBUFFER_ENCODINGS = [RAW, DESKTOP_SIZE]
FB_RADIUS = 40
EMPTY_LIMIT = 6
SETTLE_S = 1.5
NUDGE_PAUSE_S = 0.3
MAX_WAIT_S = 15
READ_TIMEOUT_S = 10
EMPTY_CURSOR = {"w": 0, "h": 0, "hotx": 0, "hoty": 0, "encoding": "vmware", "rgba": b""}


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("server closed the connection")
        buf += chunk
    return buf


def handshake(sock: socket.socket, encodings: list[int]) -> tuple[int, int]:
    """Open the session, advertise ENCODINGS; return the screen's width and height."""
    recv_exact(sock, 12)
    sock.sendall(b"RFB 003.008\n")
    (count,) = struct.unpack("B", recv_exact(sock, 1))
    if 1 not in recv_exact(sock, count):
        raise RuntimeError("server does not offer security type None")
    sock.sendall(b"\x01")
    if struct.unpack(">I", recv_exact(sock, 4))[0] != 0:
        raise RuntimeError("security handshake failed")
    sock.sendall(b"\x01")  # shared session
    width, height = struct.unpack(">HH", recv_exact(sock, 4))
    recv_exact(sock, 16)  # server pixel format
    (name_len,) = struct.unpack(">I", recv_exact(sock, 4))
    recv_exact(sock, name_len)
    # 32bpp little-endian true color, as noVNC requests.
    pixel_format = struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
    sock.sendall(struct.pack(">B3x", 0) + pixel_format)
    sock.sendall(
        struct.pack(">BxH", 2, len(encodings)) + b"".join(struct.pack(">i", e) for e in encodings)
    )
    return width, height


def move(sock: socket.socket, x: int, y: int) -> None:
    sock.sendall(struct.pack(">BBHH", 5, 0, x, y))


def request_update(sock: socket.socket, width: int, height: int, incremental: int) -> None:
    sock.sendall(struct.pack(">BBHHHH", 3, incremental, 0, 0, width, height))


def update_rects(sock: socket.socket, msg_type: int) -> int | None:
    """Read the rest of a server message of type MSG_TYPE.

    Returns the number of rectangles that follow for a framebuffer update, and
    None for a bell or server cut text (read and skipped).
    """
    if msg_type == 2:  # bell
        return None
    if msg_type == 3:  # server cut text
        recv_exact(sock, 3)
        recv_exact(sock, struct.unpack(">I", recv_exact(sock, 4))[0])
        return None
    if msg_type != 0:
        raise RuntimeError(f"unexpected server message {msg_type}")
    _pad, rects = struct.unpack(">BH", recv_exact(sock, 3))
    return rects


def read_rect_cursor(sock: socket.socket, hotx: int, hoty: int, w: int, h: int, encoding: int):
    """Read one cursor rectangle; return its cursor dict (empty if 0x0)."""
    if encoding == VMWARE_CURSOR:
        cursor_type, _pad = struct.unpack("BB", recv_exact(sock, 2))
        if w == 0 or h == 0:
            return EMPTY_CURSOR
        if cursor_type != 1:
            raise RuntimeError(f"VMware cursor type {cursor_type} is not alpha")
        # Big-endian 0xRRGGBBAA per pixel: the R, G, B, A bytes noVNC uses.
        rgba = recv_exact(sock, w * h * 4)
        return {"w": w, "h": h, "hotx": hotx, "hoty": hoty, "encoding": "vmware", "rgba": rgba}
    # Rich cursor: pixels in the requested format (B, G, R, X) plus a 1-bit mask.
    if w == 0 or h == 0:
        return EMPTY_CURSOR
    pixels = recv_exact(sock, w * h * 4)
    row_bytes = (w + 7) // 8
    mask = recv_exact(sock, row_bytes * h)
    rgba = bytearray()
    for i in range(w * h):
        row, col = divmod(i, w)
        visible = mask[row * row_bytes + col // 8] >> (7 - col % 8) & 1
        b, g, r = pixels[i * 4 : i * 4 + 3]
        rgba += bytes((r, g, b, 255 if visible else 0))
    return {"w": w, "h": h, "hotx": hotx, "hoty": hoty, "encoding": "rich", "rgba": bytes(rgba)}


def nudge(sock: socket.socket, x: int, y: int, offset: int, nudge_y: bool) -> None:
    """Move the pointer to OFFSET pixels from (x, y), along y if NUDGE_Y, else along x."""
    if nudge_y:
        move(sock, x, y + offset)
    else:
        move(sock, x + offset, y)


def read_cursor(
    sock: socket.socket, x: int, y: int, width: int, height: int, nudge_y: bool = False
) -> dict:
    """Return the cursor shown at (x, y) once it settles (empty if none).

    Settled means no cursor change for SETTLE_S. Screen updates do not count,
    so a busy desktop cannot keep the probe waiting; MAX_WAIT_S bounds a
    cursor that keeps changing (an animated one, for example).
    """
    latest = None
    empties = 0
    last_change = time.monotonic()
    deadline = last_change + MAX_WAIT_S
    move(sock, x, y)
    request_update(sock, width, height, 0)
    while True:
        now = time.monotonic()
        if now - last_change >= SETTLE_S:
            return latest or EMPTY_CURSOR
        if now >= deadline:
            raise RuntimeError(f"cursor still changing after {MAX_WAIT_S} s")
        # Wait for the next message only until the cursor would count as settled;
        # once a message starts, read the rest of it with the normal timeout.
        sock.settimeout(SETTLE_S - (now - last_change))
        try:
            (msg_type,) = struct.unpack("B", recv_exact(sock, 1))
        except TimeoutError:
            continue
        sock.settimeout(READ_TIMEOUT_S)
        rects = update_rects(sock, msg_type)
        if rects is None:
            continue
        for _ in range(rects):
            hotx, hoty, w, h, encoding = struct.unpack(">HHHHi", recv_exact(sock, 12))
            if encoding == RAW:
                recv_exact(sock, w * h * 4)
            elif encoding == DESKTOP_SIZE:
                continue
            elif encoding in (VMWARE_CURSOR, RICH_CURSOR):
                cursor = read_rect_cursor(sock, hotx, hoty, w, h, encoding)
                if cursor is EMPTY_CURSOR and latest is None:
                    empties += 1
                    if empties >= EMPTY_LIMIT:
                        return EMPTY_CURSOR
                    nudge(sock, x, y, empties % 2, nudge_y)
                elif cursor != latest:
                    latest = cursor
                last_change = time.monotonic()
            else:
                raise RuntimeError(f"unexpected encoding {encoding}")
        request_update(sock, width, height, 1)


class Square:
    """A rectangle of the screen assembled from raw rectangles, as B, G, R, X bytes.

    Its top left corner is (x0, y0) on the screen; it is w x h pixels. Pasted
    rectangles may reach outside it: only their part inside it is kept.
    """

    def __init__(self, x0: int, y0: int, w: int, h: int) -> None:
        self.x0, self.y0, self.w, self.h = x0, y0, w, h
        self.pixels = bytearray(w * h * 4)
        self.filled = bytearray(w * h)  # 1 for each pixel some rectangle has set

    def paste(self, rx: int, ry: int, rw: int, rh: int, data: bytes) -> None:
        """Copy the raw rectangle at (rx, ry), rw x rh pixels, into the square."""
        left, right = max(rx, self.x0), min(rx + rw, self.x0 + self.w)
        top, bottom = max(ry, self.y0), min(ry + rh, self.y0 + self.h)
        if left >= right or top >= bottom:
            return
        n = right - left
        for screen_y in range(top, bottom):
            source = ((screen_y - ry) * rw + left - rx) * 4
            target = (screen_y - self.y0) * self.w + left - self.x0
            self.pixels[target * 4 : (target + n) * 4] = data[source : source + n * 4]
            self.filled[target : target + n] = b"\x01" * n

    def complete(self) -> bool:
        """Whether every pixel of the square has been set."""
        return 0 not in self.filled

    def summary(self) -> dict:
        return {"w": self.w, "h": self.h, "x0": self.x0, "y0": self.y0}


def square_around(x: int, y: int, width: int, height: int) -> Square:
    """The square of side 2 * FB_RADIUS centered on (x, y), clipped to the screen."""
    if not (0 <= x < width and 0 <= y < height):
        raise RuntimeError(f"({x}, {y}) is outside the {width}x{height} screen")
    x0, y0 = max(0, x - FB_RADIUS), max(0, y - FB_RADIUS)
    x1, y1 = min(width, x + FB_RADIUS), min(height, y + FB_RADIUS)
    return Square(x0, y0, x1 - x0, y1 - y0)


def read_framebuffer(
    sock: socket.socket, x: int, y: int, width: int, height: int, nudge_y: bool = False
) -> Square:
    """Move to (x, y), nudge, wait, and return the square around it (see square_around).

    Meant for a client that advertises no cursor encoding, so the server draws
    the cursor into the pixels it returns.
    """
    move(sock, x, y)
    time.sleep(SETTLE_S)
    nudge(sock, x, y, 1, nudge_y)
    time.sleep(NUDGE_PAUSE_S)
    move(sock, x, y)
    time.sleep(SETTLE_S)
    square = square_around(x, y, width, height)
    sock.sendall(struct.pack(">BBHHHH", 3, 0, square.x0, square.y0, square.w, square.h))
    sock.settimeout(READ_TIMEOUT_S)
    while True:
        (msg_type,) = struct.unpack("B", recv_exact(sock, 1))
        rects = update_rects(sock, msg_type)
        if rects is None:
            continue
        for _ in range(rects):
            rx, ry, rw, rh, encoding = struct.unpack(">HHHHi", recv_exact(sock, 12))
            if encoding == DESKTOP_SIZE:
                continue
            if encoding != RAW:
                raise RuntimeError(f"unexpected encoding {encoding}")
            square.paste(rx, ry, rw, rh, recv_exact(sock, rw * rh * 4))
        if not square.complete():
            raise RuntimeError("the server's update did not cover the whole square")
        return square


def parse_args(argv: list[str]) -> tuple[str, bool, str, int, int, int, Path]:
    """(mode, nudge_y, host, port, x, y, out); mode is capable, plain or framebuffer.

    Raises ValueError for a usage error.
    """
    options = []
    while argv and argv[0].startswith("--"):
        options.append(argv[0])
        argv = argv[1:]
    unknown = set(options) - {"--plain", "--no-local-cursor", "--nudge-y"}
    if unknown:
        raise ValueError(f"unknown option {min(unknown)}")
    if len(options) != len(set(options)):
        raise ValueError("an option is given twice")
    if "--plain" in options and "--no-local-cursor" in options:
        raise ValueError("--plain and --no-local-cursor cannot be combined")
    if len(argv) != 5:
        raise ValueError("wrong number of arguments")
    mode = "capable"
    if "--plain" in options:
        mode = "plain"
    elif "--no-local-cursor" in options:
        mode = "framebuffer"
    host, port, x, y, out = argv[0], int(argv[1]), int(argv[2]), int(argv[3]), Path(argv[4])
    return mode, "--nudge-y" in options, host, port, x, y, out


def probe(sock: socket.socket, mode: str, nudge_y: bool, x: int, y: int, out: Path) -> dict:
    """Run the probe over the connected SOCK; write OUT's file and return the summary."""
    if mode == "framebuffer":
        width, height = handshake(sock, FRAMEBUFFER_ENCODINGS)
        square = read_framebuffer(sock, x, y, width, height, nudge_y)
        out.with_suffix(".fb").write_bytes(bytes(square.pixels))
        return {**square.summary(), "encoding": "framebuffer"}
    encodings = CAPABLE_ENCODINGS if mode == "capable" else PLAIN_ENCODINGS
    width, height = handshake(sock, encodings)
    cursor = dict(read_cursor(sock, x, y, width, height, nudge_y))
    out.with_suffix(".rgba").write_bytes(cursor.pop("rgba"))
    return cursor


def main(argv: list[str]) -> int:
    try:
        mode, nudge_y, host, port, x, y, out = parse_args(argv)
    except ValueError as err:
        print(f"{err}\n{__doc__}", file=sys.stderr)
        return 2
    with socket.create_connection((host, port), timeout=READ_TIMEOUT_S) as sock:
        summary = probe(sock, mode, nudge_y, x, y, out)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
