"""Tests for tests/e2e/ws_audio_probe.py, the e2e audio scenario's WebSocket client and analyzer.

The audio stream and the server's WebSocket frames are built here independently of the probe's
code: the stream as the image's recorder writes it (jlesage/docker-baseimage-gui v4.15.1,
src/audiorecorder/audiorecorder-pulse.cpp: a 12-byte "PCM1" header with the rate, the channels
and format 1; then records of a type byte, a u32 LE length and the payload, type 0 s16le
interleaved stereo PCM, type 1 a u32 LE count of silent frames), the frames per RFC 6455
section 5.2. The probe must tell the tone it expects from silence, other frequencies, swapped
channels, noise, a quiet tone and a dropout sent as a gap, and must refuse what the recorder
does not send (the old headerless PCM among it).

tests/fixtures/audio/ holds real captures from jlesage/firefox v26.11.3 (WEB_AUDIO=1, in a
throwaway container with no network): recorder-silence.bin, 1 s of the recorder's socket
(/tmp/vnc-audio.sock) with nothing playing, from its start (five 20 ms PCM records of zeros,
then gaps); websocket-silence.bin, 3 s of /websockify-audio's messages joined, with the
recorder already sending gaps; recorder-tone-start.bin, the first 8192 bytes of the socket while
a page played 1000 Hz left and 1500 Hz right (cut inside a record).
Run: python3 -m unittest discover -s tests
"""

import base64
import cmath
import hashlib
import importlib.util
import json
import math
import random
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROBE = REPO_ROOT / "tests" / "e2e" / "ws_audio_probe.py"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "audio"
RATE = 48000
TONE = "tone:1000,1500"
# The recorder's record while sound plays is whatever PulseAudio hands it; 20 ms (its
# --latency-msec) is the size of its records of silence.
RECORD_FRAMES = 960


