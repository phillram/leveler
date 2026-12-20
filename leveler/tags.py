"""Tags that describe a file's volume, and checking nothing else changed.

ReplayGain and Opus's R128 tags tell a player how far to turn a file up or down.
Once its volume has changed by some amount they'd be off by exactly that much,
and a player would adjust it twice, so they're shifted to match: track and album
alike, the way MP3Gain shifts the ones in its own APE tag. Apple's iTunNORM can't
be shifted; it's removed, and iTunes works it out again.

MP3Gain's own APE tag is handled in mp3.py; this handles the ID3 tag beside it, the
comments in Opus and FLAC files, and MP4 tags.

When a file's sound is re-encoded, FFmpeg writes the new file's tags itself and
keeps only the ones it knows. copy_tags() then puts back every tag exactly as it
was, cover pictures included.
"""

from __future__ import annotations

import re
from pathlib import Path

import mutagen
from mutagen.apev2 import APEv2, APENoHeaderError
from mutagen.id3 import ID3, RVA2, TXXX
from mutagen.mp4 import MP4, MP4FreeForm

GAIN_KEYS = ("replaygain_track_gain", "replaygain_album_gain")
PEAK_KEYS = ("replaygain_track_peak", "replaygain_album_peak")
R128_KEYS = ("r128_track_gain", "r128_album_gain")
STALE_KEYS = ("itunnorm",)
# Describes the old encoding (iTunes' gapless timing), so isn't carried over a re-encode
ENCODING_KEYS = ("itunsmpb",)
# Tags allowed to differ after a change: these, and MP3Gain's own bookkeeping
VOLUME_KEYS = GAIN_KEYS + PEAK_KEYS + R128_KEYS + STALE_KEYS + ENCODING_KEYS + (
    "mp3gain_undo", "mp3gain_minmax", "mp3gain_album_minmax")
MP4_EXTS = (".mp4", ".m4v", ".m4a", ".m4b", ".mov")


def update_gain_tags(path: Path, gain_db: float, peak: float) -> list[str]:
    """The file just got gain_db louder (negative: quieter) and its peak is now peak.
    Shift the tags that describe its volume to match. Returns what changed."""
    f = mutagen.File(path)
    if f is None or f.tags is None:
        return []
    notes: list[str] = []
    if isinstance(f, MP4):
        _mp4(f.tags, gain_db, notes)
        if notes:
            f.save()
    elif isinstance(f.tags, ID3):
        _id3(f.tags, gain_db, notes)
        if notes:
            f.save(v2_version=3 if f.tags.version[1] == 3 else 4)
    elif hasattr(f.tags, "extend"):  # Vorbis comments, as in Opus files
        _vorbis(f.tags, gain_db, notes)
        if notes:
            f.save()
    return notes


def _shift_gain(text: str, gain_db: float) -> str | None:
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text or "")
    return f"{float(match[0]) - gain_db:+.2f} dB" if match else None


def _scale_peak(text: str, gain_db: float) -> str | None:
    try:
        return f"{float(text) * 10 ** (gain_db / 20):.6f}"
    except (TypeError, ValueError):
        return None


def _vorbis(tags, gain_db: float, notes: list[str]) -> None:
    for key in list(tags.keys()):
        low, values = key.lower(), tags[key]
        new = None
        if low in GAIN_KEYS:
            new = _shift_gain(values[0], gain_db)
        elif low in PEAK_KEYS:
            new = _scale_peak(values[0], gain_db)
        elif low in R128_KEYS:  # whole 1/256 dB steps, relative to the header gain
            try:
                new = str(int(values[0]) - round(gain_db * 256))
            except ValueError:
                pass
        elif low in STALE_KEYS:
            del tags[key]
            notes.append(f"{key} removed")
        if new is not None:
            tags[key] = [new]
            notes.append(f"{key} shifted to match")


