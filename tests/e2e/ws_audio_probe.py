#!/usr/bin/env python3
"""Check the audio stream the web UI plays: its format, its rate and what it carries.

With WEB_AUDIO=1 the image's recorder (/opt/base/bin/audiorecorder, built from
jlesage/docker-baseimage-gui's src/audiorecorder/audiorecorder-pulse.cpp) writes what Firefox
plays to /tmp/vnc-audio.sock as a framed stream, and nginx relays its bytes as WebSocket messages
on /websockify-audio, which the web UI's PCMPlayer (/opt/noVNC/app/pcm-player.min.js) decodes:
  - a 12-byte stream header: "PCM1", the sample rate (u32 LE, 48000), the channels (u8, 2), the
    sample format (u8, 1 = s16le) and 2 reserved bytes;
  - then records: a type (u8), a payload length (u32 LE) and the payload. Type 0 is PCM: signed
    16-bit little-endian samples, the channels interleaved, left first (the player drops a
    record that is not whole frames). Type 1 is a gap: a u32 LE count of frames of silence that
    were not sent (the player advances its clock by that much, so the listener hears silence).
    The recorder sends a gap instead of PCM once every sample has stayed within +-64 of zero for
    100 ms, and for a hole in what PulseAudio hands it.
Message boundaries are arbitrary: a record can span messages, and the player joins them.

What the listener hears is the stream's timeline: its PCM frames, with each gap's frames as
silence. The checks run on that timeline, so a dropout sent as a gap counts as silence.

`ws` mode connects as the web UI does (subprotocol "binary"), reads for SECONDS and checks:
  - the format: the header, as above, then only whole records of a known type, PCM records of
    whole frames, gap records of 4 bytes (a capture may end inside a record)
  - the rate: the timeline's frames per second, 48,000 to within 15 %, measured from the first
    message that completes a record to the last (stream_summary)
  - the content, per EXPECT:
    "silence": both channels' RMS over the timeline below 1e-4 (full scale is 1)
    "tone:LEFT_HZ,RIGHT_HZ": over the timeline's last second, no gap, and on each channel the
      spectrum's peak within 10 Hz of that channel's frequency, at least half the signal's
      energy at that frequency, and an RMS within a factor of 2 of a 0.25 amplitude sine's
      (tests/e2e/audio-page.html)
`raw` mode checks FILE, a capture of the recorder's socket (the step before nginx; a fresh
connection starts with the header), the same way; its rate is not checked, since the capture's
length is not known exactly.

Prints a JSON summary; "problems" lists every check that failed. Exit status 0 when there is
none, 1 when there is, 2 for a usage error.

Usage: ws_audio_probe.py ws HOST PORT SECONDS EXPECT
       ws_audio_probe.py raw FILE EXPECT
"""

import base64
import cmath
import hashlib
import json
import math
import os
import socket
import struct
import sys
import time

PATH = "/websockify-audio"
SUBPROTOCOL = "binary"
# RFC 6455, section 1.3: the server proves it read the key by hashing it with this.
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA
DATA_OPCODES = (OPCODE_CONTINUATION, OPCODE_TEXT, OPCODE_BINARY)
CONTROL_OPCODES = (OPCODE_CLOSE, OPCODE_PING, OPCODE_PONG)

# The stream's format (the recorder's make_header, fill_pcm_record and fill_gap_record; the
# player's parseRx).
MAGIC = b"PCM1"
STREAM_HEADER = struct.Struct("<4sIBBH")  # magic, rate, channels, format, reserved
RECORD_HEADER = struct.Struct("<BI")  # type, payload length
FORMAT_S16LE = 1
RECORD_PCM = 0
RECORD_GAP = 1
GAP_PAYLOAD = struct.Struct("<I")  # frames of silence
# The player stops at a longer record (MAX_RECORD_BYTES in pcm-player.js).
MAX_RECORD_BYTES = 1024 * 1024
RATE = 48000
CHANNELS = 2
SAMPLE_BYTES = 2
FRAME_BYTES = CHANNELS * SAMPLE_BYTES
# The probe reads a few seconds: a stream that stands for more than this (in its gaps) is
# refused, which also keeps the timeline small.
MAX_TIMELINE_FRAMES = 60 * RATE
RATE_TOLERANCE = 0.15
SILENCE_RMS = 1e-4
TONE_AMPLITUDE = 0.25
TONE_RMS = TONE_AMPLITUDE / math.sqrt(2)
RMS_FACTOR = 2.0
PEAK_TOLERANCE_HZ = 10.0
MIN_TONE_FRACTION = 0.5
# The peak search: a Hann-windowed FFT of the last FFT_SIZE frames (5.9 Hz bins at 48 kHz).
FFT_SIZE = 8192
CONNECT_TIMEOUT_S = 10


