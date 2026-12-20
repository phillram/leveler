"""Changing the volume of AAC audio without re-encoding it, as aacgain does.

Every AAC frame stores each channel's "global gain": an 8-bit number every other
level in the channel is counted from. One step of it is 1.5 dB, the same as an
MP3's. Adding the same number of steps to every channel of every frame makes the
decoded sound exactly that much louder or quieter, and nothing else changes: not a
single other bit, not the file's size.

The global gains sit at the start of each channel's data, but a stereo frame's
second channel only starts where the first one's Huffman-coded data ends, so each
frame is followed through, field by field, to find them (tables in aac_tables.py).
Nothing is decoded into sound here.

Handled: AAC-LC, the AAC in practically every MP4, M4A, MKV and .aac file.
Refused (Unsupported): HE-AAC, whose added high band (SBR) is coded at absolute
levels and wouldn't follow the change; AAC Main and LTP prediction; coupling
channels; and anything that doesn't add up to exactly the frame's length.
"""

from __future__ import annotations

import math
import threading
from array import array
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import av

from leveler import aac_tables as T
from leveler.media import Cancelled

STEP_DB = 20 * math.log10(2 ** 0.25)    # 1.505 dB
SCE, CPE, CCE, LFE, DSE, PCE, FIL, END = range(8)
EIGHT_SHORT = 2
ZERO_BAND, NOISE_BAND, INTENSITY_BANDS = 0, 13, (14, 15)
SBR_EXTENSIONS = (13, 14)
NOISE_OFFSET = 90                       # noise energy is counted from global gain - 90
NOISE_RANGE = (-155, 100)               # what decoders accept
PEEK = 10                               # bits looked up at once when decoding Huffman codes


class Unsupported(Exception):
    """This AAC can't be changed losslessly."""


# --- Huffman codebooks ----------------------------------------------------------------

class _Codebook:
    """Decodes one Huffman code: a table for codes up to PEEK bits, a dict for the
    rare longer ones."""

    def __init__(self, codes, bits):
        self.short: list[tuple[int, int] | None] = [None] * (1 << PEEK)
        self.long: dict[tuple[int, int], int] = {}
        for index, (code, length) in enumerate(zip(codes, bits)):
            if length <= PEEK:
                start = code << (PEEK - length)
                for n in range(start, start + (1 << (PEEK - length))):
                    self.short[n] = (length, index)
            else:
                self.long[(length, code)] = index
        self.longest = max(bits)


def _signs_and_escapes(book: int) -> tuple[list[int], list[int]]:
    """For each codeword of spectral codebook book (1-11): how many sign bits follow
    it, and how many escape sequences (codebook 11's value 16)."""
    dim = 4 if book <= 4 else 2
    unsigned = book in (3, 4, 7, 8, 9, 10, 11)
    mod = {1: 3, 2: 3, 3: 3, 4: 3, 5: 9, 6: 9, 7: 8, 8: 8, 9: 13, 10: 13, 11: 17}[book]
    signs, escapes = [], []
    for index in range(len(T.SPECTRAL_CODES[book - 1])):
        values, rest = [], index
        for _ in range(dim):
            values.append(rest % mod)
            rest //= mod
        signs.append(sum(v != 0 for v in values) if unsigned else 0)
        escapes.append(sum(v == 16 for v in values) if book == 11 else 0)
    return signs, escapes


SCALEFACTORS = _Codebook(T.SCALEFACTOR_CODES, T.SCALEFACTOR_BITS)
SPECTRAL = [None] + [_Codebook(c, b) for c, b in zip(T.SPECTRAL_CODES, T.SPECTRAL_BITS)]
SIGNS_ESCAPES = [None] + [_signs_and_escapes(book) for book in range(1, 12)]


# --- Reading a frame ---------------------------------------------------------------------