def _mp4(tags, gain_db: float, notes: list[str]) -> None:
    """iTunes-style freeform tags: ----:com.apple.iTunes:replaygain_track_gain."""
    for key in list(tags.keys()):
        name = key.split(":")[-1].lower()
        if not key.startswith("----:"):
            continue
        if name in STALE_KEYS:
            del tags[key]
            notes.append(f"{key.split(':')[-1]} removed")
            continue
        shift = _shift_gain if name in GAIN_KEYS else _scale_peak if name in PEAK_KEYS else None
        if not shift:
            continue
        old = tags[key][0]
        if new := shift(bytes(old).decode("utf-8", "replace"), gain_db):
            tags[key] = [MP4FreeForm(new.encode("utf-8"), dataformat=old.dataformat)]
            notes.append(f"{key.split(':')[-1]} shifted to match")


def _id3(tags, gain_db: float, notes: list[str]) -> None:
    for key, frame in list(tags.items()):
        desc = getattr(frame, "desc", "").lower()
        if key.startswith("TXXX:") and desc in GAIN_KEYS + PEAK_KEYS:
            shift = _shift_gain if desc in GAIN_KEYS else _scale_peak
            if new := shift(str(frame.text[0]), gain_db):
                tags.add(TXXX(encoding=frame.encoding, desc=frame.desc, text=[new]))
                notes.append(f"{frame.desc} shifted to match")
        elif key.startswith("RVA2:"):
            tags.add(RVA2(desc=frame.desc, channel=frame.channel,
                          gain=frame.gain - gain_db, peak=frame.peak))
            notes.append(f"RVA2 {frame.desc} shifted to match")
        elif key.startswith(("TXXX:", "COMM:")) and desc in STALE_KEYS:
            del tags[key]
            notes.append(f"{frame.desc} removed")


# --- Copying, after a re-encode ---------------------------------------------------------

def copy_tags(src: Path, dest: Path) -> None:
    """Give dest exactly src's tags and pictures, for the kinds of file whose tags
    FFmpeg doesn't carry over completely: MP4, FLAC, and WAV/AIFF with ID3."""
    ext = src.suffix.lower()
    if ext in MP4_EXTS:
        a, b = MP4(src), MP4(dest)
        if b.tags is None:
            b.add_tags()
        b.tags.clear()
        for key, value in (a.tags or {}).items():
            if key.split(":")[-1].lower() not in ENCODING_KEYS:
                b.tags[key] = value
        b.save()
    elif ext == ".flac":
        from mutagen.flac import FLAC
        a, b = FLAC(src), FLAC(dest)
        b.clear_pictures()
        for picture in a.pictures:
            b.add_picture(picture)
        if b.tags is None:
            b.add_tags()
        del b.tags[:]
        for key, value in a.tags or []:
            b.tags.append((key, value))
        b.save()
    elif ext in (".wav", ".aif", ".aiff"):
        a, b = mutagen.File(src), mutagen.File(dest)
        if a is not None and isinstance(a.tags, ID3) and b is not None:
            if b.tags is None:
                b.add_tags()
            b.tags.clear()
            for frame in a.tags.values():
                b.tags.add(frame)
            b.save()


# --- Comparing ------------------------------------------------------------------------

def differences(a: Path, b: Path) -> str:
    """The first tag that differs between two files, ignoring the ones that describe
    volume. Empty when they match."""
    for name, read in (("tag", _main_tags), ("APE tag", _ape_tags)):
        before, after = read(a), read(b)
        for key in sorted(set(before) | set(after)):
            if before.get(key) != after.get(key):
                return f"{name} {key}"
    return ""


def is_volume(key: str) -> bool:
    key = key.lower()
    return any(key.endswith(k) or k in key.split(":") for k in VOLUME_KEYS) or \
        key.startswith("rva2")


def _main_tags(path: Path) -> dict[str, str]:
    f = mutagen.File(path)
    if f is None or f.tags is None:
        return {}
    if isinstance(f.tags, ID3):
        return {key: repr(frame) for key, frame in f.tags.items() if not is_volume(key)}
    result: dict[str, str] = {}
    for key, value in f.tags.items():
        if not is_volume(key):
            result[key.lower()] = repr(value)
    return result


def _ape_tags(path: Path) -> dict[str, str]:
    if path.suffix.lower() != ".mp3":
        return {}
    try:
        tags = APEv2(path)
    except (APENoHeaderError, mutagen.MutagenError):
        return {}
    return {key.lower(): repr(value) for key, value in tags.items() if not is_volume(key)}
