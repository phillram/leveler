"""Changing an MP3's volume without re-encoding it, the way MP3Gain does.

Every granule of every frame carries an 8-bit "global gain": the scale its audio
is decoded at, in steps of 1.5 dB. Adding the same number of steps to all of them
changes the volume and nothing else. The rules are MP3Gain's (mp3gain.c,
changeGain): the Xing/Info header frame is left alone, a gain of 0 (silence)
stays 0, and CRC-protected frames get their checksum redone. Adding the opposite
number of steps gives back the original frames, byte for byte.

A gain only has room to move between 1 and 255. Encoders often put 255 in a
granule that carries no audio data at all (part2_3_length 0), such as the closing
frames, so it decodes to silence at any gain. Where such an empty granule has no
room for the change it is left as it is, which leaves the sound exactly the same.
A granule that does carry audio and has no room refuses the change.

The undo record and figures go in an APE tag in MP3Gain's own format, so MP3Gain
reads them, shows the right numbers and can undo the change.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

STEP_DB = 5 * math.log10(2)  # 1.505 dB

_BITRATES = {  # kbps, Layer III
    1: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


class Unsupported(Exception):
    """This MP3 can't be changed losslessly."""


@dataclass
class Frame:
    pos: int
    length: int
    version: int        # 3 = MPEG-1, 2 = MPEG-2, 0 = MPEG-2.5
    mono: bool
    protected: bool     # has a CRC

    @property
    def side(self) -> int:
        """Where the side info starts."""
        return self.pos + (6 if self.protected else 4)

    @property
    def side_length(self) -> int:
        if self.version == 3:
            return 17 if self.mono else 32
        return 9 if self.mono else 17

    def gain_bits(self) -> list[int]:
        """Bit offsets, from the start of the file, of each granule's global gain."""
        if self.version == 3:  # MPEG-1: two granules
            start, channels, granule = (18, 1, 59) if self.mono else (20, 2, 59)
            count = 2 * channels
        else:                  # MPEG-2/2.5: one granule
            start, channels, granule = (9, 1, 63) if self.mono else (10, 2, 63)
            count = channels
        return [self.side * 8 + start + n * granule + 21 for n in range(count)]


def _frame_at(data, pos: int) -> Frame | None:
    if pos + 4 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xE0 != 0xE0:
        return None
    b1, b2, b3 = data[pos + 1], data[pos + 2], data[pos + 3]
    version, layer = (b1 >> 3) & 3, (b1 >> 1) & 3
    bitrate_index, rate_index = b2 >> 4, (b2 >> 2) & 3
    # Bitrate index 0 is "free format", which MP3Gain can't handle either: treated
    # as junk, so a free-format file ends up with no frames and is refused
    if version == 1 or layer != 1 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    bitrate = _BITRATES[1 if version == 3 else 2][bitrate_index] * 1000
    length = (144 if version == 3 else 72) * bitrate // _RATES[version][rate_index] + ((b2 >> 1) & 1)
    return Frame(pos, length, version, (b3 >> 6) == 3, not (b1 & 1))


def _audio_start(data) -> int:
    """Past an ID3v2 tag, if there is one."""
    if data[:3] == b"ID3" and len(data) >= 10:
        size = 0
        for b in data[6:10]:
            size = (size << 7) | (b & 0x7F)
        return 10 + size + (10 if data[5] & 0x10 else 0)
    return 0


def frames(data) -> list[Frame]:
    """Every audio frame, in order, minus a Xing/Info header frame."""
    found: list[Frame] = []
    pos, end = _audio_start(data), len(data)
    while pos + 4 <= end:
        frame = _frame_at(data, pos)
        # A frame is only trusted if another frame or a tag follows it, or the data
        # ends there
        if frame and pos + frame.length <= end:
            following = pos + frame.length
            if not found or following + 4 > end or _frame_at(data, following) or \
                    bytes(data[following:following + 3]) in (b"TAG", b"APE", b"LYR", b"ID3"):
                found.append(frame)
                pos = following
                continue
        if found and data[pos:pos + 3] in (b"TAG", b"APE", b"LYR"):
            break
        pos += 1  # junk between frames: look for the next one
    if not found:
        raise Unsupported("no MP3 frames found")
    first = found[0]
    tag = first.side + first.side_length
    if bytes(data[tag:tag + 4]) in (b"Xing", b"Info"):
        found.pop(0)
    return found


def _get8(data, bit: int) -> int:
    byte, shift = divmod(bit, 8)
    return (((data[byte] << 8) | data[byte + 1]) >> (8 - shift)) & 0xFF


def _set8(data, bit: int, value: int) -> None:
    byte, shift = divmod(bit, 8)
    two = (data[byte] << 8) | data[byte + 1]
    mask = 0xFF << (8 - shift)
    two = (two & ~mask) | (value << (8 - shift))
    data[byte], data[byte + 1] = (two >> 8) & 0xFF, two & 0xFF


def gain_range(data) -> tuple[int, int]:
    """(lowest, highest) global gain, as MP3Gain reports them in its tag. Its analysis
    never decodes the final frame, so that frame isn't counted (it is still changed)."""
    found = frames(data)
    gains = [_get8(data, bit) for f in found[:-1] or found for bit in f.gain_bits()]
    return min(gains), max(gains)


def _bits(data, bit: int, count: int) -> int:
    value = 0
    for n in range(bit, bit + count):
        byte, shift = divmod(n, 8)
        value = (value << 1) | ((data[byte] >> (7 - shift)) & 1)
    return value