class _Bits:
    def __init__(self, data: bytes):
        self.size = len(data) * 8
        self.value = int.from_bytes(data, "big") << 64   # zeros past the end, for peeking
        self.total = self.size + 64
        self.pos = 0

    def read(self, n: int) -> int:
        self.pos += n
        if self.pos > self.size:
            raise Unsupported("an AAC frame ends early")
        return (self.value >> (self.total - self.pos)) & ((1 << n) - 1)

    def code(self, book: _Codebook) -> int:
        length_index = book.short[(self.value >> (self.total - self.pos - PEEK)) & ((1 << PEEK) - 1)]
        if length_index is not None:
            self.pos += length_index[0]
            return length_index[1]
        for length in range(PEEK + 1, book.longest + 1):
            code = (self.value >> (self.total - self.pos - length)) & ((1 << length) - 1)
            index = book.long.get((length, code))
            if index is not None:
                self.pos += length
                return index
        raise Unsupported("an AAC frame has a code that isn't in the standard")


@dataclass
class _Window:
    short: bool
    max_sfb: int
    groups: list[int]       # windows in each group


@dataclass
class Frame:
    gains: list[tuple[int, int]] = field(default_factory=list)   # (bit position, global gain)
    low: int = 255          # the lowest and highest levels its channels count from the
    high: int = 0           # global gains (scalefactors), which must stay within 0-255
    noise_low: int = 0      # the same for noise levels, relative to their allowed range
    noise_high: int = 0


def parse(data: bytes, rate_index: int) -> Frame:
    """Find every channel's global gain in one raw AAC frame (no ADTS header)."""
    if not 0 <= rate_index < len(T.NUM_SWB_1024):
        raise Unsupported("an AAC sample rate the standard has no bands for")
    bits, frame = _Bits(data), Frame()
    frame.noise_low, frame.noise_high = NOISE_RANGE[1], NOISE_RANGE[0]
    while True:
        kind = bits.read(3)
        if kind == END:
            break
        if kind in (SCE, LFE):
            bits.read(4)
            _channel(bits, frame, None, rate_index)
        elif kind == CPE:
            bits.read(4)
            window = None
            if bits.read(1):            # both channels share one window layout
                window = _window(bits, rate_index)
                if bits.read(2) == 1:   # mid/side flags, one per band
                    bits.read(window.max_sfb * len(window.groups))
            _channel(bits, frame, window, rate_index)
            _channel(bits, frame, window, rate_index)
        elif kind == DSE:
            bits.read(4)
            align = bits.read(1)
            count = bits.read(8)
            if count == 255:
                count += bits.read(8)
            if align:
                bits.read(-bits.pos % 8)
            bits.read(8 * count)
        elif kind == FIL:
            count = bits.read(4)
            if count == 15:
                count += bits.read(8) - 1
            if count:
                if bits.read(4) in SBR_EXTENSIONS:
                    raise Unsupported("it's HE-AAC, whose high band can't follow a change")
                bits.read(8 * count - 4)
        elif kind == CCE:
            raise Unsupported("it has AAC coupling channels")
        else:
            raise Unsupported("it has an AAC program layout inside its frames")
    bits.read(-bits.pos % 8)
    if bits.pos != bits.size:
        raise Unsupported("an AAC frame didn't add up to its length")
    return frame


def _window(bits: _Bits, rate_index: int) -> _Window:
    bits.read(1)                                # reserved
    sequence = bits.read(2)
    bits.read(1)                                # window shape
    if sequence == EIGHT_SHORT:
        max_sfb, grouping = bits.read(4), bits.read(7)
        groups = [1]
        for n in range(6, -1, -1):
            if grouping >> n & 1:
                groups[-1] += 1
            else:
                groups.append(1)
        limit = T.NUM_SWB_128[rate_index]
    else:
        max_sfb, groups = bits.read(6), [1]
        if bits.read(1):
            raise Unsupported("it uses AAC prediction (Main or LTP), not plain AAC-LC")
        limit = T.NUM_SWB_1024[rate_index]
    if max_sfb > limit:
        raise Unsupported("an AAC frame has more bands than its sample rate allows")
    return _Window(sequence == EIGHT_SHORT, max_sfb, groups)