def load_probe():
    spec = importlib.util.spec_from_file_location("ws_audio_probe", PROBE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pcm(left, right, seconds: float = 1.5) -> bytes:
    """Interleaved s16le stereo: LEFT and RIGHT are functions of time (s) in [-1, 1]."""
    frames = round(seconds * RATE)
    samples = []
    for i in range(frames):
        t = i / RATE
        samples += [max(-32768, min(32767, round(channel(t) * 32768))) for channel in (left, right)]
    return struct.pack(f"<{len(samples)}h", *samples)


def sine(hz: float, amplitude: float = 0.25):
    return lambda t: amplitude * math.sin(2 * math.pi * hz * t)


def silent(_t: float) -> float:
    return 0.0


def noise(seed: int, amplitude: float = 0.25):
    rng = random.Random(seed)
    return lambda _t: rng.uniform(-amplitude, amplitude)


def header(rate: int = RATE, channels: int = 2, sample_format: int = 1) -> bytes:
    return b"PCM1" + rate.to_bytes(4, "little") + bytes([channels, sample_format, 0, 0])


def pcm_record(samples: bytes) -> bytes:
    return b"\x00" + len(samples).to_bytes(4, "little") + samples


def gap_record(frames: int) -> bytes:
    return b"\x01" + (4).to_bytes(4, "little") + frames.to_bytes(4, "little")


def records(data: bytes, frames: int = RECORD_FRAMES) -> list[tuple[bytes, int]]:
    """The PCM DATA as PCM records of FRAMES frames each (the last may be shorter), each with
    the frames it carries."""
    size = frames * 4
    chunks = [data[i : i + size] for i in range(0, len(data), size)]
    return [(pcm_record(chunk), len(chunk) // 4) for chunk in chunks]


def gaps(frames: int, each: int = RECORD_FRAMES) -> list[tuple[bytes, int]]:
    """FRAMES of silence as gap records of EACH frames (the last may be shorter)."""
    return [
        (gap_record(min(each, frames - i)), min(each, frames - i)) for i in range(0, frames, each)
    ]


def framed(*parts: list[tuple[bytes, int]]) -> bytes:
    """A stream: the header, then the records of each of PARTS in order."""
    return header() + b"".join(record for part in parts for record, _ in part)


def server_frame(opcode: int, payload: bytes, fin: bool = True, first_bits: int = 0) -> bytes:
    """An unmasked frame as a server sends it."""
    first = (0x80 if fin else 0) | first_bits | opcode
    if len(payload) < 126:
        head = struct.pack("!BB", first, len(payload))
    elif len(payload) < 65536:
        head = struct.pack("!BBH", first, 126, len(payload))
    else:
        head = struct.pack("!BBQ", first, 127, len(payload))
    return head + payload


def unmask_client_frame(frame: bytes) -> tuple[int, bytes]:
    """(opcode, payload) of a whole, final, masked client frame."""
    assert frame[0] & 0x80, "not final"
    assert frame[1] & 0x80, "not masked"
    length, position = frame[1] & 0x7F, 2
    if length == 126:
        (length,) = struct.unpack_from("!H", frame, 2)
        position = 4
    elif length == 127:
        (length,) = struct.unpack_from("!Q", frame, 2)
        position = 10
    mask, payload = frame[position : position + 4], frame[position + 4 :]
    assert len(payload) == length, (len(payload), length)
    return frame[0] & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


class ContentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = load_probe()
        cls.tone = pcm(sine(1000), sine(1500))

    def problems(self, data: bytes, expect: str = TONE) -> list[str]:
        """The problems with the PCM DATA sent as the recorder sends it, for EXPECT."""
        return self.probe.content_summary(framed(records(data)), expect)["problems"]

    def test_the_expected_tone_passes(self):
        summary = self.probe.content_summary(framed(records(self.tone)), TONE)
        self.assertEqual(summary["problems"], [])
        self.assertAlmostEqual(summary["peak_hz_left"], 1000, delta=10)
        self.assertAlmostEqual(summary["peak_hz_right"], 1500, delta=10)
        self.assertGreater(summary["tone_fraction_left"], 0.99)
        self.assertAlmostEqual(summary["rms_left"], 0.25 / math.sqrt(2), places=3)
        self.assertEqual(summary["stream_rate"], RATE)
        self.assertEqual((summary["frames"], summary["gap_frames"]), (round(1.5 * RATE), 0))
        self.assertEqual(summary["records"], math.ceil(1.5 * RATE / RECORD_FRAMES))

    def test_records_of_any_whole_number_of_frames_decode_the_same(self):
        for frames in (1, 21, 333, 4096):
            with self.subTest(frames=frames):
                summary = self.probe.content_summary(framed(records(self.tone, frames)), TONE)
                self.assertEqual(summary["problems"], [])

    def test_the_tone_with_some_noise_passes(self):
        data = pcm(lambda t: sine(1000)(t) + noise(1, 0.02)(t), lambda t: sine(1500)(t))
        self.assertEqual(self.problems(data), [])

    def test_silence_passes_as_silence_and_fails_as_a_tone(self):
        silence = pcm(silent, silent)
        self.assertEqual(self.problems(silence, "silence"), [])
        problems = self.problems(silence)
        self.assertIn("left: spectrum peak at none, not 1000 Hz", problems)
        self.assertTrue(any("right: RMS 0.0000" in p for p in problems), problems)

    def test_silence_sent_as_gaps_is_silence_of_its_length(self):
        # As the recorder sends it: 100 ms of zeros as PCM, then gaps.
        stream = framed(records(bytes(4800 * 4)), gaps(RATE + 200))
        summary = self.probe.content_summary(stream, "silence")
        self.assertEqual(summary["problems"], [])
        self.assertEqual(summary["frames"], 4800 + RATE + 200)
        self.assertEqual((summary["gap_frames"], summary["gap_records"]), (RATE + 200, 51))
        problems = self.probe.content_summary(stream, TONE)["problems"]
        self.assertIn(f"{RATE} frame(s) of the last second sent as a gap (silence)", problems)
        self.assertIn("left: spectrum peak at none, not 1000 Hz", problems)

    def test_a_stream_of_only_a_header_has_no_samples(self):
        problems = self.probe.content_summary(header(), "silence")["problems"]
        self.assertEqual(problems, ["left: no samples", "right: no samples"])

    def test_a_tone_is_not_silence(self):
        problems = self.problems(self.tone, "silence")
        self.assertEqual([p.split(":")[0] for p in problems], ["left", "right"], problems)

    def test_a_tone_between_gaps_is_not_silence(self):
        stream = framed(gaps(RATE), records(pcm(sine(1000), sine(1500), 0.1)), gaps(RATE))
        problems = self.probe.content_summary(stream, "silence")["problems"]
        self.assertEqual([p.split(":")[0] for p in problems], ["left", "right"], problems)

    def test_one_quiet_sample_is_still_silence_but_a_faint_tone_is_not(self):
        self.assertEqual(
            self.problems(pcm(silent, silent)[:-4] + b"\x01\x00\x00\x00", "silence"), []
        )
        self.assertNotEqual(self.problems(pcm(sine(1000, 0.001), silent), "silence"), [])

    def test_a_gap_in_the_tones_last_second_fails(self):
        # A dropout: 100 ms of the tone's last second sent as a gap, which the listener hears as
        # silence.
        head, tail = self.tone[: 4 * round(0.8 * RATE)], self.tone[4 * round(0.9 * RATE) :]
        stream = framed(records(head), gaps(round(0.1 * RATE)), records(tail))
        summary = self.probe.content_summary(stream, TONE)
        self.assertEqual(summary["last_second_gap_frames"], 4800)
        self.assertIn(
            "4800 frame(s) of the last second sent as a gap (silence)", summary["problems"]
        )

    def test_a_gap_before_the_tones_last_second_passes(self):
        stream = framed(gaps(RATE), records(self.tone))
        summary = self.probe.content_summary(stream, TONE)
        self.assertEqual(summary["problems"], [])
        self.assertEqual((summary["gap_frames"], summary["last_second_gap_frames"]), (RATE, 0))

    def test_a_wrong_frequency_fails(self):
        summary = self.probe.content_summary(framed(records(pcm(sine(1100), sine(1500)))), TONE)
        self.assertAlmostEqual(summary["peak_hz_left"], 1100, delta=6)
        self.assertEqual(
            summary["problems"],
            [
                f"left: spectrum peak at {summary['peak_hz_left']:.1f} Hz, not 1000 Hz",
                "left: 0.000 of the energy at 1000 Hz",
            ],
        )

    def test_a_near_frequency_outside_the_tolerance_fails(self):
        problems = self.problems(pcm(sine(1000), sine(1520)))
        self.assertTrue(any(p.startswith("right: spectrum peak") for p in problems), problems)

    def test_the_tone_at_the_old_rate_is_the_wrong_frequency(self):
        # 44.1 kHz samples played at 48 kHz: 1000 Hz comes out at 1088 Hz.
        old = pcm(lambda t: sine(1000)(t * RATE / 44100), lambda t: sine(1500)(t * RATE / 44100))
        problems = self.problems(old)
        self.assertTrue(any(p.startswith("left: spectrum peak at 108") for p in problems), problems)

    def test_swapped_channels_fail(self):
        summary = self.probe.content_summary(framed(records(pcm(sine(1500), sine(1000)))), TONE)
        self.assertAlmostEqual(summary["peak_hz_left"], 1500, delta=6)
        self.assertAlmostEqual(summary["peak_hz_right"], 1000, delta=6)
        self.assertEqual(
            [p.split(" at ")[0] for p in summary["problems"]],
            ["left: spectrum peak", "left: 0.000 of the energy", "right: spectrum peak",
             "right: 0.000 of the energy"],
        )  # fmt: skip

    def test_noise_fails(self):
        problems = self.problems(pcm(noise(2), noise(3)))
        self.assertTrue(any(p.startswith("left: 0.0") for p in problems), problems)
        self.assertTrue(any(p.startswith("right: 0.0") for p in problems), problems)

    def test_a_tone_too_quiet_or_too_loud_fails(self):
        for amplitude in (0.1, 0.6):
            with self.subTest(amplitude=amplitude):
                problems = self.problems(pcm(sine(1000, amplitude), sine(1500, amplitude)))
                self.assertEqual(sum("RMS" in p for p in problems), 2, problems)

    def test_less_than_a_second_fails(self):
        problems = self.problems(pcm(sine(1000), sine(1500), seconds=0.5))
        self.assertTrue(any("less than a second" in p for p in problems), problems)

    def test_a_capture_cut_inside_its_last_record_passes(self):
        # A capture ends wherever the reading stopped: in the last record's header or samples.
        stream = framed(records(self.tone))
        last = len(pcm_record(self.tone[-4 * RECORD_FRAMES :]))
        for cut in (1, 3, 5, 6, 7, last - 1):
            with self.subTest(cut=cut):
                summary = self.probe.content_summary(stream[: len(stream) - last + cut], TONE)
                self.assertEqual(summary["problems"], [])
                self.assertEqual(summary["trailing_bytes"], cut)

    def test_what_the_recorder_does_not_send_fails(self):
        whole = records(self.tone)
        cases = {
            # The old stream (v26.11.1's recorder): PCM with no header and no records.
            "headerless PCM": (self.tone, "stream: no PCM1 header: starts "),
            "short": (header()[:11], "stream: 11 byte(s), less than the 12-byte header"),
            "44.1 kHz": (header(rate=44100) + whole[0][0], "stream: header: rate 44100, not 48000"),
            "mono, format 2": (
                header(channels=1, sample_format=2),
                "stream: header: channels 1, not 2, format 2, not 1",
            ),
            "unknown type": (
                framed(whole[:2]) + b"\x02" + (4).to_bytes(4, "little") + bytes(4),
                f"stream: record 2 (byte {12 + 2 * len(whole[0][0])}): unknown type 2",
            ),
            "part of a frame": (
                framed(whole[:1]) + pcm_record(self.tone[:6]),
                (
                    f"stream: record 1 (byte {12 + len(whole[0][0])}): 6 bytes of PCM, "
                    "not whole 4-byte frames"
                ),
            ),
            "long gap payload": (
                header() + b"\x01" + (8).to_bytes(4, "little") + bytes(8),
                "stream: record 0 (byte 12): a gap of 8 bytes, not 4",
            ),
            "record over 1 MiB": (
                header() + b"\x00" + (1024 * 1024 + 4).to_bytes(4, "little"),
                "stream: record 0 (byte 12): 1048580 bytes, over 1048576",
            ),
            "a minute of gaps": (
                framed(gaps(61 * RATE, each=RATE)),
                "stream: over 2880000 frames of sound in a short capture",
            ),
        }
        for name, (stream, problem) in cases.items():
            with self.subTest(name):
                problems = self.probe.content_summary(stream, "silence")["problems"]
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(problem), problems)

    def test_expect_must_be_silence_or_two_frequencies(self):
        for expect in ("tone:1000", "tone:,1500", "tone:a,b", "beep", ""):
            with self.subTest(expect=expect), self.assertRaises(ValueError):
                self.probe.parse_expect(expect)
        self.assertEqual(self.probe.parse_expect("tone:1000,1500"), (1000.0, 1500.0))
        self.assertIsNone(self.probe.parse_expect("silence"))


class CapturedStreamTests(unittest.TestCase):
    """The real captures in tests/fixtures/audio (the module docstring)."""

    @classmethod
    def setUpClass(cls):
        cls.probe = load_probe()

    def test_the_recorders_silence_from_its_start_is_silence(self):
        data = (FIXTURES / "recorder-silence.bin").read_bytes()
        header_fields, parsed, trailing = self.probe.parse_stream(data)
        self.assertEqual(header_fields, {"rate": 48000, "channels": 2, "format": 1})
        self.assertEqual(trailing, 0)
        kinds = [kind for kind, _ in parsed]
        self.assertEqual(kinds, [0] * 5 + [1] * 46)
        self.assertEqual({len(samples) for _, samples in parsed[:5]}, {3840})
        self.assertEqual({frames for _, frames in parsed[5:]}, {960})
        summary = self.probe.content_summary(data, "silence")
        self.assertEqual(summary["problems"], [])
        self.assertEqual((summary["frames"], summary["gap_frames"]), (5 * 960 + 46 * 960, 46 * 960))
        self.assertNotEqual(self.probe.content_summary(data, TONE)["problems"], [])

    def test_the_websockets_silence_is_gaps_only(self):
        data = (FIXTURES / "websocket-silence.bin").read_bytes()
        summary = self.probe.content_summary(data, "silence")
        self.assertEqual(summary["problems"], [])
        self.assertEqual(summary["frames"], summary["gap_frames"])
        self.assertEqual((summary["frames"], summary["gap_records"]), (3 * RATE, 150))

    def test_the_tones_start_is_whole_records_of_whole_frames_and_not_silence(self):
        data = (FIXTURES / "recorder-tone-start.bin").read_bytes()
        _, parsed, trailing = self.probe.parse_stream(data)
        self.assertGreater(trailing, 0)
        self.assertTrue(all(kind == 0 and len(samples) % 4 == 0 for kind, samples in parsed))
        problems = self.probe.content_summary(data, "silence")["problems"]
        self.assertEqual([p.split(":")[0] for p in problems], ["left", "right"], problems)


class SpectrumTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = load_probe()

    def test_fft_matches_a_direct_dft(self):
        rng = random.Random(4)
        values = [complex(rng.uniform(-1, 1), rng.uniform(-1, 1)) for _ in range(32)]
        n = len(values)
        expected = [
            sum(values[t] * cmath.exp(-2j * math.pi * k * t / n) for t in range(n))
            for k in range(n)
        ]
        for got, want in zip(self.probe.fft(values), expected, strict=True):
            self.assertAlmostEqual(got, want, places=9)

    def test_tone_fraction_is_one_for_a_pure_tone_and_zero_for_silence(self):
        samples = [0.25 * math.sin(2 * math.pi * 1000 * i / RATE) for i in range(RATE)]
        self.assertAlmostEqual(self.probe.tone_fraction(samples, 1000), 1.0, places=6)
        self.assertLess(self.probe.tone_fraction(samples, 1500), 1e-6)
        self.assertEqual(self.probe.tone_fraction([0.0] * RATE, 1000), 0.0)

    def test_peak_needs_enough_samples_and_some_signal(self):
        self.assertIsNone(self.probe.peak_hz([0.1] * 100))
        self.assertIsNone(self.probe.peak_hz([0.0] * 10000))
        samples = [math.sin(2 * math.pi * 3000 * i / RATE) for i in range(10000)]
        self.assertAlmostEqual(self.probe.peak_hz(samples), 3000, delta=6)


def timed_messages(*parts: list[tuple[bytes, int]], size: int = 3845, factor: float = 1.0):
    """The stream framed(*PARTS) cut into messages of SIZE bytes, each timed (s) as it would
    arrive in real time: when the last record it completes was due, FACTOR times slower."""
    ends, offset, frames = [], 12, 0
    for record, count in (item for part in parts for item in part):
        offset += len(record)
        frames += count
        ends.append((offset, frames))
    stream = framed(*parts)
    messages = []
    for i in range(0, len(stream), size):
        done = max((f for end, f in ends if end <= i + size), default=0)
        messages.append((done / RATE * factor, stream[i : i + size]))
    return messages


class StreamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = load_probe()
        cls.tone = records(pcm(sine(1000), sine(1500)))

    def test_a_real_time_stream_passes(self):
        summary = self.probe.stream_summary(timed_messages(self.tone, size=12 + 3845), TONE)
        self.assertEqual(summary["problems"], [])
        self.assertAlmostEqual(summary["rate"], RATE, delta=50)
        self.assertEqual(summary["max_size"], 12 + 3845)

    def test_messages_cut_anywhere_pass(self):
        # nginx relays the socket's bytes as they come: a message can end inside the header, a
        # record's header or its samples, and the player joins them.
        for size in (1, 5, 7, 1765, 5000):
            with self.subTest(size=size):
                messages = timed_messages(self.tone, size=size)
                summary = self.probe.stream_summary(messages, TONE)
                self.assertEqual(summary["problems"], [])
                self.assertAlmostEqual(summary["rate"], RATE, delta=RATE * 0.02)

    def test_the_wait_for_the_first_record_is_not_counted_in_the_rate(self):
        # The recorder sends its header when the client connects, and its first record when
        # PulseAudio first hands it sound: 2 s later for its first client.
        messages = [(0.0, header())] + [
            (2.0 + t, data[12:] if i == 0 else data)
            for i, (t, data) in enumerate(timed_messages(gaps(RATE), size=12 + 9))
        ]
        summary = self.probe.stream_summary(messages, "silence")
        self.assertEqual(summary["problems"], [])
        self.assertAlmostEqual(summary["rate"], RATE, delta=RATE * 0.03)
        # The message with the first record comes when that record (20 ms) is due: 2.02 s.
        self.assertAlmostEqual(summary["first_record_s"], 2.02, places=3)

    def test_gaps_only_pass_as_silence_at_the_stream_rate(self):
        messages = timed_messages(gaps(3 * RATE), size=9)
        summary = self.probe.stream_summary(messages, "silence")
        self.assertEqual(summary["problems"], [])
        self.assertAlmostEqual(summary["rate"], RATE, delta=RATE * 0.02)
        self.assertEqual(summary["bytes"], 12 + 150 * 9)

    def test_a_stream_too_fast_or_too_slow_fails(self):
        for factor in (0.8, 1.2):
            with self.subTest(factor=factor):
                messages = timed_messages(self.tone, factor=factor)
                problems = self.probe.stream_summary(messages, TONE)["problems"]
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith("rate "), problems)
                self.assertTrue(problems[0].endswith("not 48000 frames/s +-15%"), problems)

    def test_dropped_records_make_the_rate_too_low(self):
        # The recorder drops a slow client's oldest records: a third of them gone, in real time.
        kept = [record for i, record in enumerate(self.tone) if i % 3]
        messages = [(t * 1.5, data) for t, data in timed_messages(kept)]
        problems = self.probe.stream_summary(messages, TONE)["problems"]
        self.assertTrue(problems and problems[0].startswith("rate "), problems)

    def test_a_misaligned_record_fails_the_stream(self):
        messages = timed_messages(self.tone[:3] + [(pcm_record(bytes(6)), 1)] + self.tone[3:])
        problems = self.probe.stream_summary(messages, TONE)["problems"]
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("6 bytes of PCM, not whole 4-byte frames", problems[0])

    def test_too_few_messages_fail(self):
        once = [(0.0, framed(self.tone))]
        late = [(0.0, header()), (1.0, framed(self.tone)[12:])]
        for messages in (once, late):
            with self.subTest(count=len(messages)):
                problems = self.probe.stream_summary(messages, "silence")["problems"]
                self.assertTrue(any("no rate to measure" in p for p in problems), problems)

    def test_no_data_is_not_silence(self):
        problems = self.probe.stream_summary([], "silence")["problems"]
        self.assertEqual(problems, ["stream: 0 byte(s), less than the 12-byte header"])


class FrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = load_probe()

    def test_accept_key_matches_rfc_6455(self):
        # The example in RFC 6455, section 1.3.
        self.assertEqual(
            self.probe.accept_key("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
        )

    def test_each_length_encoding_parses(self):
        for length in (0, 125, 126, 65535, 65536, 70000):
            with self.subTest(length=length):
                payload = bytes(i % 251 for i in range(length))
                frame = server_frame(2, payload)
                self.assertEqual(
                    self.probe.parse_frame(frame + b"next"), ((True, 2, payload), len(frame))
                )

    def test_an_incomplete_frame_is_not_parsed_yet(self):
        frame = server_frame(2, bytes(300))
        for cut in range(len(frame)):
            with self.subTest(cut=cut):
                self.assertIsNone(self.probe.parse_frame(frame[:cut]))

    def test_frames_a_server_must_not_send_fail(self):
        cases = {
            "masked": bytes([0x82, 0x80 | 2]) + b"mask" + b"ab",
            "reserved bits": server_frame(2, b"ab", first_bits=0x40),
            "unknown opcode": server_frame(3, b"ab"),
            "fragmented ping": server_frame(9, b"", fin=False),
            "long ping": server_frame(9, bytes(126)),
        }
        for name, frame in cases.items():
            with self.subTest(name), self.assertRaises(self.probe.ProtocolError):
                self.probe.parse_frame(frame)

    def test_messages_are_joined_across_frames_and_reads(self):
        stream = (
            server_frame(2, b"one")
            + server_frame(2, b"tw", fin=False)
            + server_frame(9, b"ping")  # control frames may come between fragments
            + server_frame(0, b"o", fin=False)
            + server_frame(0, b"", fin=True)
            + server_frame(2, bytes(1764))
        )
        expected = [(2, b"one"), (9, b"ping"), (2, b"two"), (2, bytes(1764))]
        whole = self.probe.MessageReader().feed(stream)
        self.assertEqual(whole, expected)
        reader = self.probe.MessageReader()
        bytewise = [event for i in range(len(stream)) for event in reader.feed(stream[i : i + 1])]
        self.assertEqual(bytewise, expected)

    def test_broken_fragmentation_fails(self):
        for name, stream in {
            "continuation first": server_frame(0, b"x"),
            "new message mid-way": server_frame(2, b"a", fin=False) + server_frame(2, b"b"),
        }.items():
            with self.subTest(name), self.assertRaises(self.probe.ProtocolError):
                self.probe.MessageReader().feed(stream)

    def test_client_frames_are_masked(self):
        for length in (0, 2, 125, 126, 70000):
            with self.subTest(length=length):
                payload = bytes(i % 7 for i in range(length))
                frame = self.probe.encode_client_frame(10, payload, b"\x01\x02\x03\x04")
                self.assertEqual(unmask_client_frame(frame), (10, payload))

    def test_the_handshake_is_checked(self):
        key = "dGhlIHNhbXBsZSBub25jZQ=="
        good = [
            "HTTP/1.1 101 Switching Protocols",
            "Upgrade: websocket",
            "Connection: upgrade",
            "Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
            "Sec-WebSocket-Protocol: binary",
        ]
        self.probe.check_handshake("\r\n".join(good).encode(), key)
        for name, lines in {
            "404": ["HTTP/1.1 404 Not Found", *good[1:]],
            "no upgrade": [good[0], *good[2:]],
            "wrong accept": [*good[:3], "Sec-WebSocket-Accept: AAAA", good[4]],
            "no subprotocol": good[:4],
        }.items():
            with self.subTest(name), self.assertRaises(self.probe.ProtocolError):
                self.probe.check_handshake("\r\n".join(lines).encode(), key)


class FakeAudioServer:
    """A WebSocket server on 127.0.0.1 that streams RECORDS (from records() or gaps()) in real
    time, one message per record (the header with the first), pinging first; or, with STATUS,
    answers the handshake with that HTTP status."""

    def __init__(
        self, records: list[tuple[bytes, int]], status: str = "101 Switching Protocols"
    ) -> None:
        self.records, self.status = records, status
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.pong = None
        self.request = b""
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self) -> None:
        connection, _ = self.listener.accept()
        with connection:
            while b"\r\n\r\n" not in self.request:
                self.request += connection.recv(4096)
            key = next(
                line.split(":", 1)[1].strip()
                for line in self.request.decode().split("\r\n")
                if line.lower().startswith("sec-websocket-key:")
            )
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            ).decode()
            connection.sendall(
                f"HTTP/1.1 {self.status}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\nSec-WebSocket-Protocol: binary\r\n\r\n".encode()
            )
            if not self.status.startswith("101"):
                return
            connection.sendall(server_frame(9, b"hi"))
            connection.settimeout(5)
            pong = connection.recv(4096)
            self.pong = unmask_client_frame(pong)
            start = time.monotonic()
            frames = 0
            for i, (record, count) in enumerate(self.records):
                delay = start + frames / RATE - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                try:
                    connection.sendall(server_frame(2, (header() if i == 0 else b"") + record))
                except OSError:
                    return
                frames += count

    def close(self) -> None:
        self.thread.join(timeout=10)
        self.listener.close()


class CaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = load_probe()

    def test_a_real_time_stream_is_captured_and_passes(self):
        server = FakeAudioServer(records(pcm(sine(1000), sine(1500), seconds=3)))
        try:
            messages = self.probe.capture("127.0.0.1", server.port, 1.6)
        finally:
            server.close()
        self.assertIn(b"Sec-WebSocket-Protocol: binary\r\n", server.request)
        self.assertIn(b"GET /websockify-audio HTTP/1.1\r\n", server.request)
        self.assertEqual(server.pong, (10, b"hi"))
        summary = self.probe.stream_summary(messages, TONE)
        self.assertEqual(summary["problems"], [])
        self.assertAlmostEqual(summary["rate"], RATE, delta=RATE * 0.15)

    def test_the_command_line_reports_a_refused_handshake(self):
        server = FakeAudioServer([], status="404 Not Found")
        try:
            result = subprocess.run(
                [sys.executable, "-I", str(PROBE), "ws", "127.0.0.1", str(server.port), "1", TONE],
                capture_output=True, text=True, timeout=30, check=False,
            )  # fmt: skip
        finally:
            server.close()
        self.assertEqual(result.returncode, 1, result.stderr)
        problems = json.loads(result.stdout)["problems"]
        self.assertEqual(
            problems,
            ["ProtocolError: expected 101 Switching Protocols, got 'HTTP/1.1 404 Not Found'"],
        )

    def test_the_command_line_checks_a_raw_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "raw.pcm"
            path.write_bytes(framed(records(pcm(sine(1000), sine(1500)))))
            for expect, status in ((TONE, 0), ("silence", 1), ("tone:1500,1000", 1)):
                with self.subTest(expect=expect):
                    result = subprocess.run(
                        [sys.executable, "-I", str(PROBE), "raw", str(path), expect],
                        capture_output=True, text=True, timeout=30, check=False,
                    )  # fmt: skip
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                    summary = json.loads(result.stdout)
                    self.assertEqual(summary["bytes"], path.stat().st_size)
                    self.assertEqual(bool(summary["problems"]), bool(status))

    def test_the_command_line_checks_real_captures_and_refuses_headerless_pcm(self):
        with tempfile.TemporaryDirectory() as directory:
            old = Path(directory) / "old.pcm"
            old.write_bytes(bytes(4 * RATE))
            for path, expect, status in (
                (FIXTURES / "recorder-silence.bin", "silence", 0),
                (FIXTURES / "websocket-silence.bin", "silence", 0),
                (FIXTURES / "recorder-silence.bin", TONE, 1),
                (old, "silence", 1),
            ):
                with self.subTest(path=path.name, expect=expect):
                    result = subprocess.run(
                        [sys.executable, "-I", str(PROBE), "raw", str(path), expect],
                        capture_output=True, text=True, timeout=30, check=False,
                    )  # fmt: skip
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                    if path == old:
                        problems = json.loads(result.stdout)["problems"]
                        self.assertEqual(problems, [f"stream: no PCM1 header: starts {'0' * 24}"])

    def test_wrong_arguments_print_the_usage(self):
        for args in ([], ["ws", "h", "1", "1"], ["raw", "f", "beep"], ["ws", "h", "x", "1", TONE]):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-I", str(PROBE), *args],
                    capture_output=True, text=True, timeout=30, check=False,
                )  # fmt: skip
                self.assertEqual(result.returncode, 2)
                self.assertIn("Usage: ws_audio_probe.py ws HOST PORT SECONDS EXPECT", result.stderr)


if __name__ == "__main__":
    unittest.main()
