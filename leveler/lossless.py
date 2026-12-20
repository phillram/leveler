"""Changing the volume of Opus audio without re-encoding it.

Every Opus stream starts with a header holding an "output gain" that players
must apply (RFC 7845), in 1/256 dB. Setting it changes the volume exactly; the
audio packets are never touched. The header sits at the start of an .opus/.ogg
file, in the track list of an MKV, MKA or WebM file, and in an MP4's sample
description (its "dOps" box, RFC 7845's MP4 mapping).

Both edits change a few bytes in place, plus the checksum that covers them.
The file keeps its size, and everything else in it stays byte for byte the same.

(MP3 is handled in mp3.py.)
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass


class Unsupported(Exception):
    """This file can't be changed losslessly."""


def _gain_bytes(old: int, gain_db: float) -> int:
    return max(-32768, min(32767, old + round(gain_db * 256)))


# --- Ogg Opus ----------------------------------------------------------------------

def _ogg_crc(page: bytes) -> int:
    crc = 0
    for byte in page:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def _opus_head(data) -> tuple[int, int]:
    """(where the output gain is, where the first page ends)."""
    if data[:4] != b"OggS" or len(data) < 28:
        raise Unsupported("not an Ogg file")
    segments = data[26]
    body = 27 + segments
    size = sum(data[27:body])
    if data[body:body + 8] != b"OpusHead" or len(data) < body + size:
        raise Unsupported("not an Opus file")
    if struct.unpack_from("<I", data, 22)[0] != _ogg_crc(
            bytes(data[:22]) + b"\0\0\0\0" + bytes(data[26:body + size])):
        raise Unsupported("its first page is damaged")
    return body + 16, body + size


def ogg_opus_apply(data: bytearray, gain_db: float) -> float:
    """Add gain_db to the header's output gain. Returns the change actually made (it's
    stored in steps of 1/256 dB)."""
    at, page_end = _opus_head(data)
    old = struct.unpack_from("<h", data, at)[0]
    new = _gain_bytes(old, gain_db)
    struct.pack_into("<h", data, at, new)
    data[22:26] = b"\0\0\0\0"
    data[22:26] = struct.pack("<I", _ogg_crc(bytes(data[:page_end])))
    return (new - old) / 256


# --- Matroska / WebM -----------------------------------------------------------------

EBML, SEGMENT, CLUSTER, TRACKS = 0x1A45DFA3, 0x18538067, 0x1F43B675, 0x1654AE6B
TRACK_ENTRY, TRACK_TYPE, CODEC_ID, CODEC_PRIVATE, CRC32 = 0xAE, 0x83, 0x86, 0x63A2, 0xBF
AUDIO = 2


@dataclass
class _Master:
    start: int          # first byte of its contents
    end: int
    crc: int | None     # where its CRC-32 value is, if it has one


def _vint(data, pos: int, keep_marker: bool) -> tuple[int, int]:
    if pos >= len(data):
        raise Unsupported("the file ends early")
    first, length, mask = data[pos], 1, 0x80
    while length <= 8 and not first & mask:
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(data):
        raise Unsupported("damaged Matroska data")
    value = first if keep_marker else first & (mask - 1)
    for b in data[pos + 1:pos + length]:
        value = (value << 8) | b
    return value, length


def _element(data, pos: int) -> tuple[int, int, int | None]:
    """(id, where its contents start, their size or None if unknown)."""
    eid, n = _vint(data, pos, keep_marker=True)
    size, m = _vint(data, pos + n, keep_marker=False)
    return eid, pos + n + m, None if size == (1 << (7 * m)) - 1 else size


def _children(data, master: _Master):
    pos = master.start
    while pos < master.end:
        eid, start, size = _element(data, pos)
        if size is None or start + size > master.end:
            raise Unsupported("damaged Matroska data")
        yield eid, start, size
        pos = start + size


def _master(data, start: int, size: int) -> _Master:
    master = _Master(start, start + size, None)
    first = next(_children(data, master), None)
    if first and first[0] == CRC32:
        if first[2] != 4:
            raise Unsupported("damaged Matroska checksum")
        master.crc = first[1]
        if struct.unpack_from("<I", data, master.crc)[0] != zlib.crc32(
                bytes(data[master.crc + 4:master.end])):
            raise Unsupported("its track list fails its own checksum")
    return master