def _channel(bits: _Bits, frame: Frame, window: _Window | None, rate_index: int) -> None:
    at = bits.pos
    global_gain = bits.read(8)
    frame.gains.append((at, global_gain))
    frame.low, frame.high = min(frame.low, global_gain), max(frame.high, global_gain)
    if window is None:
        window = _window(bits, rate_index)

    # Which codebook each band uses
    width = 3 if window.short else 5
    escape = (1 << width) - 1
    books = []
    for _ in window.groups:
        group, k = [], 0
        while k < window.max_sfb:
            book = bits.read(4)
            if book == 12:
                raise Unsupported("an AAC frame uses a reserved codebook")
            length = 0
            while (step := bits.read(width)) == escape:
                length += escape
            length += step
            if k + length > window.max_sfb:
                raise Unsupported("an AAC frame's bands overrun")
            group += [book] * length
            k += length
        books.append(group)

    # Scalefactors: each band's level, counted from the global gain
    level, noise, first_noise = global_gain, global_gain - NOISE_OFFSET, True
    for group in books:
        for book in group:
            if book == ZERO_BAND:
                continue
            if book in INTENSITY_BANDS:
                bits.code(SCALEFACTORS)     # a stereo position, not a level
            elif book == NOISE_BAND:
                if first_noise:
                    noise += bits.read(9) - 256
                    first_noise = False
                else:
                    noise += bits.code(SCALEFACTORS) - 60
                frame.noise_low = min(frame.noise_low, noise)
                frame.noise_high = max(frame.noise_high, noise)
            else:
                level += bits.code(SCALEFACTORS) - 60
                frame.low, frame.high = min(frame.low, level), max(frame.high, level)

    if bits.read(1):                            # pulses
        if window.short:
            raise Unsupported("an AAC frame has pulses in short windows")
        count = bits.read(2) + 1
        bits.read(6 + 9 * count)
    if bits.read(1):                            # temporal noise shaping
        short = window.short
        for _ in range(8 if short else 1):
            filters = bits.read(1 if short else 2)
            if filters:
                resolution = bits.read(1)
                for _ in range(filters):
                    bits.read(4 if short else 6)
                    order = bits.read(3 if short else 5)
                    if order:
                        bits.read(1)
                        compress = bits.read(1)
                        bits.read(order * (resolution + 3 - compress))
    if bits.read(1):
        raise Unsupported("it uses AAC gain control (SSR)")

    # The spectrum itself: skipped over, code by code
    offsets = (T.SWB_OFFSET_128 if window.short else T.SWB_OFFSET_1024)[rate_index]
    for windows, group in zip(window.groups, books):
        for band, book in enumerate(group):
            if book == ZERO_BAND or book >= NOISE_BAND:
                continue
            codebook = SPECTRAL[book]
            signs, escapes = SIGNS_ESCAPES[book]
            count = windows * (offsets[band + 1] - offsets[band]) // (4 if book <= 4 else 2)
            for _ in range(count):
                index = bits.code(codebook)
                if signs[index]:
                    bits.pos += signs[index]
                for _ in range(escapes[index]):
                    ones = 0
                    while bits.read(1):
                        ones += 1
                        if ones > 8:
                            raise Unsupported("an AAC frame has a broken escape code")
                    bits.read(ones + 4)
    if bits.pos > bits.size:
        raise Unsupported("an AAC frame ends early")


# --- Whole files -----------------------------------------------------------------------

ADTS_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000,
              11025, 8000, 7350)


