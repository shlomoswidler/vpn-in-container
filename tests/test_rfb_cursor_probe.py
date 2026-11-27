"""Tests for tests/e2e/rfb_cursor_probe.py and tests/e2e/rfb_still_probe.py, the e2e RFB clients.

A fake RFB 3.8 server, written here from the protocol (RFC 6143) independently of the
probes' code, records the encodings each client advertises, its pointer events and its
update requests, and answers each request with the next scripted server message. The
in-process tests run it over socket.socketpair(); the command-line tests run the probes as
the e2e suite does (`python -I SCRIPT`) against it on 127.0.0.1.
Run: python3 -m unittest discover -s tests
"""

import importlib.util
import json
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
E2E = REPO_ROOT / "tests" / "e2e"
CURSOR_PROBE = E2E / "rfb_cursor_probe.py"
STILL_PROBE = E2E / "rfb_still_probe.py"

VMWARE = 0x574D5664
RICH = -239
VIEWER = -524289
DESKTOP_SIZE = -223
RAW = 0
CAPABLE = [RAW, DESKTOP_SIZE, VMWARE, RICH, VIEWER]
PLAIN = [RAW, DESKTOP_SIZE, VMWARE, RICH]
# 32 bits per pixel, depth 24, little-endian, true color, 255 max, shifts R 16 G 8 B 0.
CLIENT_PIXEL_FORMAT = bytes([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0])


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fast_cursor_probe():
    """The cursor probe with short waits, so the in-process tests run quickly."""
    probe = load("rfb_cursor_probe", CURSOR_PROBE)
    probe.SETTLE_S = 0.3
    probe.NUDGE_PAUSE_S = 0.05
    return probe


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("client closed the connection")
        buf += chunk
    return buf


def update(*rects: bytes) -> bytes:
    """A FramebufferUpdate message holding RECTS."""
    return struct.pack(">BxH", 0, len(rects)) + b"".join(rects)


def vmware_rect(hotx: int, hoty: int, w: int, h: int, rgba: bytes) -> bytes:
    """A VMware cursor rectangle of type 1 (alpha): R, G, B, A bytes per pixel."""
    assert len(rgba) == w * h * 4
    return struct.pack(">HHHHi", hotx, hoty, w, h, VMWARE) + bytes([1, 0]) + rgba


