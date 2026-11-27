#!/usr/bin/env python3
"""Watch a VNC server's cursor and screen as a client that never moves the pointer.

A minimal RFB 3.8 client that advertises the same encodings as
rfb_cursor_probe.py by default (VMware cursor, Cursor and the viewer cursor
encoding -524289), but sends no pointer event: for SECONDS it reads every
update it is sent, keeping the latest cursor and the screen. Something else
moves the pointer meanwhile (xdotool in the container: a server-side move, as
a warp or another viewer would make), so the server must draw the cursor into
this client's screen itself; with the viewer cursor encoding advertised, it
must not draw the name row there.

It writes OUT.rgba (the latest cursor, R, G, B, A bytes; empty if none came
or the latest was empty) and OUT.fb (the square of side 2 * FB_RADIUS
centered on (X, Y), clipped to the screen, as B, G, R, X bytes row by row),
and prints a JSON summary: {"w", "h", "hotx", "hoty", "encoding",
"cursor_updates", "fb": {"w", "h", "x0", "y0"}}, where w, h, hotx, hoty and
encoding ("vmware" or "rich") describe the latest cursor, cursor_updates
counts the cursor updates received (empty ones included) and fb is the
square's size and top left corner on the screen. Only the square is kept:
each raw rectangle is clipped to it as it arrives.

Usage: rfb_still_probe.py HOST PORT X Y SECONDS OUT
Exit status: 0 when the probe printed its summary, 2 for a usage error; any
other failure (the server closing the connection, an unexpected message or
encoding, a change of screen size, a square the updates never covered) ends
it with a traceback and status 1.
"""

import importlib.util
import json
import socket
import struct
import sys
import time
from pathlib import Path

# Loaded by path: the probes run as `python -I`, which leaves the script's own
# directory off sys.path.
CURSOR_PROBE_PATH = Path(__file__).resolve().parent / "rfb_cursor_probe.py"


def load_cursor_probe():
    spec = importlib.util.spec_from_file_location("rfb_cursor_probe", CURSOR_PROBE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rfb = load_cursor_probe()


def watch(
    sock: socket.socket, x: int, y: int, seconds: float, width: int, height: int
) -> tuple[dict, int, "rfb.Square"]:
    """Read updates for SECONDS without moving the pointer.

    Returns (the latest cursor, the number of cursor updates, the square
    around (x, y)).
    """
    square = rfb.square_around(x, y, width, height)
    cursor = rfb.EMPTY_CURSOR
    cursor_updates = 0
    rfb.request_update(sock, width, height, 0)
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # Wait for the next message only until the deadline; once a message
        # starts, read the rest of it with the normal timeout.
        sock.settimeout(remaining)
        try:
            (msg_type,) = struct.unpack("B", rfb.recv_exact(sock, 1))
        except TimeoutError:
            break
        sock.settimeout(rfb.READ_TIMEOUT_S)
        rects = rfb.update_rects(sock, msg_type)
        if rects is None:
            continue
        for _ in range(rects):
            rx, ry, rw, rh, encoding = struct.unpack(">HHHHi", rfb.recv_exact(sock, 12))
            if encoding == rfb.RAW:
                square.paste(rx, ry, rw, rh, rfb.recv_exact(sock, rw * rh * 4))
            elif encoding == rfb.DESKTOP_SIZE:
                if (rw, rh) != (width, height):
                    raise RuntimeError(
                        f"the screen changed size from {width}x{height} to {rw}x{rh}"
                    )
            elif encoding in (rfb.VMWARE_CURSOR, rfb.RICH_CURSOR):
                cursor = rfb.read_rect_cursor(sock, rx, ry, rw, rh, encoding)
                cursor_updates += 1
            else:
                raise RuntimeError(f"unexpected encoding {encoding}")
        rfb.request_update(sock, width, height, 1)
    if not square.complete():
        raise RuntimeError(f"the updates in {seconds} s did not cover the whole square")
    return cursor, cursor_updates, square


def probe(sock: socket.socket, x: int, y: int, seconds: float, out: Path) -> dict:
    """Run the probe over the connected SOCK; write OUT's files and return the summary."""
    width, height = rfb.handshake(sock, rfb.CAPABLE_ENCODINGS)
    cursor, cursor_updates, square = watch(sock, x, y, seconds, width, height)
    summary = dict(cursor)
    out.with_suffix(".rgba").write_bytes(summary.pop("rgba"))
    out.with_suffix(".fb").write_bytes(bytes(square.pixels))
    return {**summary, "cursor_updates": cursor_updates, "fb": square.summary()}


def main(argv: list[str]) -> int:
    try:
        if len(argv) != 6:
            raise ValueError("wrong number of arguments")
        host, port, x, y = argv[0], int(argv[1]), int(argv[2]), int(argv[3])
        seconds, out = float(argv[4]), Path(argv[5])
        if not seconds > 0:
            raise ValueError("SECONDS must be more than 0")
    except ValueError as err:
        print(f"{err}\n{__doc__}", file=sys.stderr)
        return 2
    with socket.create_connection((host, port), timeout=rfb.READ_TIMEOUT_S) as sock:
        summary = probe(sock, x, y, seconds, out)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
