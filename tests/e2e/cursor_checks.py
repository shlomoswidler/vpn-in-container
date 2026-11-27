#!/usr/bin/env python3
"""Check the cursors and screens read by rfb_cursor_probe.py and rfb_still_probe.py.

The image's VNC server (Xvnc) gives a client that advertises the viewer cursor
encoding (-524289) cursor pictures whose last row carries the cursor's CSS
name: the pixels "VCUR" (R = the byte, G = B = 0, A = 255), a version pixel,
one pixel per character, then transparent padding. A client that does not
advertise it must get the same picture without that row, and a cursor the
server draws into the screen itself must never show the row. These checks
compare pictures only; reading the name out of the row is left to the image's
own decoder (tests/e2e/decode.mjs).

Each mode prints one verdict line:
  row '<probe JSON>' RGBA
      "row" if the cursor's last row starts with the VCUR magic in its first
      four pixels, else "no-row" (an empty cursor is "no-row").
  compare '<capable JSON>' CAPABLE_RGBA '<plain JSON>' PLAIN_RGBA
      Whether the plain client's picture is the capable client's picture with
      its last row removed: both are cropped to their opaque pixels and the
      hotspots compared relative to the crop. "same" or "differs: <why>".
  framebuffer '<fb JSON>' FB
      Searches the screen square (B, G, R, X bytes) for the VCUR magic drawn
      as pixels (R = the byte, G = B = 0) in a horizontal run. "clean", or
      "marker-drawn at (x,y): VCUR\\xNN<text>" with the screen position of
      the run, its version byte and the printable characters after it.
  drawn '<fb JSON>' FB '<plain cursor JSON>' PLAIN_RGBA X Y
      The square (on a white page) around pointer (X, Y) must show the plain
      cursor picture composited at (X - hotx, Y - hoty), with straight or
      premultiplied alpha, every channel within 8 of the expected value, and
      nothing else that is not white. "drawn-ok (max error N, M picture
      pixels)" or "drawn-bad: <why>".
The JSON arguments are the probes' summaries: a cursor's {"w", "h", "hotx",
"hoty"} (R, G, B, A bytes in RGBA) and a square's {"w", "h", "x0", "y0"}.

Usage: cursor_checks.py row|compare|framebuffer|drawn ARGS...
Exit status: 0 when a verdict was printed (the verdict says whether the check
passed), 2 for a usage error or input that does not match its summary.
"""

import json
import sys
from pathlib import Path

MAGIC = b"VCUR"
WHITE = (255, 255, 255)
TOLERANCE = 8


def check_size(info: dict, data: bytes, what: str) -> None:
    """Raise ValueError unless DATA holds INFO's w x h pixels of 4 bytes."""
    expected = info["w"] * info["h"] * 4
    if len(data) != expected:
        raise ValueError(f"{what} has {len(data)} bytes, not {info['w']}x{info['h']}x4")


def row(info: dict, rgba: bytes) -> str:
    """Return "row" if the cursor's last row starts with the VCUR magic, else "no-row"."""
    check_size(info, rgba, "the cursor")
    w, h = info["w"], info["h"]
    if w < len(MAGIC) or h == 0:
        return "no-row"
    last = rgba[(h - 1) * w * 4 :]
    for i, byte in enumerate(MAGIC):
        if last[i * 4 : i * 4 + 4] != bytes((byte, 0, 0, 255)):
            return "no-row"
    return "row"


def opaque_box(rgba: bytes, w: int, h: int) -> tuple[int, int, int, int] | None:
    """(left, top, right, bottom) of the pixels whose alpha is not 0; None if none."""
    points = [divmod(i, w) for i in range(w * h) if rgba[i * 4 + 3] != 0]
    if not points:
        return None
    ys = [y for y, _ in points]
    xs = [x for _, x in points]
    return min(xs), min(ys), max(xs) + 1, max(ys) + 1


def crop(rgba: bytes, w: int, box: tuple[int, int, int, int]) -> bytes:
    left, top, right, bottom = box
    return b"".join(rgba[(y * w + left) * 4 : (y * w + right) * 4] for y in range(top, bottom))


def compare(cap: dict, cap_rgba: bytes, plain: dict, plain_rgba: bytes) -> str:
    """Return "same" if PLAIN is CAP without its last row (opaque crops), else "differs: ..."."""
    check_size(cap, cap_rgba, "the capable cursor")
    check_size(plain, plain_rgba, "the plain cursor")
    cw, ch = cap["w"], cap["h"]
    picture = cap_rgba[: cw * max(0, ch - 1) * 4]
    cbox = opaque_box(picture, cw, ch - 1) if ch > 1 else None
    pbox = opaque_box(plain_rgba, plain["w"], plain["h"])
    if cbox is None and pbox is None:
        return "same"
    if cbox is None or pbox is None:
        return f"differs: capable box {cbox}, plain box {pbox}"
    csize = (cbox[2] - cbox[0], cbox[3] - cbox[1])
    psize = (pbox[2] - pbox[0], pbox[3] - pbox[1])
    if csize != psize:
        return f"differs: opaque size {csize} vs {psize}"
    chot = (cap["hotx"] - cbox[0], cap["hoty"] - cbox[1])
    phot = (plain["hotx"] - pbox[0], plain["hoty"] - pbox[1])
    if chot != phot:
        return f"differs: hotspot in crop {chot} vs {phot}"
    if crop(picture, cw, cbox) != crop(plain_rgba, plain["w"], pbox):
        return "differs: pixels"
    return "same"