def rich_rect(hotx: int, hoty: int, w: int, h: int, rgba: bytes) -> bytes:
    """A Cursor rectangle for RGBA (alpha 0 or 255): B, G, R, X pixels and a 1-bit mask."""
    pixels = bytearray()
    mask = bytearray()
    for y in range(h):
        bits = [0] * ((w + 7) // 8 * 8)
        for x in range(w):
            r, g, b, a = rgba[(y * w + x) * 4 : (y * w + x) * 4 + 4]
            pixels += bytes((b, g, r, 0))
            bits[x] = 1 if a else 0
        for i in range(0, len(bits), 8):
            mask.append(int("".join(map(str, bits[i : i + 8])), 2))
    return struct.pack(">HHHHi", hotx, hoty, w, h, RICH) + bytes(pixels) + bytes(mask)


def screen_pixel(x: int, y: int, salt: int = 0) -> bytes:
    """A pixel (B, G, R, X) that differs at every screen position of the tests' screens."""
    return bytes((x & 255, y & 255, (x * 7 + y * 13 + salt) & 255, 0))


def raw_rect(x: int, y: int, w: int, h: int, salt: int = 0) -> bytes:
    data = b"".join(screen_pixel(x + i, y + j, salt) for j in range(h) for i in range(w))
    return struct.pack(">HHHHi", x, y, w, h, RAW) + data


def expected_square(x0: int, y0: int, w: int, h: int, salt_at=lambda x, y: 0) -> bytes:
    return b"".join(
        screen_pixel(x, y, salt_at(x, y)) for y in range(y0, y0 + h) for x in range(x0, x0 + w)
    )


def picture(w: int, h: int, seed: int) -> bytes:
    """An R, G, B, A cursor picture; alpha 0 or 255 so a Cursor rectangle can carry it."""
    out = bytearray()
    for i in range(w * h):
        out += bytes(((i * 31 + seed) & 255, (i * 17) & 255, seed & 255, 255 if i % 3 else 0))
    return bytes(out)


class FakeRfbServer:
    """An RFB 3.8 server (security type None) for one client.

    It records the client's pixel format, encodings and, in order, its pointer events
    ("pointer", x, y) and update requests ("update", incremental, x, y, w, h); it answers
    each update request with the next of REPLIES (bytes sent as they are), and once they
    run out it answers no more. With SOCK it serves that connected socket; without, it
    listens on 127.0.0.1 (self.port) for one connection.
    """

    def __init__(self, width: int, height: int, replies, sock: socket.socket | None = None):
        self.width, self.height = width, height
        self.replies = list(replies)
        self.pixel_format = None
        self.encodings = None
        self.events = []
        self.error = None
        self.sock = sock
        self.listener = None
        if sock is None:
            self.listener = socket.create_server(("127.0.0.1", 0))
            self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    @property
    def pointer_events(self) -> list[tuple]:
        return [event for event in self.events if event[0] == "pointer"]

    @property
    def update_requests(self) -> list[tuple]:
        return [event for event in self.events if event[0] == "update"]

    def run(self) -> None:
        try:
            if self.listener is not None:
                self.listener.settimeout(30)
                self.sock, _ = self.listener.accept()
            with self.sock:
                self.sock.settimeout(30)
                self.serve(self.sock)
        except (AssertionError, EOFError, OSError, struct.error) as err:
            self.error = err  # re-raised in the test's thread by close()

    def serve(self, sock: socket.socket) -> None:
        sock.sendall(b"RFB 003.008\n")
        assert recv_exact(sock, 12) == b"RFB 003.008\n"
        sock.sendall(bytes([1, 1]))  # one security type: None
        assert recv_exact(sock, 1) == b"\x01"
        sock.sendall(struct.pack(">I", 0))
        recv_exact(sock, 1)  # shared flag
        server_format = bytes([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0])
        name = b"fake"
        sock.sendall(
            struct.pack(">HH", self.width, self.height)
            + server_format
            + struct.pack(">I", len(name))
            + name
        )
        while True:
            try:
                head = sock.recv(1)
            except ConnectionResetError:
                return
            if not head:
                return
            if head[0] == 0:
                self.pixel_format = recv_exact(sock, 19)[3:]
            elif head[0] == 2:
                (count,) = struct.unpack(">xH", recv_exact(sock, 3))
                self.encodings = list(struct.unpack(f">{count}i", recv_exact(sock, 4 * count)))
            elif head[0] == 3:
                self.events.append(("update", *struct.unpack(">BHHHH", recv_exact(sock, 9))))
                if self.replies:
                    sock.sendall(self.replies.pop(0))
            elif head[0] == 5:
                _buttons, x, y = struct.unpack(">BHH", recv_exact(sock, 5))
                self.events.append(("pointer", x, y))
            else:
                raise AssertionError(f"unexpected client message {head[0]}")

    def close(self) -> None:
        self.thread.join(timeout=30)
        if self.listener is not None:
            self.listener.close()
        if self.thread.is_alive():
            raise AssertionError("the fake server did not finish")
        if self.error is not None:
            raise self.error


def serve_pair(width: int, height: int, replies, client_side):
    """Run CLIENT_SIDE(sock) against a FakeRfbServer over a socketpair.

    Returns (CLIENT_SIDE's result, the server) once the server has seen the client close.
    """
    client, server_end = socket.socketpair()
    server = FakeRfbServer(width, height, replies, sock=server_end)
    try:
        with client:
            result = client_side(client)
    finally:
        server.close()
    return result, server


def run_script(script: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(script), *args],
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip


class CommandLineTests(unittest.TestCase):
    """The probes as the e2e suite runs them, against the fake server on 127.0.0.1."""

    def probe_cursor(self, *options: str):
        cursor = picture(3, 2, 9)
        server = FakeRfbServer(64, 48, [update(vmware_rect(1, 0, 3, 2, cursor))])
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "cell"
            try:
                result = run_script(
                    CURSOR_PROBE, *options, "127.0.0.1", str(server.port), "20", "30", str(out)
                )
            finally:
                server.close()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(out.with_suffix(".rgba").read_bytes(), cursor)
        self.assertEqual(
            json.loads(result.stdout), {"w": 3, "h": 2, "hotx": 1, "hoty": 0, "encoding": "vmware"}
        )
        self.assertEqual(server.pixel_format, CLIENT_PIXEL_FORMAT)
        self.assertEqual(server.pointer_events, [("pointer", 20, 30)])
        self.assertEqual(server.update_requests[0], ("update", 0, 0, 0, 64, 48))
        return server

    def test_the_default_client_advertises_the_viewer_cursor_encoding_last(self):
        server = self.probe_cursor()
        self.assertEqual(server.encodings, CAPABLE)
        self.assertEqual(server.encodings[-1], -524289)

    def test_a_plain_client_does_not_advertise_the_viewer_cursor_encoding(self):
        for options in (["--plain"], ["--plain", "--nudge-y"], ["--nudge-y", "--plain"]):
            with self.subTest(options=options):
                server = self.probe_cursor(*options)
                self.assertEqual(server.encodings, PLAIN)
                self.assertNotIn(VIEWER, server.encodings)

    def test_no_local_cursor_advertises_only_raw_and_desktop_size_and_writes_the_square(self):
        # A 60x50 screen and the pointer at (30, 25): the square is clipped on every side.
        server = FakeRfbServer(60, 50, [update(raw_rect(0, 0, 60, 50))])
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "fb-cell"
            try:
                result = run_script(
                    CURSOR_PROBE,
                    "--no-local-cursor",
                    "127.0.0.1",
                    str(server.port),
                    "30",
                    "25",
                    str(out),
                )
            finally:
                server.close()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(out.with_suffix(".fb").read_bytes(), expected_square(0, 0, 60, 50))
            self.assertFalse(out.with_suffix(".rgba").exists())
        self.assertEqual(server.encodings, [RAW, DESKTOP_SIZE])
        self.assertEqual(
            json.loads(result.stdout),
            {"w": 60, "h": 50, "x0": 0, "y0": 0, "encoding": "framebuffer"},
        )
        self.assertEqual(
            server.events,
            [("pointer", 30, 25), ("pointer", 31, 25), ("pointer", 30, 25),
             ("update", 0, 0, 0, 60, 50)],
        )  # fmt: skip

    def test_wrong_arguments_print_the_usage(self):
        usage = "Usage: rfb_cursor_probe.py [--plain | --no-local-cursor] [--nudge-y] HOST PORT"
        place = ["127.0.0.1", "5900", "1", "2", "/nonexistent/out"]
        cases = {
            "plain with no-local-cursor": ["--plain", "--no-local-cursor", *place],
            "no-local-cursor with plain": ["--no-local-cursor", "--nudge-y", "--plain", *place],
            "unknown option": ["--viewer-cursor", *place],
            "repeated option": ["--nudge-y", "--nudge-y", *place],
            "too few": place[:4],
            "too many": [*place, "extra"],
            "port not a number": ["--plain", "127.0.0.1", "vnc", "1", "2", "/nonexistent/out"],
            "nothing": [],
        }
        for name, args in cases.items():
            with self.subTest(name):
                result = run_script(CURSOR_PROBE, *args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(usage, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_the_still_probe_runs_under_isolated_mode(self):
        # `python -I` leaves tests/e2e off sys.path: the still probe must still find the
        # cursor probe it shares code with.
        cursor = picture(2, 2, 4)
        server = FakeRfbServer(
            100, 90, [update(raw_rect(0, 0, 100, 90), vmware_rect(0, 1, 2, 2, cursor))]
        )
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "still"
            try:
                result = run_script(
                    STILL_PROBE, "127.0.0.1", str(server.port), "50", "45", "0.5", str(out)
                )
            finally:
                server.close()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(out.with_suffix(".rgba").read_bytes(), cursor)
            self.assertEqual(out.with_suffix(".fb").read_bytes(), expected_square(10, 5, 80, 80))
        self.assertEqual(
            json.loads(result.stdout),
            {"w": 2, "h": 2, "hotx": 0, "hoty": 1, "encoding": "vmware", "cursor_updates": 1,
             "fb": {"w": 80, "h": 80, "x0": 10, "y0": 5}},
        )  # fmt: skip
        self.assertEqual(server.encodings, CAPABLE)
        self.assertEqual(server.pointer_events, [])

    def test_the_still_probe_rejects_wrong_arguments(self):
        place = ["127.0.0.1", "5900", "1", "2"]
        for args in ([], [*place, "5"], [*place, "soon", "/x"], [*place, "0", "/x"],
                     [*place, "5", "/x", "extra"]):  # fmt: skip
            with self.subTest(args=args):
                result = run_script(STILL_PROBE, *args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("Usage: rfb_still_probe.py HOST PORT X Y SECONDS OUT", result.stderr)


class ArgumentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = load("rfb_cursor_probe", CURSOR_PROBE)

    def test_modes_and_the_nudge_axis(self):
        place = ["h", "5900", "7", "8", "out"]
        cases = {
            (): ("capable", False),
            ("--nudge-y",): ("capable", True),
            ("--plain",): ("plain", False),
            ("--nudge-y", "--plain"): ("plain", True),
            ("--no-local-cursor",): ("framebuffer", False),
            ("--no-local-cursor", "--nudge-y"): ("framebuffer", True),
        }
        for options, (mode, nudge_y) in cases.items():
            with self.subTest(options=options):
                self.assertEqual(
                    self.probe.parse_args([*options, *place]),
                    (mode, nudge_y, "h", 5900, 7, 8, Path("out")),
                )

    def test_options_after_the_host_are_not_options(self):
        with self.assertRaises(ValueError):
            self.probe.parse_args(["h", "--plain", "5900", "7", "8", "out"])


class CursorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = fast_cursor_probe()

    def read(self, replies, nudge_y: bool):
        def client(sock):
            width, height = self.probe.handshake(sock, self.probe.CAPABLE_ENCODINGS)
            return self.probe.read_cursor(sock, 50, 60, width, height, nudge_y)

        return serve_pair(200, 100, replies, client)

    def test_empty_cursors_nudge_along_x_by_default_and_along_y_with_nudge_y(self):
        empty = update(vmware_rect(0, 0, 0, 0, b""))
        real = picture(4, 3, 2)
        replies = [empty, empty, update(vmware_rect(2, 1, 4, 3, real))]
        for nudge_y, expected in (
            (False, [("pointer", 50, 60), ("pointer", 51, 60), ("pointer", 50, 60)]),
            (True, [("pointer", 50, 60), ("pointer", 50, 61), ("pointer", 50, 60)]),
        ):
            with self.subTest(nudge_y=nudge_y):
                cursor, server = self.read(replies, nudge_y)
                self.assertEqual(server.pointer_events, expected)
                self.assertEqual(
                    cursor,
                    {"w": 4, "h": 3, "hotx": 2, "hoty": 1, "encoding": "vmware", "rgba": real},
                )

    def test_the_cursor_reported_is_the_last_one_before_it_settles(self):
        first, last = picture(2, 2, 1), picture(3, 1, 7)
        bell = bytes([2])
        replies = [
            update(vmware_rect(0, 0, 2, 2, first)),
            bell + update(raw_rect(0, 0, 2, 2), vmware_rect(1, 0, 3, 1, last)),
        ]
        cursor, server = self.read(replies, False)
        self.assertEqual(cursor["rgba"], last)
        self.assertEqual((cursor["w"], cursor["h"], cursor["hotx"]), (3, 1, 1))
        self.assertEqual(server.pointer_events, [("pointer", 50, 60)])

    def test_a_rich_cursor_is_decoded_with_its_mask(self):
        real = picture(9, 2, 5)  # 9 wide: each mask row takes two bytes
        cursor, _server = self.read([update(rich_rect(3, 1, 9, 2, real))], False)
        self.assertEqual(cursor["encoding"], "rich")
        self.assertEqual(cursor["rgba"], real)


class FramebufferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = fast_cursor_probe()

    def read(self, width: int, height: int, x: int, y: int, replies, nudge_y: bool = False):
        def client(sock):
            screen = self.probe.handshake(sock, self.probe.FRAMEBUFFER_ENCODINGS)
            return self.probe.read_framebuffer(sock, x, y, *screen, nudge_y)

        return serve_pair(width, height, replies, client)

    def test_the_square_is_assembled_from_several_rectangles(self):
        # Pointer (100, 70) on 200x150: the square is (60, 30) to (140, 110). The pieces
        # overlap, and two reach outside the square on the left, top and right.
        pieces = [
            raw_rect(50, 20, 40, 50),
            raw_rect(90, 30, 60, 20),
            raw_rect(60, 70, 80, 40),
            raw_rect(85, 45, 55, 30),
        ]
        bell = bytes([2])
        cut_text = bytes([3, 0, 0, 0]) + struct.pack(">I", 3) + b"abc"
        reply = bell + cut_text + update(struct.pack(">HHHHi", 0, 0, 200, 150, -223), *pieces)
        square, server = self.read(200, 150, 100, 70, [reply])
        self.assertEqual(square.summary(), {"w": 80, "h": 80, "x0": 60, "y0": 30})
        self.assertEqual(bytes(square.pixels), expected_square(60, 30, 80, 80))
        self.assertEqual(
            server.events,
            [("pointer", 100, 70), ("pointer", 101, 70), ("pointer", 100, 70),
             ("update", 0, 60, 30, 80, 80)],
        )  # fmt: skip

    def test_the_nudge_goes_along_y_with_nudge_y(self):
        _square, server = self.read(200, 150, 100, 70, [update(raw_rect(60, 30, 80, 80))], True)
        self.assertEqual(
            server.pointer_events,
            [("pointer", 100, 70), ("pointer", 100, 71), ("pointer", 100, 70)],
        )

    def test_the_square_is_clipped_at_the_screen_edges(self):
        cases = {
            "top left": (10, 5, (0, 0, 50, 45)),
            "bottom left": (10, 55, (0, 15, 50, 45)),
            "bottom right": (95, 58, (55, 18, 45, 42)),
            "right edge, 1 pixel in": (99, 30, (59, 0, 41, 60)),
        }
        for name, (x, y, (x0, y0, w, h)) in cases.items():
            with self.subTest(name):
                # The server sends the screen in two halves; the client keeps its square.
                reply = update(raw_rect(0, 0, 100, 31), raw_rect(0, 31, 100, 29))
                square, server = self.read(100, 60, x, y, [reply])
                self.assertEqual(square.summary(), {"w": w, "h": h, "x0": x0, "y0": y0})
                self.assertEqual(bytes(square.pixels), expected_square(x0, y0, w, h))
                self.assertEqual(server.update_requests, [("update", 0, x0, y0, w, h)])

    def test_an_update_that_leaves_part_of_the_square_unset_fails(self):
        reply = update(raw_rect(60, 30, 80, 79))  # the square's last row is missing
        with self.assertRaisesRegex(RuntimeError, "did not cover the whole square"):
            self.read(200, 150, 100, 70, [reply])

    def test_another_encoding_fails(self):
        reply = update(struct.pack(">HHHHi", 60, 30, 80, 80, 16))  # ZRLE
        with self.assertRaisesRegex(RuntimeError, "unexpected encoding 16"):
            self.read(200, 150, 100, 70, [reply])

    def test_a_point_off_the_screen_fails(self):
        for x, y in ((100, 10), (10, 60), (-1, 10)):
            with self.subTest(x=x, y=y), self.assertRaisesRegex(RuntimeError, "outside"):
                self.probe.square_around(x, y, 100, 60)


class StillProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.still = load("rfb_still_probe", STILL_PROBE)

    def watch(self, replies, seconds: float = 0.6):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "still"
            summary, server = serve_pair(
                120, 100, replies, lambda sock: self.still.probe(sock, 60, 50, seconds, out)
            )
            files = out.with_suffix(".rgba").read_bytes(), out.with_suffix(".fb").read_bytes()
        return summary, server, files

    def test_no_pointer_event_and_the_latest_cursor_and_square_are_kept(self):
        first, latest = picture(3, 3, 1), picture(5, 2, 8)
        replies = [
            update(raw_rect(0, 0, 120, 100), vmware_rect(1, 1, 3, 3, first)),
            # The second update repaints part of the square (and beyond it) differently.
            update(raw_rect(70, 40, 40, 30, salt=99), vmware_rect(4, 0, 5, 2, latest)),
        ]
        summary, server, (rgba, fb) = self.watch(replies)
        self.assertEqual(server.pointer_events, [])
        self.assertEqual(server.encodings, CAPABLE)
        self.assertEqual(server.update_requests[0], ("update", 0, 0, 0, 120, 100))
        self.assertTrue(
            all(event == ("update", 1, 0, 0, 120, 100) for event in server.update_requests[1:]),
            server.update_requests,
        )
        self.assertEqual(
            summary,
            {"w": 5, "h": 2, "hotx": 4, "hoty": 0, "encoding": "vmware", "cursor_updates": 2,
             "fb": {"w": 80, "h": 80, "x0": 20, "y0": 10}},
        )  # fmt: skip
        self.assertEqual(rgba, latest)

        def salt_at(x, y):
            return 99 if 70 <= x < 110 and 40 <= y < 70 else 0

        self.assertEqual(fb, expected_square(20, 10, 80, 80, salt_at))

    def test_an_empty_latest_cursor_is_written_empty(self):
        replies = [
            update(raw_rect(0, 0, 120, 100), vmware_rect(0, 0, 2, 2, picture(2, 2, 3))),
            update(vmware_rect(0, 0, 0, 0, b"")),
        ]
        summary, _server, (rgba, _fb) = self.watch(replies)
        self.assertEqual((summary["w"], summary["h"], summary["cursor_updates"]), (0, 0, 2))
        self.assertEqual(rgba, b"")

    def test_a_rich_cursor_is_kept_too(self):
        latest = picture(4, 4, 6)
        replies = [update(raw_rect(0, 0, 120, 100), rich_rect(2, 3, 4, 4, latest))]
        summary, _server, (rgba, _fb) = self.watch(replies)
        self.assertEqual(summary["encoding"], "rich")
        self.assertEqual((summary["hotx"], summary["hoty"]), (2, 3))
        self.assertEqual(rgba, latest)

    def test_a_screen_size_change_fails(self):
        replies = [update(struct.pack(">HHHHi", 0, 0, 1920, 1080, DESKTOP_SIZE))]
        with self.assertRaisesRegex(RuntimeError, "changed size from 120x100 to 1920x1080"):
            self.watch(replies)

    def test_no_update_covering_the_square_fails(self):
        with self.assertRaisesRegex(RuntimeError, "did not cover the whole square"):
            self.watch([update(raw_rect(0, 0, 120, 50))], seconds=0.3)


if __name__ == "__main__":
    unittest.main()
