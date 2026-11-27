"""Tests for tests/e2e/cursor_checks.py, the e2e checks on cursor pictures and screen squares.

The cursor pictures, the name rows and the composited screens are built here, independently
of the checks' code: a cursor is R, G, B, A bytes; a name row is "VCUR" (R = the byte,
G = B = 0, A = 255), a version pixel 1, one pixel per character and transparent padding; a
screen square is B, G, R, X bytes on a white page.
Run: python3 -m unittest discover -s tests
"""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKS = REPO_ROOT / "tests" / "e2e" / "cursor_checks.py"
CLEAR = (0, 0, 0, 0)
WHITE = (255, 255, 255)


def load_checks():
    spec = importlib.util.spec_from_file_location("cursor_checks", CHECKS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rgba_bytes(rows: list[list[tuple[int, int, int, int]]]) -> bytes:
    return b"".join(bytes(pixel) for row in rows for pixel in row)


def arrow(margin_left: int = 0, margin_top: int = 0, extra_right: int = 0) -> list[list[tuple]]:
    """A 5x6 arrow-like picture with varied colors and alphas, inside transparent margins."""
    shape = [
        "X....",
        "XX...",
        "XoX..",
        "XooX.",
        "XoooX",
        "XX.XX",
    ]
    rows = [[CLEAR] * (margin_left + 5 + extra_right) for _ in range(margin_top)]
    for y, line in enumerate(shape):
        row = [CLEAR] * margin_left
        for x, c in enumerate(line):
            if c == "X":
                row.append((10 + x, 20 + y, 30, 255))
            elif c == "o":
                row.append((200, 100 + x * 10, 50 + y, 96 + 40 * x))
            else:
                row.append(CLEAR)
        rows.append(row + [CLEAR] * extra_right)
    return rows


def name_row(name: str, width: int) -> list[tuple]:
    pixels = [(c, 0, 0, 255) for c in b"VCUR"] + [(1, 0, 0, 255)]
    pixels += [(ord(c), 0, 0, 255) for c in name]
    assert len(pixels) <= width
    return pixels + [CLEAR] * (width - len(pixels))


def cursor(rows: list[list[tuple]], hotx: int, hoty: int) -> tuple[dict, bytes]:
    h = len(rows)
    w = len(rows[0]) if rows else 0
    return {"w": w, "h": h, "hotx": hotx, "hoty": hoty, "encoding": "vmware"}, rgba_bytes(rows)


def with_row(rows: list[list[tuple]], name: str) -> list[list[tuple]]:
    """ROWS made wide enough for NAME's row (transparent columns on the right), plus the row."""
    width = max(len(rows[0]), 5 + len(name))
    padded = [row + [CLEAR] * (width - len(row)) for row in rows]
    return padded + [name_row(name, width)]


class Square:
    """A white screen square (B, G, R, X bytes) at (x0, y0) on the screen."""

    def __init__(self, x0: int, y0: int, w: int, h: int) -> None:
        self.x0, self.y0, self.w, self.h = x0, y0, w, h
        self.rgb = [[WHITE] * w for _ in range(h)]

    def info(self) -> dict:
        return {"w": self.w, "h": self.h, "x0": self.x0, "y0": self.y0}

    def set(self, screen_x: int, screen_y: int, rgb: tuple[int, int, int]) -> None:
        self.rgb[screen_y - self.y0][screen_x - self.x0] = rgb

    def bytes(self) -> bytes:
        return b"".join(bytes((b, g, r, 0)) for row in self.rgb for r, g, b in row)

    def draw(self, rows, left: int, top: int, premultiplied: bool, error: int = 0) -> int:
        """Composite ROWS over the square with its top left corner at screen (left, top).

        Each channel is offset by ERROR (clamped to 0..255). Returns how many pixels of the
        picture with alpha > 0 fell inside the square.
        """
        inside = 0
        for y, row in enumerate(rows):
            for x, (r, g, b, a) in enumerate(row):
                sx, sy = left + x, top + y
                if a == 0 or not (0 <= sx - self.x0 < self.w and 0 <= sy - self.y0 < self.h):
                    continue
                inside += 1
                background = 255 * (1 - a / 255)
                if premultiplied:
                    # The picture's colors are taken as already multiplied by alpha.
                    out = [min(255, c + background) for c in (r, g, b)]
                else:
                    out = [c * a / 255 + background for c in (r, g, b)]
                self.set(sx, sy, tuple(max(0, min(255, round(v) + error)) for v in out))
        return inside


def premultiply(rows):
    return [[(r * a // 255, g * a // 255, b * a // 255, a) for r, g, b, a in row] for row in rows]


class RowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checks = load_checks()

    def verdict(self, rows, hotx: int = 0, hoty: int = 0) -> str:
        return self.checks.row(*cursor(rows, hotx, hoty))

    def test_a_cursor_with_a_name_row_has_a_row(self):
        self.assertEqual(self.verdict(with_row(arrow(), "nwse-resize")), "row")
        self.assertEqual(self.verdict(with_row(arrow(2, 1), "default")), "row")

    def test_a_cursor_without_a_name_row_has_none(self):
        self.assertEqual(self.verdict(arrow()), "no-row")
        self.assertEqual(self.verdict(arrow(3, 2, 4)), "no-row")

    def test_the_magic_must_be_in_the_last_row(self):
        rows = with_row(arrow(), "text")
        rows = [rows[-1], *rows[:-1]]
        self.assertEqual(self.verdict(rows), "no-row")

    def test_magic_pixels_must_be_exact(self):
        cases = {
            "green not 0": (2, (ord("U"), 1, 0, 255)),
            "blue not 0": (0, (ord("V"), 0, 3, 255)),
            "alpha 254": (3, (ord("R"), 0, 0, 254)),
            "wrong letter": (1, (ord("c"), 0, 0, 255)),
        }
        for name, (index, pixel) in cases.items():
            with self.subTest(name):
                rows = with_row(arrow(), "pointer")
                rows[-1][index] = pixel
                self.assertEqual(self.verdict(rows), "no-row")

    def test_a_four_pixel_wide_cursor_can_hold_the_magic_but_three_cannot(self):
        magic = [(c, 0, 0, 255) for c in b"VCUR"]
        self.assertEqual(self.verdict([[(9, 9, 9, 255)] * 4, magic]), "row")
        self.assertEqual(self.verdict([[(9, 9, 9, 255)] * 3, magic[:3]]), "no-row")

    def test_an_empty_cursor_has_no_row(self):
        self.assertEqual(self.checks.row({"w": 0, "h": 0, "hotx": 0, "hoty": 0}, b""), "no-row")

    def test_pixels_that_do_not_match_the_size_are_an_error(self):
        info, rgba = cursor(arrow(), 0, 0)
        with self.assertRaises(ValueError):
            self.checks.row(info, rgba[:-4])


class CompareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checks = load_checks()

    def compare(self, capable, capable_hot, plain, plain_hot) -> str:
        return self.checks.compare(*cursor(capable, *capable_hot), *cursor(plain, *plain_hot))

    def test_the_same_picture_with_and_without_the_row_is_the_same(self):
        self.assertEqual(
            self.compare(with_row(arrow(), "default"), (1, 1), arrow(), (1, 1)), "same"
        )

    def test_different_crops_of_the_same_picture_are_the_same(self):
        # The capable picture has a transparent margin the plain one lacks (and is wider for
        # its row); the hotspot is at the same place on the arrow in both.
        capable = with_row(arrow(3, 2), "context-menu")
        self.assertEqual(self.compare(capable, (4, 3), arrow(), (1, 1)), "same")
        self.assertEqual(self.compare(with_row(arrow(), "help"), (0, 0), arrow(1, 1, 2), (1, 1)),
                         "same")  # fmt: skip

    def test_a_different_opaque_size_differs(self):
        plain = arrow(0, 0, 1)
        plain[0][5] = (1, 2, 3, 255)
        verdict = self.compare(with_row(arrow(), "default"), (0, 0), plain, (0, 0))
        self.assertEqual(verdict, "differs: opaque size (5, 6) vs (6, 6)")

    def test_a_different_hotspot_differs(self):
        verdict = self.compare(with_row(arrow(), "default"), (1, 1), arrow(), (2, 1))
        self.assertEqual(verdict, "differs: hotspot in crop (1, 1) vs (2, 1)")

    def test_different_pixels_differ(self):
        for name, pixel in {"color": (200, 101, 52, 136), "alpha": (200, 110, 52, 137)}.items():
            with self.subTest(name):
                plain = arrow()
                plain[2][1] = pixel
                verdict = self.compare(with_row(arrow(), "default"), (0, 0), plain, (0, 0))
                self.assertEqual(verdict, "differs: pixels")

    def test_empty_pictures(self):
        empty = []
        only_a_row = [name_row("none", 12)]
        transparent = [[CLEAR] * 12, name_row("none", 12)]
        self.assertEqual(self.compare(only_a_row, (0, 0), empty, (0, 0)), "same")
        self.assertEqual(self.compare(transparent, (0, 0), [[CLEAR] * 3], (0, 0)), "same")
        self.assertEqual(self.compare(empty, (0, 0), empty, (0, 0)), "same")
        self.assertEqual(
            self.compare(with_row(arrow(), "default"), (0, 0), empty, (0, 0)),
            "differs: capable box (0, 0, 5, 6), plain box None",
        )
        self.assertEqual(
            self.compare(only_a_row, (0, 0), arrow(), (0, 0)),
            "differs: capable box None, plain box (0, 0, 5, 6)",
        )


class FramebufferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checks = load_checks()

    def draw_marker(self, square: Square, x: int, y: int, text: bytes) -> None:
        for i, c in enumerate(text):
            square.set(x + i, y, (c, 0, 0))

    def test_a_white_square_with_a_cursor_on_it_is_clean(self):
        square = Square(100, 200, 30, 20)
        square.draw(arrow(), 105, 205, premultiplied=False)
        self.assertEqual(self.checks.framebuffer(square.info(), square.bytes()), "clean")

    def test_a_drawn_marker_is_found_with_its_position_and_text(self):
        square = Square(100, 200, 30, 20)
        self.draw_marker(square, 107, 213, b"VCUR\x01text")
        self.assertEqual(
            self.checks.framebuffer(square.info(), square.bytes()),
            "marker-drawn at (107,213): VCUR\\x01text",
        )

    def test_the_text_stops_at_a_pixel_that_is_not_a_character(self):
        square = Square(0, 0, 20, 3)
        self.draw_marker(square, 2, 1, b"VCUR\x01ab")
        square.set(9, 1, (ord("c"), 4, 0))  # G is not 0
        self.assertEqual(
            self.checks.framebuffer(square.info(), square.bytes()),
            "marker-drawn at (2,1): VCUR\\x01ab",
        )

    def test_a_marker_at_the_right_edge_is_found(self):
        square = Square(40, 50, 10, 2)
        self.draw_marker(square, 46, 51, b"VCUR")
        self.assertEqual(
            self.checks.framebuffer(square.info(), square.bytes()), "marker-drawn at (46,51): VCUR"
        )

    def test_magic_bytes_that_are_not_pure_red_are_clean(self):
        square = Square(0, 0, 20, 3)
        self.draw_marker(square, 2, 1, b"VCUR\x01ab")
        square.set(4, 1, (ord("U"), 0, 1))
        self.assertEqual(self.checks.framebuffer(square.info(), square.bytes()), "clean")

    def test_magic_bytes_in_a_column_are_clean(self):
        square = Square(0, 0, 5, 6)
        for i, c in enumerate(b"VCUR"):
            square.set(2, 1 + i, (c, 0, 0))
        self.assertEqual(self.checks.framebuffer(square.info(), square.bytes()), "clean")


class DrawnTests(unittest.TestCase):
    """The pointer is at (120, 230); the plain cursor's hotspot is (1, 2)."""

    @classmethod
    def setUpClass(cls):
        cls.checks = load_checks()

    def verdict(self, square: Square, rows, px: int = 120, py: int = 230) -> str:
        info, rgba = cursor(rows, 1, 2)
        return self.checks.drawn(square.info(), square.bytes(), info, rgba, px, py)

    def test_a_cursor_drawn_with_straight_alpha_is_ok(self):
        square = Square(80, 190, 80, 80)
        inside = square.draw(arrow(), 119, 228, premultiplied=False)
        self.assertEqual(
            self.verdict(square, arrow()), f"drawn-ok (max error 0, {inside} picture pixels)"
        )

    def test_a_cursor_drawn_with_premultiplied_alpha_is_ok(self):
        picture = premultiply(arrow())
        square = Square(80, 190, 80, 80)
        inside = square.draw(picture, 119, 228, premultiplied=True)
        self.assertEqual(
            self.verdict(square, picture), f"drawn-ok (max error 0, {inside} picture pixels)"
        )
        # The same screen does not match the picture under the other model.
        straight = Square(80, 190, 80, 80)
        straight.draw(picture, 119, 228, premultiplied=False)
        self.assertNotEqual(straight.bytes(), square.bytes())

    def test_small_errors_are_tolerated_and_large_ones_are_not(self):
        for error, ok in ((8, True), (-8, True), (9, False)):
            with self.subTest(error=error):
                square = Square(80, 190, 80, 80)
                square.draw(arrow(), 119, 228, premultiplied=False, error=error)
                verdict = self.verdict(square, arrow())
                if ok:
                    self.assertTrue(
                        verdict.startswith(f"drawn-ok (max error {abs(error)},"), verdict
                    )
                else:
                    self.assertTrue(verdict.startswith("drawn-bad: picture pixels differ"), verdict)

    def test_a_shifted_picture_is_bad(self):
        for dx, dy in ((1, 0), (0, 1), (-1, -1)):
            with self.subTest(dx=dx, dy=dy):
                square = Square(80, 190, 80, 80)
                square.draw(arrow(), 119 + dx, 228 + dy, premultiplied=False)
                self.assertTrue(self.verdict(square, arrow()).startswith("drawn-bad: "))

    def test_extra_non_white_pixels_are_bad(self):
        square = Square(80, 190, 80, 80)
        square.draw(arrow(), 119, 228, premultiplied=False)
        square.set(150, 200, (254, 255, 255))
        square.set(81, 268, (0, 0, 0))
        self.assertEqual(
            self.verdict(square, arrow()),
            "drawn-bad: 2 non-white pixels outside the cursor picture (max error 0)",
        )

    def test_a_drawn_name_row_is_bad(self):
        # The capable picture (with its row) drawn where the plain one should be.
        square = Square(80, 190, 80, 80)
        square.draw(with_row(arrow(), "default"), 119, 228, premultiplied=False)
        self.assertTrue(
            self.verdict(square, arrow()).startswith("drawn-bad: 12 non-white pixels outside")
        )

    def test_a_picture_outside_the_square_is_bad(self):
        square = Square(80, 190, 80, 80)
        self.assertEqual(
            self.verdict(square, arrow(), px=300, py=230),
            "drawn-bad: the cursor picture falls outside the square",
        )

    def test_a_picture_partly_outside_the_square_is_checked_where_it_is_inside(self):
        square = Square(80, 190, 80, 80)
        inside = square.draw(arrow(), 157, 228, premultiplied=False)
        self.assertTrue(0 < inside < 19, inside)  # the arrow has 19 visible pixels
        self.assertEqual(
            self.verdict(square, arrow(), px=158, py=230),
            f"drawn-ok (max error 0, {inside} picture pixels)",
        )

    def test_an_empty_plain_cursor_is_bad(self):
        square = Square(80, 190, 80, 80)
        self.assertEqual(
            self.checks.drawn(square.info(), square.bytes(), {"w": 0, "h": 0, "hotx": 0,
                              "hoty": 0}, b"", 120, 230),
            "drawn-bad: the plain cursor is empty",
        )  # fmt: skip


class CommandLineTests(unittest.TestCase):
    def run_checks(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", str(CHECKS), *args],
            capture_output=True, text=True, timeout=30, check=False,
        )  # fmt: skip

    def test_each_mode_prints_its_verdict(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            cap_info, cap_rgba = cursor(with_row(arrow(), "default"), 1, 2)
            plain_info, plain_rgba = cursor(arrow(), 1, 2)
            square = Square(80, 190, 80, 80)
            square.draw(arrow(), 119, 228, premultiplied=False)
            (folder / "cap.rgba").write_bytes(cap_rgba)
            (folder / "plain.rgba").write_bytes(plain_rgba)
            (folder / "sq.fb").write_bytes(square.bytes())
            cap, plain, fb = (str(folder / n) for n in ("cap.rgba", "plain.rgba", "sq.fb"))
            cap_json, plain_json = json.dumps(cap_info), json.dumps(plain_info)
            fb_json = json.dumps(square.info())
            cases = [
                (["row", cap_json, cap], "row"),
                (["row", plain_json, plain], "no-row"),
                (["compare", cap_json, cap, plain_json, plain], "same"),
                (["framebuffer", fb_json, fb], "clean"),
                (["drawn", fb_json, fb, plain_json, plain, "120", "230"], "drawn-ok (max error 0"),
            ]
            for args, expected in cases:
                with self.subTest(mode=args[0], expected=expected):
                    result = self.run_checks(*args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(result.stdout.startswith(expected), result.stdout)
                    self.assertEqual(result.stdout.count("\n"), 1)
            mismatch = self.run_checks("row", json.dumps({**cap_info, "w": 9}), cap)
            self.assertEqual(mismatch.returncode, 2)
            self.assertIn("ValueError: the cursor has", mismatch.stderr)

    def test_wrong_arguments_print_the_usage(self):
        for args in ([], ["glyph", "{}", "x"], ["row", "{}"], ["drawn", "{}", "f", "{}", "f", "1"],
                     ["row", "not json", "/nonexistent"], ["row", "{}", "/nonexistent"]):  # fmt: skip
            with self.subTest(args=args):
                result = self.run_checks(*args)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn(
                    "Usage: cursor_checks.py row|compare|framebuffer|drawn", result.stderr
                )
                self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