@dataclass
class OpusTracks:
    gains: list[int | None]     # where each audio track's output gain is, in order;
                                # None for an AAC track, which changes another way (aac.py)
    masters: list[_Master]      # innermost first: whose checksums cover the gains


def matroska_opus_tracks(data) -> OpusTracks:
    """Find the Opus headers in the start of a Matroska file. Every audio track has to
    be Opus or AAC, or the file can't be changed losslessly as a whole."""
    eid, start, size = _element(data, 0)
    if eid != EBML or size is None:
        raise Unsupported("not a Matroska file")
    eid, seg_start, seg_size = _element(data, start + size)
    if eid != SEGMENT:
        raise Unsupported("not a Matroska file")
    pos, seg_end = seg_start, len(data) if seg_size is None else min(len(data), seg_start + seg_size)
    while pos < seg_end:
        eid, start, size = _element(data, pos)
        if eid == CRC32 and pos == seg_start:
            raise Unsupported("the whole file has a checksum")
        if eid == CLUSTER or size is None:
            break
        if eid == TRACKS:
            if start + size > len(data):
                raise Unsupported("its track list is too far into the file")
            return _opus_in(data, _master(data, start, size))
        pos = start + size
    raise Unsupported("its track list comes after the audio")


def _opus_in(data, tracks: _Master) -> OpusTracks:
    found = OpusTracks([], [])
    for eid, start, size in _children(data, tracks):
        if eid != TRACK_ENTRY:
            continue
        entry = _master(data, start, size)
        kind, codec, private = None, b"", None
        for cid, cstart, csize in _children(data, entry):
            if cid == TRACK_TYPE:
                kind = int.from_bytes(data[cstart:cstart + csize], "big")
            elif cid == CODEC_ID:
                codec = bytes(data[cstart:cstart + csize]).rstrip(b"\0")
            elif cid == CODEC_PRIVATE:
                private = (cstart, csize)
        if kind != AUDIO:
            continue
        if codec.startswith(b"A_AAC"):
            found.gains.append(None)
            continue
        if codec != b"A_OPUS" or not private or private[1] < 19 or \
                data[private[0]:private[0] + 8] != b"OpusHead":
            name = codec.decode("ascii", "replace").removeprefix("A_") or "unknown"
            raise Unsupported(f"it has {name} audio, which can't change losslessly")
        found.gains.append(private[0] + 16)
        if entry.crc is not None:
            found.masters.append(entry)
    if not found.gains:
        raise Unsupported("no audio track")
    if tracks.crc is not None:
        found.masters.append(tracks)
    return found


def matroska_opus_apply(data: bytearray,
                        gains_db: list[float | None]) -> tuple[list[float | None], int]:
    """Add each gain to its Opus track's output gain (None: not an Opus track, or no
    change), and redo the checksums that cover them. Returns the changes actually
    made, and how many checksums were redone."""
    tracks = matroska_opus_tracks(data)
    if len(gains_db) != len(tracks.gains):
        raise Unsupported("its audio tracks don't match what was measured")
    applied: list[float | None] = []
    for at, gain_db in zip(tracks.gains, gains_db):
        if at is None or gain_db is None:
            applied.append(None)
            continue
        old = struct.unpack_from("<h", data, at)[0]
        new = _gain_bytes(old, gain_db)
        struct.pack_into("<h", data, at, new)
        applied.append((new - old) / 256)
    for master in tracks.masters:  # inner ones first: the outer checksum covers them
        struct.pack_into("<I", data, master.crc, zlib.crc32(bytes(data[master.crc + 4:master.end])))
    return applied, len(tracks.masters)


def opus_header_gain(data, matroska: bool) -> list[float]:
    """The output gains already set, in dB."""
    if matroska:
        return [struct.unpack_from("<h", data, at)[0] / 256
                for at in matroska_opus_tracks(data).gains if at is not None]
    at, _ = _opus_head(data)
    return [struct.unpack_from("<h", data, at)[0] / 256]