def _empty(data, gain_bit: int) -> bool:
    """True if the granule whose global gain is at gain_bit carries no audio data: its
    part2_3_length, 21 bits before the gain, is 0."""
    return _bits(data, gain_bit - 21, 12) == 0


def apply(data: bytearray, steps: int) -> int:
    """Add steps (1.5 dB each) to every frame, in place. Returns the frames changed.
    Refuses rather than let a gain carrying audio hit 0 or 255, which couldn't be
    undone exactly. Empty granules without room for the change are left as they are."""
    found = frames(data)
    if not steps:
        return 0

    def room(gain: int) -> bool:
        return 1 <= gain + steps <= 255

    for frame in found:
        for bit in frame.gain_bits():
            gain = _get8(data, bit)
            if gain and not room(gain) and not _empty(data, bit):
                raise Unsupported("some of its frames are already at the end of MP3's "
                                  "volume range, so a change that big couldn't be undone "
                                  "exactly")
    for frame in found:
        for bit in frame.gain_bits():
            gain = _get8(data, bit)
            if gain and room(gain):  # 0 is silence; MP3Gain leaves it alone too
                _set8(data, bit, gain + steps)
        if frame.protected:
            _write_crc(data, frame)
    return len(found)




def _write_crc(data: bytearray, frame: Frame) -> None:
    """CRC-16 over header bytes 2-3 and the side info, as mp3gain's crcWriteHeader."""
    crc = 0xFFFF
    covered = bytes(data[frame.pos + 2:frame.pos + 4]) + \
        bytes(data[frame.side:frame.side + frame.side_length])
    for byte in covered:
        value = byte << 8
        for _ in range(8):
            value <<= 1
            crc <<= 1
            if (crc ^ value) & 0x10000:
                crc ^= 0x8005
    data[frame.pos + 4], data[frame.pos + 5] = (crc >> 8) & 0xFF, crc & 0xFF


def only_gains_differ(old, new) -> bool:
    """True if two MP3s have the same frames at the same sizes, differing only in their
    gain fields (and the CRCs over them). Tags around the frames are compared elsewhere."""
    a, b = frames(old), frames(new)
    if len(a) != len(b):
        return False
    for fa, fb in zip(a, b):
        if (fa.length, fa.version, fa.mono, fa.protected) != (fb.length, fb.version, fb.mono, fb.protected):
            return False
        x = bytearray(old[fa.pos:fa.pos + fa.length])
        y = bytearray(new[fb.pos:fb.pos + fb.length])
        for bit in fa.gain_bits():  # blank the gain fields, then everything else must match
            _set8(x, bit - fa.pos * 8, 0)
            _set8(y, bit - fa.pos * 8, 0)
        if fa.protected:
            x[4:6] = y[4:6] = b"\0\0"
        if x != y:
            return False
    return True


# --- MP3Gain's APE tag ------------------------------------------------------------------

def update_mp3gain_tag(path: Path, steps: int, track_gain: float, track_peak: float,
                       low: int, high: int) -> None:
    """Record a change of steps, and the file's fresh figures, where MP3Gain keeps them.
    track_gain is the dB to 89 after the change; track_peak is on a 0-1 scale."""
    from mutagen.apev2 import APEv2, APENoHeaderError

    try:
        tag = APEv2(path)
    except APENoHeaderError:
        tag = APEv2()
    undo = tag.get("MP3GAIN_UNDO")
    left = right = 0
    wrap = "N"
    if undo is not None:
        parts = str(undo).split(",")
        try:
            left, right = int(parts[0]), int(parts[1])
            wrap = parts[2] if len(parts) > 2 else "N"
        except (ValueError, IndexError):
            left = right = 0
    tag["MP3GAIN_UNDO"] = f"{left - steps:+04d},{right - steps:+04d},{wrap}"
    tag["MP3GAIN_MINMAX"] = f"{low:03d},{high:03d}"
    tag["REPLAYGAIN_TRACK_GAIN"] = f"{track_gain:<+9.6f}"[:9] + " dB"
    tag["REPLAYGAIN_TRACK_PEAK"] = f"{track_peak:<8.6f}"
    change = steps * STEP_DB
    for key in list(tag.keys()):
        name = key.upper()
        if name == "REPLAYGAIN_ALBUM_GAIN":
            try:
                value = float(str(tag[key]).split()[0]) - change
                tag[key] = f"{value:<+9.6f}"[:9] + " dB"
            except ValueError:
                del tag[key]
        elif name == "REPLAYGAIN_ALBUM_PEAK":
            try:
                tag[key] = f"{float(str(tag[key])) * 2 ** (steps / 4):<8.6f}"
            except ValueError:
                del tag[key]
        elif name == "MP3GAIN_ALBUM_MINMAX":
            del tag[key]  # album-wide; MP3Gain works it out again on its next album pass

    # An ID3v1 tag has to stay the last 128 bytes, where players look for it, with
    # the APE tag before it (as MP3Gain writes them). mutagen would append the APE
    # tag after it, so take it off, save, and put it back.
    with path.open("rb") as f:
        f.seek(-128, 2)
        tail = f.read(128)
    id3v1 = tail if tail[:3] == b"TAG" else b""
    if id3v1:
        with path.open("r+b") as f:
            f.truncate(path.stat().st_size - 128)
    try:
        tag.save(path)
    finally:
        if id3v1:
            with path.open("ab") as f:
                f.write(id3v1)