class ProtocolError(Exception):
    """The server broke the WebSocket protocol (RFC 6455)."""


class StreamError(Exception):
    """The audio stream is not in the recorder's framed format (the module docstring)."""


def accept_key(key: str) -> str:
    """The Sec-WebSocket-Accept value a server must answer KEY with."""
    digest = hashlib.sha1((key + WEBSOCKET_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def check_handshake(response: bytes, key: str) -> None:
    """Raise ProtocolError unless RESPONSE (the head, up to the blank line) accepts KEY."""
    lines = response.decode("iso-8859-1").split("\r\n")
    status = lines[0].split(" ", 2)
    if len(status) < 2 or status[1] != "101":
        raise ProtocolError(f"expected 101 Switching Protocols, got {lines[0]!r}")
    headers = {}
    for line in lines[1:]:
        if line:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
    if headers.get("upgrade", "").lower() != "websocket":
        raise ProtocolError(f"Upgrade is {headers.get('upgrade')!r}, not websocket")
    if headers.get("sec-websocket-accept") != accept_key(key):
        raise ProtocolError(f"wrong Sec-WebSocket-Accept {headers.get('sec-websocket-accept')!r}")
    if headers.get("sec-websocket-protocol") != SUBPROTOCOL:
        raise ProtocolError(
            f"subprotocol {headers.get('sec-websocket-protocol')!r}, not {SUBPROTOCOL!r}"
        )


def encode_client_frame(opcode: int, payload: bytes, mask: bytes) -> bytes:
    """A final client frame: clients must mask every frame with a 4-byte MASK (RFC 6455 5.3)."""
    length = len(payload)
    if length < 126:
        head = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
    elif length < 1 << 16:
        head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def parse_frame(buffer: bytes, offset: int = 0) -> tuple[tuple[bool, int, bytes], int] | None:
    """The server frame at OFFSET in BUFFER as ((fin, opcode, payload), next offset).

    None if the frame is not complete yet. Raises ProtocolError for what a server must not
    send: a masked frame, reserved bits, an unknown opcode, or a fragmented or oversized
    control frame.
    """
    if len(buffer) - offset < 2:
        return None
    first, second = buffer[offset], buffer[offset + 1]
    fin, opcode, length = bool(first & 0x80), first & 0x0F, second & 0x7F
    if first & 0x70:
        raise ProtocolError(f"reserved bits set: {first:#04x}")
    if second & 0x80:
        raise ProtocolError("the server masked a frame")
    if opcode not in DATA_OPCODES + CONTROL_OPCODES:
        raise ProtocolError(f"unknown opcode {opcode:#x}")
    position = offset + 2
    if length == 126:
        if len(buffer) - position < 2:
            return None
        (length,) = struct.unpack_from("!H", buffer, position)
        position += 2
    elif length == 127:
        if len(buffer) - position < 8:
            return None
        (length,) = struct.unpack_from("!Q", buffer, position)
        position += 8
    if opcode in CONTROL_OPCODES and (not fin or length > 125):
        raise ProtocolError(f"control frame {opcode:#x}: fin={fin} length={length}")
    if len(buffer) - position < length:
        return None
    return (fin, opcode, bytes(buffer[position : position + length])), position + length


class MessageReader:
    """Turns the bytes a server sends into messages, joining fragmented ones."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.fragments: list[bytes] = []
        self.fragment_opcode: int | None = None

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        """The complete messages (opcode, payload) and control frames DATA finishes."""
        self.buffer += data
        events = []
        offset = 0
        while (parsed := parse_frame(self.buffer, offset)) is not None:
            (fin, opcode, payload), offset = parsed
            if opcode in CONTROL_OPCODES:
                events.append((opcode, payload))
                continue
            if opcode == OPCODE_CONTINUATION:
                if self.fragment_opcode is None:
                    raise ProtocolError("a continuation frame without a message to continue")
            elif self.fragment_opcode is not None:
                raise ProtocolError("a new message before the fragmented one ended")
            else:
                self.fragment_opcode = opcode
            self.fragments.append(payload)
            if fin:
                events.append((self.fragment_opcode, b"".join(self.fragments)))
                self.fragments, self.fragment_opcode = [], None
        del self.buffer[:offset]
        return events


def capture(host: str, port: int, seconds: float) -> list[tuple[float, bytes]]:
    """Each binary message the server sends in SECONDS, with its arrival time (monotonic s)."""
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    request = (
        f"GET {PATH} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
        f"Sec-WebSocket-Protocol: {SUBPROTOCOL}\r\n\r\n"
    )
    messages = []
    with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S) as sock:
        sock.sendall(request.encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                raise ProtocolError(
                    f"the server closed the connection during the handshake: {head!r}"
                )
            head += chunk
        head, _, rest = head.partition(b"\r\n\r\n")
        check_handshake(head, key)
        reader = MessageReader()
        pending = reader.feed(rest)
        deadline = time.monotonic() + seconds
        while True:
            for opcode, payload in pending:
                if opcode == OPCODE_BINARY:
                    messages.append((time.monotonic(), payload))
                elif opcode == OPCODE_PING:
                    sock.sendall(encode_client_frame(OPCODE_PONG, payload, os.urandom(4)))
                elif opcode == OPCODE_CLOSE:
                    raise ProtocolError(f"the server closed the stream: {payload!r}")
                elif opcode == OPCODE_TEXT:
                    raise ProtocolError(f"a text message on a binary stream: {payload[:40]!r}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(remaining)
            try:
                data = sock.recv(65536)
            except TimeoutError:
                break
            if not data:
                raise ProtocolError("the server closed the connection")
            pending = reader.feed(data)
        sock.sendall(encode_client_frame(OPCODE_CLOSE, struct.pack("!H", 1000), os.urandom(4)))
    return messages


def parse_stream(data: bytes) -> tuple[dict, list[tuple[int, bytes | int]], int]:
    """DATA's stream header, its whole records, and how many bytes trail the last of them.

    Each record is (RECORD_PCM, its samples) or (RECORD_GAP, its frames); the trailing bytes are
    a record the capture cut off. Raises StreamError for what the recorder does not send: no
    header or a header other than 48 kHz s16le stereo, an unknown record type, PCM that is not
    whole frames, a gap whose payload is not 4 bytes, or a record over MAX_RECORD_BYTES.
    """
    if len(data) < STREAM_HEADER.size:
        raise StreamError(f"{len(data)} byte(s), less than the {STREAM_HEADER.size}-byte header")
    magic, rate, channels, sample_format, _reserved = STREAM_HEADER.unpack_from(data)
    if magic != MAGIC:
        raise StreamError(f"no {MAGIC.decode()} header: starts {data[: STREAM_HEADER.size].hex()}")
    header = {"rate": rate, "channels": channels, "format": sample_format}
    wrong = [
        f"{name} {header[name]}, not {expected}"
        for name, expected in (("rate", RATE), ("channels", CHANNELS), ("format", FORMAT_S16LE))
        if header[name] != expected
    ]
    if wrong:
        raise StreamError("header: " + ", ".join(wrong))
    records: list[tuple[int, bytes | int]] = []
    offset = STREAM_HEADER.size
    while len(data) - offset >= RECORD_HEADER.size:
        kind, length = RECORD_HEADER.unpack_from(data, offset)
        where = f"record {len(records)} (byte {offset})"
        if kind not in (RECORD_PCM, RECORD_GAP):
            raise StreamError(f"{where}: unknown type {kind}")
        if length > MAX_RECORD_BYTES:
            raise StreamError(f"{where}: {length} bytes, over {MAX_RECORD_BYTES}")
        if kind == RECORD_PCM and length % FRAME_BYTES:
            raise StreamError(
                f"{where}: {length} bytes of PCM, not whole {FRAME_BYTES}-byte frames"
            )
        if kind == RECORD_GAP and length != GAP_PAYLOAD.size:
            raise StreamError(f"{where}: a gap of {length} bytes, not {GAP_PAYLOAD.size}")
        end = offset + RECORD_HEADER.size + length
        if end > len(data):
            break
        payload = data[offset + RECORD_HEADER.size : end]
        records.append((kind, GAP_PAYLOAD.unpack(payload)[0] if kind == RECORD_GAP else payload))
        offset = end
    return header, records, len(data) - offset


def timeline(records: list[tuple[int, bytes | int]]) -> tuple[bytes, list[tuple[int, int]]]:
    """What the listener hears from RECORDS, as PCM: each PCM record's samples, and each gap's
    frames as zeros (the player advances its clock over a gap); and each gap as (its first
    frame in that PCM, its frames). Raises StreamError past MAX_TIMELINE_FRAMES."""
    parts, gaps, frames = [], [], 0
    for kind, payload in records:
        count = payload if kind == RECORD_GAP else len(payload) // FRAME_BYTES
        if frames + count > MAX_TIMELINE_FRAMES:
            raise StreamError(f"over {MAX_TIMELINE_FRAMES} frames of sound in a short capture")
        if kind == RECORD_GAP:
            gaps.append((frames, count))
            parts.append(bytes(count * FRAME_BYTES))
        else:
            parts.append(payload)
        frames += count
    return b"".join(parts), gaps


def record_ends(records: list[tuple[int, bytes | int]]) -> list[tuple[int, int]]:
    """For each of RECORDS (parsed from the start of a stream), the stream offset at which it
    ends and the timeline frames up to its end."""
    ends, offset, frames = [], STREAM_HEADER.size, 0
    for kind, payload in records:
        offset += RECORD_HEADER.size + (GAP_PAYLOAD.size if kind == RECORD_GAP else len(payload))
        frames += payload if kind == RECORD_GAP else len(payload) // FRAME_BYTES
        ends.append((offset, frames))
    return ends


def decode(pcm: bytes) -> tuple[list[float], list[float]]:
    """The left and right channels of PCM (whole frames only), scaled to [-1, 1)."""
    frames = len(pcm) // FRAME_BYTES
    samples = struct.unpack(f"<{frames * CHANNELS}h", pcm[: frames * FRAME_BYTES])
    return [s / 32768 for s in samples[0::2]], [s / 32768 for s in samples[1::2]]


def rms(samples: list[float]) -> float:
    return math.sqrt(sum(x * x for x in samples) / len(samples)) if samples else 0.0


def tone_fraction(samples: list[float], hz: float, rate: int = RATE) -> float:
    """The share of SAMPLES' energy at HZ (Goertzel): 1 for a sine of whole cycles, 0 for silence."""
    energy = sum(x * x for x in samples)
    if energy == 0:
        return 0.0
    coefficient = 2 * math.cos(2 * math.pi * hz / rate)
    s1 = s2 = 0.0
    for x in samples:
        s1, s2 = x + coefficient * s1 - s2, s1
    power = s1 * s1 + s2 * s2 - coefficient * s1 * s2
    return 2 * power / (len(samples) * energy)


def fft(values: list[complex]) -> list[complex]:
    """Iterative radix-2 FFT; len(VALUES) must be a power of two."""
    n = len(values)
    out = list(values)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            out[i], out[j] = out[j], out[i]
    size = 2
    while size <= n:
        step = cmath.exp(-2j * math.pi / size)
        for start in range(0, n, size):
            w = 1 + 0j
            for k in range(start, start + size // 2):
                even, odd = out[k], out[k + size // 2] * w
                out[k], out[k + size // 2] = even + odd, even - odd
                w *= step
        size *= 2
    return out


def peak_hz(samples: list[float], rate: int = RATE) -> float | None:
    """The frequency of the strongest bin of the last FFT_SIZE samples (Hann window).

    None if there are fewer samples, or they are silent.
    """
    if len(samples) < FFT_SIZE:
        return None
    window = samples[-FFT_SIZE:]
    hann = [
        x * (0.5 - 0.5 * math.cos(2 * math.pi * i / (FFT_SIZE - 1))) for i, x in enumerate(window)
    ]
    magnitudes = [abs(v) for v in fft([complex(x) for x in hann])[1 : FFT_SIZE // 2]]
    strongest = max(magnitudes)
    if strongest == 0:
        return None
    return (magnitudes.index(strongest) + 1) * rate / FFT_SIZE


def parse_expect(expect: str) -> tuple[float, float] | None:
    """EXPECT as (left Hz, right Hz) for "tone:L,R", None for "silence"; ValueError otherwise."""
    if expect == "silence":
        return None
    kind, _, frequencies = expect.partition(":")
    left, _, right = frequencies.partition(",")
    if kind != "tone" or not left or not right:
        raise ValueError(f"EXPECT must be silence or tone:LEFT_HZ,RIGHT_HZ, not {expect!r}")
    return float(left), float(right)


def content_summary(data: bytes, expect: str) -> dict:
    """What the stream DATA carries, and the problems with it for EXPECT (the module docstring)."""
    tones = parse_expect(expect)
    summary = {"expect": expect, "problems": []}
    problems = summary["problems"]
    try:
        header, records, trailing = parse_stream(data)
        pcm, gaps = timeline(records)
    except StreamError as err:
        problems.append(f"stream: {err}")
        return summary
    left, right = decode(pcm)
    summary.update(
        stream_rate=header["rate"],
        records=len(records),
        gap_records=len(gaps),
        frames=len(left),
        gap_frames=sum(frames for _, frames in gaps),
        trailing_bytes=trailing,
    )
    if tones is not None:
        # The last second: a gap there is a dropout the listener hears as silence.
        start = len(left) - RATE
        gap_frames = sum(
            max(0, min(at + frames, len(left)) - max(at, start)) for at, frames in gaps
        )
        summary["last_second_gap_frames"] = gap_frames
        if gap_frames:
            problems.append(f"{gap_frames} frame(s) of the last second sent as a gap (silence)")
    for name, samples, hz in (
        ("left", left, tones and tones[0]),
        ("right", right, tones and tones[1]),
    ):
        if tones is None:
            level = rms(samples)
            summary[f"rms_{name}"] = round(level, 6)
            if not samples:
                problems.append(f"{name}: no samples")
            elif level >= SILENCE_RMS:
                problems.append(f"{name}: RMS {level:.6f} is not silence (< {SILENCE_RMS})")
            continue
        last_second = samples[-RATE:]
        level = rms(last_second)
        peak = peak_hz(last_second)
        fraction = tone_fraction(last_second, hz)
        summary[f"rms_{name}"] = round(level, 6)
        summary[f"peak_hz_{name}"] = peak and round(peak, 1)
        summary[f"tone_fraction_{name}"] = round(fraction, 4)
        if len(last_second) < RATE:
            problems.append(f"{name}: {len(last_second)} frames, less than a second")
        if peak is None or abs(peak - hz) > PEAK_TOLERANCE_HZ:
            shown = "none" if peak is None else f"{peak:.1f} Hz"
            problems.append(f"{name}: spectrum peak at {shown}, not {hz:g} Hz")
        if fraction < MIN_TONE_FRACTION:
            problems.append(f"{name}: {fraction:.3f} of the energy at {hz:g} Hz")
        if not TONE_RMS / RMS_FACTOR <= level <= TONE_RMS * RMS_FACTOR:
            problems.append(f"{name}: RMS {level:.4f}, not within x{RMS_FACTOR} of {TONE_RMS:.4f}")
    return summary


def stream_summary(messages: list[tuple[float, bytes]], expect: str) -> dict:
    """content_summary of MESSAGES joined (one stream), with the check of its rate.

    The rate is timed from the first message that completes a record, not from the first
    message: the recorder sends its header as soon as a client connects, but its first record
    only once PulseAudio hands it sound (2 s later when the client is its first, measured on
    v26.11.3). It is the timeline frames of the records completed after that message, over the
    time from it to the last message. first_record_s is that wait.
    """
    sizes = [len(payload) for _, payload in messages]
    data = b"".join(payload for _, payload in messages)
    summary = content_summary(data, expect)
    problems = summary.pop("problems")
    rate = first_record_s = None
    if "frames" in summary:
        ends = record_ends(parse_stream(data)[1])
        received = 0
        for at, payload in messages:
            received += len(payload)
            if ends and received >= ends[0][0]:
                first_record_s = at - messages[0][0]
                done = max(frames for end, frames in ends if end <= received)
                if messages[-1][0] > at:
                    rate = (summary["frames"] - done) / (messages[-1][0] - at)
                break
    summary.update(
        messages=len(messages),
        bytes=len(data),
        rate=rate and round(rate),
        first_record_s=first_record_s and round(first_record_s, 3),
        min_size=min(sizes, default=0),
        max_size=max(sizes, default=0),
    )
    stream_problems = []
    # Without frames, content_summary has reported why the stream could not be read.
    if "frames" in summary and rate is None:
        stream_problems.append(f"{len(messages)} message(s): no rate to measure")
    elif rate is not None and abs(rate - RATE) > RATE * RATE_TOLERANCE:
        stream_problems.append(
            f"rate {rate:.0f} frames/s, not {RATE} frames/s +-{RATE_TOLERANCE:.0%}"
        )
    summary["problems"] = stream_problems + problems
    return summary


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 5 and argv[0] == "ws":
            host, port, seconds, expect = argv[1], int(argv[2]), float(argv[3]), argv[4]
        elif len(argv) == 3 and argv[0] == "raw":
            path, expect = argv[1], argv[2]
        else:
            raise ValueError("wrong arguments")
        parse_expect(expect)
    except ValueError as err:
        print(f"{err}\n{__doc__}", file=sys.stderr)
        return 2
    try:
        if argv[0] == "ws":
            summary = stream_summary(capture(host, port, seconds), expect)
        else:
            with open(path, "rb") as capture_file:
                data = capture_file.read()
            summary = content_summary(data, expect)
            summary["bytes"] = len(data)
            summary["problems"] = summary.pop("problems")
    except (ProtocolError, OSError) as err:
        summary = {"expect": expect, "problems": [f"{type(err).__name__}: {err}"]}
    print(json.dumps(summary))
    return 1 if summary["problems"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