def set_opus_head_gain(extradata: bytes, gain_db: float) -> tuple[bytes, float]:
    """An OpusHead (as FFmpeg keeps it, whatever the container) with gain_db added to
    its output gain. Returns it and the change actually made."""
    if len(extradata) < 19 or extradata[:8] != b"OpusHead":
        raise Unsupported("its Opus header is missing")
    data = bytearray(extradata)
    old = struct.unpack_from("<h", data, 16)[0]
    new = _gain_bytes(old, gain_db)
    struct.pack_into("<h", data, 16, new)
    return bytes(data), (new - old) / 256


# --- MP4 -------------------------------------------------------------------------------
# moov > trak > (tkhd: track ID) mdia > minf > stbl > stsd > Opus > dOps, whose output
# gain is big-endian, 8 bytes into its contents

_MP4_PATH = (b"minf", b"stbl", b"stsd")
_AUDIO_ENTRY = 8 + 20       # SampleEntry, then AudioSampleEntry's fields, before its boxes


def _boxes(data, start: int, end: int):
    """(type, where its contents start, where it ends) for each box in data[start:end]."""
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            if pos + 16 > end:
                raise Unsupported("damaged MP4 data")
            size, header = struct.unpack_from(">Q", data, pos + 8)[0], 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise Unsupported("damaged MP4 data")
        yield kind, pos + header, pos + size
        pos += size


def _mp4_moov(f) -> tuple[int, bytes]:
    """(where the moov box's contents start in the file, its contents)."""
    f.seek(0, 2)
    size = f.tell()
    pos = 0
    while pos + 8 <= size:
        f.seek(pos)
        head = f.read(16)
        box, kind = struct.unpack_from(">I4s", head)
        header = 8
        if box == 1:
            box, header = struct.unpack_from(">Q", head, 8)[0], 16
        elif box == 0:
            box = size - pos
        if box < header:
            raise Unsupported("damaged MP4 data")
        if kind == b"moov":
            f.seek(pos + header)
            return pos + header, f.read(box - header)
        pos += box
    raise Unsupported("its MP4 index (moov) is missing")


def mp4_opus_gains(path) -> dict[int, int]:
    """Where each Opus track's output gain is in an MP4 file, by track ID."""
    with open(path, "rb") as f:
        base, moov = _mp4_moov(f)
    found: dict[int, int] = {}
    for kind, start, end in _boxes(moov, 0, len(moov)):
        if kind != b"trak":
            continue
        track_id = where = None
        for child, cstart, cend in _boxes(moov, start, end):
            if child == b"tkhd":
                version = moov[cstart]
                track_id = struct.unpack_from(">I", moov, cstart + (20 if version == 1 else 12))[0]
            elif child == b"mdia":
                where = _find_dops(moov, cstart, cend)
        if track_id is not None and where is not None:
            found[track_id] = base + where
    return found


def _find_dops(moov: bytes, start: int, end: int) -> int | None:
    for name in _MP4_PATH:
        match = next(((s, e) for k, s, e in _boxes(moov, start, end) if k == name), None)
        if match is None:
            return None
        start, end = match
    start += 8                                  # stsd: version, flags, entry count
    for kind, estart, eend in _boxes(moov, start, end):
        if kind == b"Opus":
            for child, cstart, cend in _boxes(moov, estart + _AUDIO_ENTRY, eend):
                if child == b"dOps" and cend - cstart >= 10:
                    return cstart + 8
    return None


def mp4_opus_apply(path, gains_db: dict[int, float]) -> dict[int, float]:
    """Add gains to the Opus tracks' output gains in an MP4 file, in place, by track
    ID. Returns the changes actually made."""
    where = mp4_opus_gains(path)
    applied = {}
    with open(path, "r+b") as f:
        for track_id, gain_db in gains_db.items():
            if track_id not in where:
                raise Unsupported("its Opus settings (dOps) are missing")
            f.seek(where[track_id])
            old = struct.unpack(">h", f.read(2))[0]
            new = _gain_bytes(old, gain_db)
            f.seek(where[track_id])
            f.write(struct.pack(">h", new))
            applied[track_id] = (new - old) / 256
    return applied