def fb_rgb(fb: bytes, w: int, x: int, y: int) -> tuple[int, int, int]:
    """The (R, G, B) of pixel (x, y) of a B, G, R, X square W pixels wide."""
    b, g, r = fb[(y * w + x) * 4 : (y * w + x) * 4 + 3]
    return r, g, b


def framebuffer(info: dict, fb: bytes) -> str:
    """Return "clean", or where and what the VCUR magic drawn as pixels is."""
    check_size(info, fb, "the square")
    w, h = info["w"], info["h"]
    for y in range(h):
        for x in range(w - len(MAGIC) + 1):
            if all(fb_rgb(fb, w, x + i, y) == (c, 0, 0) for i, c in enumerate(MAGIC)):
                return f"marker-drawn at ({info['x0'] + x},{info['y0'] + y}): " + marker_text(
                    fb, w, x + len(MAGIC), y
                )
    return "clean"


def marker_text(fb: bytes, w: int, x: int, y: int) -> str:
    """VCUR, then the version byte and the printable characters drawn from (x, y) on."""
    text = "VCUR"
    if x >= w:
        return text
    version, g, b = fb_rgb(fb, w, x, y)
    if g or b:
        return text
    text += f"\\x{version:02x}"
    for i in range(x + 1, w):
        r, g, b = fb_rgb(fb, w, i, y)
        if g or b or not 0x20 <= r <= 0x7E:
            break
        text += chr(r)
    return text


def composited(color: tuple[int, int, int], a: int) -> dict[str, list[int]]:
    """COLOR with alpha A over white, as straight and as premultiplied alpha."""
    over = 255 * (255 - a) / 255
    return {
        "straight": [round(c * a / 255 + over) for c in color],
        "premultiplied": [min(255, round(c + over)) for c in color],
    }


def drawn(info: dict, fb: bytes, plain: dict, rgba: bytes, px: int, py: int) -> str:
    """Whether the square shows the plain cursor at pointer (px, py) on white, and nothing else."""
    check_size(info, fb, "the square")
    check_size(plain, rgba, "the plain cursor")
    w, h, x0, y0 = info["w"], info["h"], info["x0"], info["y0"]
    cw, ch = plain["w"], plain["h"]
    if cw == 0 or ch == 0:
        return "drawn-bad: the plain cursor is empty"
    left, top = px - plain["hotx"] - x0, py - plain["hoty"] - y0
    errors = {"straight": 0, "premultiplied": 0}
    outside = 0
    covered = 0
    for y in range(h):
        for x in range(w):
            got = fb_rgb(fb, w, x, y)
            cx, cy = x - left, y - top
            a = 0
            if 0 <= cx < cw and 0 <= cy < ch:
                o = (cy * cw + cx) * 4
                r, g, b, a = rgba[o : o + 4]
            if a == 0:
                if got != WHITE:
                    outside += 1
                continue
            covered += 1
            for model, expected in composited((r, g, b), a).items():
                error = max(abs(e - v) for e, v in zip(expected, got, strict=True))
                errors[model] = max(errors[model], error)
    best = min(errors.values())
    if covered == 0:
        return "drawn-bad: the cursor picture falls outside the square"
    if outside:
        return (
            f"drawn-bad: {outside} non-white pixels outside the cursor picture (max error {best})"
        )
    if best > TOLERANCE:
        return f"drawn-bad: picture pixels differ (max error {errors})"
    return f"drawn-ok (max error {best}, {covered} picture pixels)"


def verdict(argv: list[str]) -> str:
    """The verdict line for a command line; raises ValueError for a usage error."""
    mode, args = (argv[0], argv[1:]) if argv else ("", [])
    counts = {"row": 2, "compare": 4, "framebuffer": 2, "drawn": 6}
    if mode not in counts:
        raise ValueError(f"unknown mode {mode!r}")
    if len(args) != counts[mode]:
        raise ValueError(f"{mode} takes {counts[mode]} arguments")
    if mode == "row":
        return row(json.loads(args[0]), Path(args[1]).read_bytes())
    if mode == "compare":
        return compare(
            json.loads(args[0]),
            Path(args[1]).read_bytes(),
            json.loads(args[2]),
            Path(args[3]).read_bytes(),
        )
    if mode == "framebuffer":
        return framebuffer(json.loads(args[0]), Path(args[1]).read_bytes())
    return drawn(
        json.loads(args[0]),
        Path(args[1]).read_bytes(),
        json.loads(args[2]),
        Path(args[3]).read_bytes(),
        int(args[4]),
        int(args[5]),
    )


def main(argv: list[str]) -> int:
    try:
        line = verdict(argv)
    except (ValueError, KeyError, TypeError, OSError) as err:
        print(f"{type(err).__name__}: {err}\n{__doc__}", file=sys.stderr)
        return 2
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