@dataclass
class Track:
    """Every global gain of one AAC track: where it is in the file, and its value.
    Kept compactly: a two-hour film has close to a million of them."""
    index: int
    positions: array = field(default_factory=lambda: array("q"))    # bit, in the file
    values: bytearray = field(default_factory=bytearray)
    low: int = 255
    high: int = 0
    noise_low: int = NOISE_RANGE[1]
    noise_high: int = NOISE_RANGE[0]

    def steps_allowed(self) -> tuple[int, int]:
        """How far every level can move and stay within what the standard allows."""
        down, up = -self.low, 255 - self.high
        if self.noise_low <= self.noise_high:     # it has noise bands
            down = max(down, NOISE_RANGE[0] - self.noise_low)
            up = min(up, NOISE_RANGE[1] - self.noise_high)
        return down, up


def scan(path: Path, indexes: list[int], progress: Callable[[float], None],
         cancel: threading.Event) -> list[Track]:
    """Find every global gain of the given AAC tracks in the file."""
    tracks = {i: Track(i) for i in indexes}
    with av.open(str(path)) as c, path.open("rb") as f:
        streams = [s for s in c.streams if s.index in tracks]
        rates = {}
        for s in streams:
            ctx = s.codec_context
            if ctx.codec.canonical_name != "aac" or (ctx.profile or "LC") != "LC":
                raise Unsupported(f"it's {ctx.profile or 'unknown'} AAC, not AAC-LC")
            if ctx.sample_rate not in ADTS_RATES:
                raise Unsupported("an AAC sample rate the standard has no bands for")
            rates[s.index] = ADTS_RATES.index(ctx.sample_rate)
        duration = float(c.duration / av.time_base) if c.duration else 0.0
        matroska = c.format.name.startswith("matroska")
        last: dict[int, int] = {}
        for n, packet in enumerate(c.demux(streams)):
            if not packet.size:
                continue
            if n % 64 == 0:
                if cancel.is_set():
                    raise Cancelled()
                if duration and packet.pts is not None and packet.time_base:
                    progress(max(0.0, min(1.0, float(packet.pts * packet.time_base) / duration)))
            data = bytes(packet)
            at = _locate(f, packet.pos, data, matroska, last.get(packet.pos))
            last[packet.pos] = at + len(data)
            raw, skip = _strip_adts(data)
            frame = parse(raw, rates[packet.stream.index])
            track = tracks[packet.stream.index]
            base = (at + skip) * 8
            for bit, value in frame.gains:
                track.positions.append(base + bit)
                track.values.append(value)
            track.low, track.high = min(track.low, frame.low), max(track.high, frame.high)
            track.noise_low = min(track.noise_low, frame.noise_low)
            track.noise_high = max(track.noise_high, frame.noise_high)
    return [tracks[i] for i in indexes]


def _locate(f, pos: int | None, data: bytes, matroska: bool, after: int | None) -> int:
    """Where a packet's bytes are in the file. MP4 and ADTS say exactly; Matroska
    gives the block, whose header comes first."""
    if pos is None or pos < 0:
        raise Unsupported("its container doesn't say where its audio is")
    start = after if after is not None else pos
    f.seek(start)
    window = f.read(len(data) + (64 if matroska else 0))
    found = window.find(data) if matroska else (0 if window == data else -1)
    if found < 0:
        raise Unsupported("its audio isn't stored as plain AAC frames (compressed headers?)")
    return start + found


def _strip_adts(data: bytes) -> tuple[bytes, int]:
    if len(data) >= 7 and data[0] == 0xFF and data[1] & 0xF0 == 0xF0:
        if not data[1] & 1:
            raise Unsupported("its ADTS frames have checksums")
        if data[6] & 3:
            raise Unsupported("its ADTS frames hold several blocks each")
        return data[7:], 7
    return data, 0


def apply(path: Path, tracks: list[Track], steps: list[int]) -> list[int]:
    """Add steps to every global gain of each track, in place. Returns the offsets of
    the bytes changed (for Matroska, whose clusters' checksums are redone after)."""
    for track, step in zip(tracks, steps):
        low, high = track.steps_allowed()
        if step and not low <= step <= high:
            raise Unsupported(f"its levels can only move {low:+d} to {high:+d} steps")
    changed: list[int] = []
    with path.open("r+b") as f:
        for track, step in zip(tracks, steps):
            if not step:
                continue
            for bit, value in zip(track.positions, track.values):
                start, shift = bit // 8, 8 - bit % 8    # the field within two bytes
                f.seek(start)
                old = f.read(2)
                word = int.from_bytes(old.ljust(2, b"\0"), "big")
                if (word >> shift) & 0xFF != value:
                    raise Unsupported("its audio isn't where it was found")
                new = ((word & ~(0xFF << shift)) | ((value + step) << shift)).to_bytes(2, "big")
                for n in range(len(old)):
                    if new[n] != old[n]:
                        f.seek(start + n)
                        f.write(new[n:n + 1])
                        changed.append(start + n)
    return changed


def patch(data: bytes, rate_index: int, steps: int) -> bytes:
    """One packet (raw AAC, or an ADTS frame) with steps added to every channel's
    global gain, for when a file is being rewritten anyway. Raises Unsupported if any
    level would go out of range."""
    raw, skip = _strip_adts(data)
    frame = parse(raw, rate_index)
    if frame.low + steps < 0 or frame.high + steps > 255 or (
            frame.noise_low <= frame.noise_high and not
            NOISE_RANGE[0] <= frame.noise_low + steps <= frame.noise_high + steps <= NOISE_RANGE[1]):
        raise Unsupported("its levels can't move that far")
    value = int.from_bytes(data, "big")
    total = len(data) * 8
    for bit, gain in frame.gains:
        shift = total - (skip * 8 + bit) - 8
        value = (value & ~(0xFF << shift)) | ((gain + steps) << shift)
    return value.to_bytes(len(data), "big")


def rate_index(sample_rate: int) -> int:
    if sample_rate not in ADTS_RATES:
        raise Unsupported("an AAC sample rate the standard has no bands for")
    return ADTS_RATES.index(sample_rate)


# --- Matroska checksums ---------------------------------------------------------------

def fix_matroska_checksums(path: Path, changed: list[int]) -> int:
    """Redo the CRC-32 of every Matroska cluster holding a changed byte. Returns how
    many were redone. FFmpeg writes one into every cluster; mkvmerge doesn't."""
    from leveler.lossless import CLUSTER, CRC32, SEGMENT, _element
    if not changed:
        return 0
    changed = sorted(set(changed))
    redone = 0
    with path.open("r+b") as f:
        head = f.read(64)
        eid, start, size = _element(head, 0)
        f.seek(start + size)
        head = f.read(16)
        eid, seg_rel, seg_size = _element(head, 0)
        if eid != SEGMENT:
            raise Unsupported("not a Matroska file")
        pos = start + size + seg_rel
        end = path.stat().st_size if seg_size is None else pos + seg_size
        i = 0
        while pos < end and i < len(changed):
            f.seek(pos)
            head = f.read(16)
            if len(head) < 2:
                break
            eid, rel, size = _element(head, 0)
            if size is None:
                raise Unsupported("a Matroska cluster of unknown size")
            body, stop = pos + rel, pos + rel + size
            if changed[i] < stop:
                if changed[i] < body:
                    raise Unsupported("a changed byte fell outside the audio")
                if eid == CLUSTER:
                    f.seek(body)
                    first = f.read(6)
                    if len(first) == 6 and first[0] == CRC32 and first[1] == 0x84:
                        f.seek(body + 6)
                        crc = zlib.crc32(f.read(stop - body - 6))
                        f.seek(body + 2)
                        f.write(crc.to_bytes(4, "little"))
                        redone += 1
                while i < len(changed) and changed[i] < stop:
                    i += 1
            pos = stop
    return redone
