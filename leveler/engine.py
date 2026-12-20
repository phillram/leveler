"""Measuring loudness, and changing it. Everything happens inside Leveler: no
other program is run.

Loudness is on one of two scales:

    mp3gain     MP3Gain's decibels, where 89.0 is ReplayGain's "normal volume". The
                analysis is MP3Gain's own algorithm (replaygain.py), and MP3s are
                decoded the way MP3Gain decodes them, so the numbers match MP3Gain's.
    lufs        EBU R128 loudness (loudness.py), what broadcasters and streaming
                services use. Closer to how loud people hear things.

Changes are lossless wherever the format allows, track by track:

    MP3                     the volume stored in each frame, in 1.5 dB steps,
                            changed exactly as MP3Gain changes it (mp3.py)
    AAC (LC)                the same, as aacgain does it, in MP4, Matroska and
                            .aac files (aac.py)
    Opus                    the output gain in its header, exact: in .opus/.ogg,
                            Matroska's track list and MP4's dOps box (lossless.py)

Anything else is changed only when re-encoding is allowed (Target.reencode), and
then only the sound of those tracks is re-encoded; the picture and everything
else is copied, and any AAC or Opus tracks beside them still change losslessly
(reencode.py).

Every change is made on a copy and checked before it replaces anything (see
_verify and _verify_rewrite). A file that fails a check is left exactly as it was.
"""

from __future__ import annotations

import math
import os
import shutil
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from leveler import aac, lossless, loudness, media, mp3, reencode, tags
from leveler.media import Cancelled  # noqa: F401  (part of this module's interface)

MUSIC_EXTS = (".mp3", ".opus", ".ogg", ".oga", ".mka", ".m4a", ".m4b", ".aac", ".flac", ".wav",
              ".aif", ".aiff", ".wv", ".wma")
VIDEO_EXTS = (".mkv", ".webm", ".mp4", ".m4v", ".mov", ".avi", ".wmv", ".flv", ".ts",
              ".mts", ".m2ts", ".mpg", ".mpeg", ".3gp")
OGG_EXTS = (".opus", ".ogg", ".oga")
MATROSKA_EXTS = (".mkv", ".mka", ".webm", ".mk3d")
MP4_EXTS = reencode.MP4_EXTS
# How one audio track changes
STEPS = "steps"                         # losslessly, in 1.5 dB steps (MP3, AAC)
EXACT = "exact"                         # losslessly, exactly (Opus's header gain)
REENCODE = "reencode"                   # its sound re-encoded

REFERENCE = 89.0                        # ReplayGain's normal volume, in MP3Gain's dB
LUFS_REFERENCE = -18.0                  # a comfortable default in LUFS
SCALES = ("mp3gain", "lufs")
MP3_STEP_DB = mp3.STEP_DB               # 1.505 dB: one step of an MP3's global gain
FULL_SCALE = 32767 / 32768              # the loudest a sample can be without clipping
HEAD_BYTES = 4 << 20                    # how much of a Matroska file to search for its tracks
TOLERANCE_DB = 0.06                     # how close a re-measurement must be to the plan
REENCODE_TOLERANCE_DB = 0.2             # the same, after a lossy encoder has had its say
# A file whose sound would have to be re-encoded is left alone when it's already this
# close: well under what anyone can hear, and it means normalizing the same files
# again never re-encodes them again
REENCODE_CLOSE_ENOUGH_DB = 0.5
EXACT_SAMPLES = 1e-5                    # how closely a lossless change must scale every sample
AIM_DB = 0.05                           # how close a limited track is aimed at the target


class LevelerError(Exception):
    pass


class NotLossless(LevelerError):
    """This file can't be changed without re-encoding it, so it's left alone."""


@dataclass
class Target:
    volume: float = REFERENCE           # MP3Gain's "target normal volume", or LUFS
    prevent_clipping: bool = True       # lossless: lower the change; re-encoded: limit peaks
    scale: str = "mp3gain"              # "mp3gain" or "lufs"
    reencode: bool = False              # re-encode the sound of files that can't change losslessly


@dataclass
class Track:
    index: int                          # stream index in the file
    codec: str
    sample_rate: int
    channels: int
    bit_rate: int | None
    profile: str = ""                   # e.g. "LC" or "HE-AAC"
    id: int = 0                         # the container's own track number (MP4's track ID)
    how: str = ""                       # STEPS, EXACT or REENCODE

    def describe(self) -> str:
        rate = f"{self.sample_rate / 1000:g}k" if self.sample_rate else "?"
        bits = f" {self.bit_rate // 1000}k" if self.bit_rate else ""
        return f"{self.codec} {rate}{bits} {self.channels}ch"


@dataclass
class Info:
    duration: float
    tracks: list[Track]
    streams: list[str]                  # every stream's kind and codec, to check nothing went missing
    route: str = ""                     # "mp3", "ogg", "matroska", "mp4" or "adts" when
                                        # every track can change losslessly; else ""
    reason: str = ""                    # why not, when route is ""
    rewrite_reason: str = ""            # why its sound can't be re-encoded either; "" if it can

    def describe(self) -> str:
        if not self.tracks:
            return "no audio"
        text = self.tracks[0].describe()
        return text + (f" +{len(self.tracks) - 1} more" if len(self.tracks) > 1 else "")


@dataclass
class Measurement:
    volume: float                       # dB, MP3Gain's scale
    peak: float                         # largest sample; above 1.0 it clips
    samples: int = 0                    # decoded per channel, to check none go missing
    lufs: float = float("nan")          # EBU R128 integrated loudness
    true_peak: float = 0.0              # loudest point, between samples too
    start: float | None = None          # when its sound starts, seconds
    track: int = 0                      # which of the file's audio tracks
    blocks: Any = field(default=None, repr=False, compare=False)  # LUFS block powers

    def level(self, scale: str) -> float:
        return self.lufs if scale == "lufs" else self.volume

    def predict(self, scale: str, change: float) -> float:
        """Its level after changing it by change dB. In LUFS that's worked out from its
        blocks, since quiet ones cross the gate as the level moves."""
        if scale == "lufs" and self.blocks is not None:
            after = loudness.integrated(self.blocks, change)
            if after is not None:
                return after
        return self.level(scale) + change

    def gain_to(self, scale: str, target: float) -> float:
        """The change that brings it to target exactly."""
        if scale == "lufs" and self.blocks is not None:
            gain = loudness.gain_to(self.blocks, target)
            if gain is not None:
                return gain
        return target - self.level(scale)

    @property
    def silent(self) -> bool:
        return self.peak <= 0 or not math.isfinite(self.volume)

    @property
    def clipping(self) -> bool:
        return self.peak > FULL_SCALE


@dataclass
class Plan:
    """What normalizing one track will do."""
    wanted: float                       # dB to reach the target exactly: MP3Gain's "track gain"
    change: float                       # dB it will actually move
    steps: int | None = None            # MP3 only: in 1.5 dB steps
    held_back: bool = False             # lossless: lowered so it won't clip
    method: str = ""                    # "lossless", "reencode", or "" if it can't change
    limited: bool = False               # re-encoded: its loudest peaks will be held down


@dataclass
class Result:
    measured: list[Measurement]         # re-measured after the change
    changes: list[float]                # dB each track moved
    unchanged: bool = False
    notes: list[str] = field(default_factory=list)
    method: str = "lossless"            # how it was changed: "lossless" or "reencode"


# --- Reading files ----------------------------------------------------------------

def probe(path: Path) -> Info:
    try:
        found = media.contents(path)
    except media.ReadError as e:
        raise LevelerError(f"Couldn't read this file: {e}") from None
    tracks = [Track(index=s.index, codec=s.codec, sample_rate=s.sample_rate,
                    channels=s.channels, bit_rate=s.bit_rate or None, profile=s.profile,
                    id=s.id)
              for s in found.streams if s.kind == "audio"]
    info = Info(duration=found.duration, tracks=tracks,
                streams=[f"{s.kind}:{s.codec}" for s in found.streams])
    info.route, info.reason = _route(path, tracks)
    if not info.route and tracks:
        info.rewrite_reason = reencode.check(path, found.streams)
    for track in tracks:
        track.how = _how(path, track)
    return info


def _plain_aac(track: Track) -> bool:
    return track.codec == "aac" and track.profile in ("LC", "")


def _how(path: Path, track: Track) -> str:
    """How one track changes, in a container that can be rewritten if need be."""
    ext = path.suffix.lower()
    if track.codec == "mp3" and ext == ".mp3":
        return STEPS
    if _plain_aac(track) and ext in MP4_EXTS + MATROSKA_EXTS + (".aac",):
        return STEPS
    if track.codec == "opus" and ext in OGG_EXTS + MP4_EXTS + MATROSKA_EXTS:
        return EXACT
    return REENCODE


def method(info: Info, target: Target) -> str:
    """How a file would be changed: "lossless", "reencode", or "" when it can't be."""
    if info.route:
        return "lossless"
    if target.reencode and info.tracks and not info.rewrite_reason:
        return "reencode"
    return ""


def why_not(info: Info, target: Target) -> str:
    """Why a file can't be changed, for when method() is ""."""
    if target.reencode and info.tracks and info.rewrite_reason:
        return info.rewrite_reason
    if info.tracks and not info.rewrite_reason:
        return f"{info.reason} (Re-encode when needed would change it)"
    return info.reason


def ceiling(info: Info) -> float:
    """How high a re-encoded file's peaks may go, dBTP."""
    tracks = [t for t in info.tracks if t.how == REENCODE] or info.tracks
    return min(reencode.ceiling_for(t.codec) for t in tracks)


def _route(path: Path, tracks: list[Track]) -> tuple[str, str]:
    ext, codecs = path.suffix.lower(), [t.codec for t in tracks]
    if not tracks:
        return "", "No audio"
    if ext == ".mp3" and codecs == ["mp3"]:
        return "mp3", ""
    if ext in OGG_EXTS and codecs == ["opus"]:
        return "ogg", ""
    each = all(t.codec == "opus" or _plain_aac(t) for t in tracks)
    if ext in MATROSKA_EXTS and each:
        return "matroska", ""
    if ext in MP4_EXTS and each:
        return "mp4", ""
    if ext == ".aac" and len(tracks) == 1 and _plain_aac(tracks[0]):
        return "adts", ""
    others = sorted({t.profile if t.codec == "aac" else t.codec.upper()
                     for t in tracks if not (t.codec == "opus" or _plain_aac(t))}) or ["Opus"]
    return "", f"Can't change {'/'.join(others)} audio losslessly"


def measure(path: Path, info: Info, progress: Callable[[float], None],
            cancel: threading.Event) -> list[Measurement]:
    """Volume and peak of each audio track, by MP3Gain's analysis. MP3s are decoded
    without trimming the encoder's delay, as MP3Gain does, so the numbers agree."""
    if not info.tracks:
        raise LevelerError("No audio in this file")
    results = []
    for n, track in enumerate(info.tracks):
        span = 1 / len(info.tracks)
        try:
            found = media.loudness(path, track.index, untrimmed=track.codec == "mp3",
                                   duration=info.duration,
                                   progress=lambda f: progress((n + f) * span), cancel=cancel)
        except media.ReadError as e:
            raise LevelerError(f"Couldn't decode this file: {e}") from None
        except Cancelled:
            raise
        except Exception as e:  # e.g. a sample rate ReplayGain has no filter for
            raise LevelerError(str(e) or type(e).__name__) from None
        volume = REFERENCE - found.gain if found.gain is not None else float("nan")
        results.append(Measurement(
            volume=volume, peak=found.peak, samples=found.samples,
            lufs=found.lufs if found.lufs is not None else float("nan"),
            true_peak=found.true_peak, start=found.start, track=n, blocks=found.blocks))
    progress(1.0)
    return results


def plan(m: Measurement, info: Info, target: Target) -> Plan:
    """How far a track will move. Losslessly, the way MP3Gain does it: to the nearest
    1.5 dB step for MP3s (exact for Opus), and, when preventing clipping, no further
    than its loudest sample allows. Re-encoded: exactly to the target, with the
    limiter holding down any peaks that would go over the ceiling."""
    how = method(info, target)
    style = info.tracks[m.track].how if m.track < len(info.tracks) else REENCODE
    level = m.level(target.scale)
    if m.silent or not math.isfinite(level):
        return Plan(wanted=0.0, change=0.0, steps=0 if style == STEPS else None, method=how)
    wanted = m.gain_to(target.scale, target.volume)
    if how == "reencode" and style == REENCODE:
        if abs(wanted) < REENCODE_CLOSE_ENOUGH_DB:
            return Plan(wanted=wanted, change=0.0, method=how)
        over = m.true_peak * 10 ** (wanted / 20) > 10 ** (ceiling(info) / 20)
        return Plan(wanted=wanted, change=wanted, method=how,
                    limited=target.prevent_clipping and over)
    if style == STEPS:
        steps = _round_half_away(wanted / MP3_STEP_DB)
        held = False
        if target.prevent_clipping and m.peak * 2 ** (steps / 4) > FULL_SCALE:
            steps = math.floor(4 * math.log2(FULL_SCALE / m.peak))
            held = True
        return Plan(wanted=wanted, change=steps * MP3_STEP_DB, steps=steps, held_back=held,
                    method=how)
    change, held = wanted, False
    if target.prevent_clipping and m.peak * 10 ** (change / 20) > FULL_SCALE:
        change, held = 20 * math.log10(FULL_SCALE / m.peak), True
    change = math.floor(change * 256) / 256 if held else round(change * 256) / 256
    return Plan(wanted=wanted, change=change, held_back=held, method=how)


def verdict(m: Measurement, info: Info, target: Target) -> str:
    """One phrase on how a measured track compares with the target."""
    if m.silent or not math.isfinite(m.level(target.scale)):
        return "Silent"
    p = plan(m, info, target)
    if abs(p.change) < 0.01:
        return "On target"
    return "Too quiet" if p.change > 0 else "Too loud"


# --- Changing files ---------------------------------------------------------------

def normalize(src: Path, dest: Path, info: Info, measurements: list[Measurement],
              target: Target, progress: Callable[[float], None],
              cancel: threading.Event, keep_date: bool = True) -> Result:
    """Write a copy of src to dest at the target volume: losslessly where it can be,
    otherwise by re-encoding its sound if target.reencode allows. dest may be src
    itself: the copy is checked, then swapped in. Raises NotLossless for files that
    can't be changed, and LevelerError if a check fails; src is untouched either way.

    keep_date gives the copy the original's date modified. Leave it off when
    replacing the original, so backup and sync tools see that it changed."""
    how = method(info, target)
    if not how:
        raise NotLossless(why_not(info, target))
    plans = [plan(m, info, target) for m in measurements]
    changes = [p.change for p in plans]
    if all(abs(c) < 0.01 for c in changes):
        if dest != src:
            copy_as_is(src, dest, keep_date)
        return Result(measured=measurements, changes=[0.0] * len(changes), unchanged=True)
    if how == "reencode":
        return _rewrite(src, dest, info, measurements, plans, target, progress, cancel, keep_date)

    temp = dest.with_name(f"{dest.stem}.leveler-partial{dest.suffix}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    _check_space(src, dest)
    notes: list[str] = []
    budget = None       # how many bytes the change may touch, where that's known
    try:
        try:
            if info.route == "mp3":
                data = bytearray(src.read_bytes())
                mp3.apply(data, plans[0].steps)
                temp.write_bytes(data)
            elif info.route == "ogg":
                shutil.copyfile(src, temp)
                with temp.open("r+b") as f:
                    head = bytearray(f.read(HEAD_BYTES))
                    changes = [lossless.ogg_opus_apply(head, changes[0])]
                    f.seek(0)
                    f.write(head)
            else:
                changes, budget = _change_tracks(src, temp, info, plans, progress, cancel)
        except aac.Unsupported as e:
            temp.unlink(missing_ok=True)
            if target.reencode and not reencode.check(src, media.contents(src).streams):
                # Not plain AAC-LC after all: the sound is re-encoded instead
                fallback = replace(info, route="", reason=f"Can't change it losslessly: {e}",
                                   tracks=[replace(t, how=REENCODE if t.codec == "aac" else t.how)
                                           for t in info.tracks])
                result = normalize(src, dest, fallback, measurements, target, progress, cancel,
                                   keep_date)
                result.notes.insert(0, f"couldn't be changed losslessly ({e}), so its sound "
                                       "was re-encoded")
                return result
            raise LevelerError(f"Not changed: {e}. The original is untouched.") from None
        except (mp3.Unsupported, lossless.Unsupported) as e:
            raise LevelerError(f"Not changed: {e}. The original is untouched.") from None
        start = 0.2 if info.route in ("mp3", "ogg") else 0.3
        progress(start)
        after = _verify(src, temp, info, measurements, changes, plans,
                        lambda f: progress(start + (1 - start) * f), cancel, budget)
        mp4_tags = info.route in ("mp4", "adts") and len(changes) == 1
        before_tags = media.packets(temp, cancel) if mp4_tags else None
        if info.route == "mp3":
            low, high = mp3.gain_range(temp.read_bytes())
            mp3.update_mp3gain_tag(temp, plans[0].steps, REFERENCE - after[0].volume,
                                   after[0].peak, low, high)
        if info.route in ("mp3", "ogg") or mp4_tags:
            notes += tags.update_gain_tags(temp, changes[0], after[0].peak)
        if difference := tags.differences(src, temp):
            raise LevelerError(f"Not changed: its tags came out different ({difference}). "
                               "The original is untouched.")
        if info.route == "mp3" and not mp3.only_gains_differ(src.read_bytes(), temp.read_bytes()):
            raise LevelerError("Not changed: writing its tags disturbed its audio. "
                               "The original is untouched.")
        if before_tags is not None and media.packets(temp, cancel) != before_tags:
            raise LevelerError("Not changed: writing its tags disturbed its audio. "
                               "The original is untouched.")
        if keep_date:
            stat = src.stat()
            os.utime(temp, (stat.st_atime, stat.st_mtime))
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    if any(p.held_back for p in plans):
        notes.append("held back to keep it from clipping")
    progress(1.0)
    return Result(measured=after, changes=changes, notes=list(dict.fromkeys(notes)))


def _change_tracks(src: Path, temp: Path, info: Info, plans: list[Plan],
                   progress: Callable[[float], None],
                   cancel: threading.Event) -> tuple[list[float], int]:
    """Change each audio track of an MKV, MP4 or .aac file losslessly in a copy: Opus
    by its header gain, AAC by its frames' global gains. Returns the changes made and
    how many bytes that may have touched."""
    changes = [p.change for p in plans]
    budget = 0
    opus = [n for n, t in enumerate(info.tracks) if t.how == EXACT and abs(changes[n]) >= 0.01]
    steps = [n for n, t in enumerate(info.tracks) if t.how == STEPS and plans[n].steps]
    found = aac.scan(src, [info.tracks[n].index for n in steps],
                     lambda f: progress(0.3 * f), cancel) if steps else []
    shutil.copyfile(src, temp)
    if opus and info.route == "matroska":
        with temp.open("r+b") as f:
            head = bytearray(f.read(HEAD_BYTES))
            applied, checksums = lossless.matroska_opus_apply(
                head, [changes[n] if n in opus else None for n in range(len(info.tracks))])
            f.seek(0)
            f.write(head)
        for n in opus:
            changes[n] = applied[n]
        budget += 2 * len(opus) + 4 * checksums
    elif opus:
        applied = lossless.mp4_opus_apply(temp, {info.tracks[n].id: changes[n] for n in opus})
        for n in opus:
            changes[n] = applied[info.tracks[n].id]
        budget += 2 * len(opus)
    if steps:
        changed = aac.apply(temp, found, [plans[n].steps for n in steps])
        checksums = aac.fix_matroska_checksums(temp, changed) if info.route == "matroska" else 0
        budget += len(changed) + 4 * checksums
    return changes, budget


def _check_space(src: Path, dest: Path) -> None:
    """A copy is made before anything is replaced, so it needs room."""
    need = src.stat().st_size + (64 << 20)
    free = shutil.disk_usage(dest.parent).free
    if free < need:
        raise LevelerError(f"Not changed: the drive needs {need / 1e9:.1f} GB free for the "
                           f"copy, and has {free / 1e9:.1f} GB. The original is untouched.")


def _rewrite(src: Path, dest: Path, info: Info, measurements: list[Measurement],
             plans: list[Plan], target: Target, progress: Callable[[float], None],
             cancel: threading.Event, keep_date: bool) -> Result:
    """Re-encode the sound of the tracks that need changing; copy everything else."""
    temp = dest.with_name(f"{dest.stem}.leveler-partial{dest.suffix}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    _check_space(src, dest)
    top = ceiling(info) if target.prevent_clipping else None
    tracks, expected, notes = [], [], []
    try:
        for n, (track, m, p) in enumerate(zip(info.tracks, measurements, plans)):
            if m.silent or abs(p.change) < 0.01:
                tracks.append(reencode.TrackPlan(track.index, None, None))
                expected.append(None)
                continue
            if track.how != REENCODE:           # lossless, while the rest is rewritten
                tracks.append(reencode.TrackPlan(
                    track.index, None, None, steps=p.steps if track.how == STEPS else None,
                    opus_gain=p.change if track.how == EXACT else None))
                expected.append(m.predict(target.scale, p.change))
                continue
            gain, level = p.change, m.predict(target.scale, p.change)
            if p.limited:
                gain, level = _aim(src, track.index, gain, top, target, cancel)
            tracks.append(reencode.TrackPlan(track.index, gain, top))
            expected.append(level)
            progress(0.1 * (n + 1) / len(info.tracks))
        try:
            dips = reencode.rewrite(src, temp, tracks, info.duration,
                                    lambda f: progress(0.1 + 0.5 * f), cancel)
        except media.ReadError as e:
            raise LevelerError(f"Not changed: re-encoding it failed ({e}). "
                               "The original is untouched.") from None
        except reencode.Unsupported as e:
            raise LevelerError(f"Not changed: {e}. The original is untouched.") from None
        tags.copy_tags(src, temp)
        if len(info.tracks) == 1 and tracks[0].changes:
            notes += tags.update_gain_tags(temp, plans[0].change, 0.0)
        after = _verify_rewrite(src, temp, info, measurements, tracks, expected, plans, target,
                                lambda f: progress(0.6 + 0.4 * f), cancel)
        if keep_date:
            stat = src.stat()
            os.utime(temp, (stat.st_atime, stat.st_mtime))
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    for dip in dips:
        if dip >= 0.05:
            notes.append(f"its loudest peaks were held down, by up to {dip:.1f} dB")
    scale = target.scale
    changes = [a.level(scale) - b.level(scale) if t.gain_db is not None else
               p.change if t.changes else 0.0
               for a, b, t, p in zip(after, measurements, tracks, plans)]
    progress(1.0)
    rewritten = any(t.gain_db is not None for t in tracks)
    return Result(measured=after, changes=changes, notes=list(dict.fromkeys(notes)),
                  method="reencode" if rewritten else "lossless")


def _aim(src: Path, index: int, gain: float, top: float, target: Target,
         cancel: threading.Event) -> tuple[float, float]:
    """Holding peaks down takes a little loudness off with them. Rehearse the change
    and aim again until it lands on the target. Returns (gain, the level it gives)."""
    level = None
    for _ in range(4):
        try:
            volume, lufs, _dip = reencode.rehearse(src, index, gain, top, cancel)
        except media.ReadError as e:
            raise LevelerError(f"Couldn't decode this file: {e}") from None
        level = lufs if target.scale == "lufs" else volume
        if level is None:
            break
        miss = target.volume - level
        if abs(miss) < AIM_DB:
            break
        gain += miss
    return gain, level if level is not None else target.volume


def copy_as_is(src: Path, dest: Path, keep_date: bool) -> None:
    """Copy src to dest unchanged, by way of a partial file, so dest is never half there."""
    temp = dest.with_name(f"{dest.stem}.leveler-partial{dest.suffix}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(src, temp)
        if keep_date:
            stat = src.stat()
            os.utime(temp, (stat.st_atime, stat.st_mtime))
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)


# --- Checking a change before it's kept ---------------------------------------------

def _verify(src: Path, new: Path, info: Info, before: list[Measurement],
            changes: list[float], plans: list[Plan], progress: Callable[[float], None],
            cancel: threading.Event, budget: int | None = None) -> list[Measurement]:
    """Prove the new file is the old one at a new volume, and nothing else. Returns its
    measurements. Raises LevelerError on the first thing that doesn't add up."""
    def fail(why: str):
        raise LevelerError(f"Not changed: {why}. The original is untouched.")

    # Same streams, same length
    after_info = probe(new)
    if after_info.streams != info.streams or after_info.route != info.route:
        fail("its streams came out different")
    if abs(after_info.duration - info.duration) > 0.05:
        fail("its length came out different")
    progress(0.1)

    # The audio and video data. MP3: the same frames, differing only in their gain
    # fields. AAC: the same packets, the audio ones differing only in their gain
    # fields. Opus: every packet byte for byte, and in Matroska only the gain and
    # checksum bytes of the header may differ.
    try:
        if info.route == "mp3":
            if not mp3.only_gains_differ(src.read_bytes(), new.read_bytes()):
                fail("more of its frames changed than their volume")
            same = media.packets(src, cancel, with_hash=False) == \
                media.packets(new, cancel, with_hash=False)
        else:
            # AAC packets differ in their gain fields only; everything else, Opus's
            # included, byte for byte
            moved = {t.index for t, c in zip(info.tracks, changes) if c and t.how == STEPS}
            a, b = media.packets(src, cancel), media.packets(new, cancel)
            same = len(a) == len(b) and all(
                x[:5] == y[:5] and (x[0] in moved or x[5] == y[5]) for x, y in zip(a, b))
    except media.ReadError as e:
        fail(f"it no longer reads cleanly ({e})")
    if not same:
        fail("its audio or video data came out different")
    if info.route == "ogg":
        budget = None
    if budget is not None and (new.stat().st_size != src.stat().st_size
                               or _bytes_differing(src, new) > budget):
        fail("more of the file changed than its volume")
    progress(0.2)

    # Every sample is the old one, scaled by exactly the change: nothing else about
    # the sound moved
    for track, change, p in zip(info.tracks, changes, plans):
        if not change:
            continue
        factor = 2 ** (p.steps / 4) if p.steps is not None else 10 ** (change / 20)
        try:
            error = media.scaled_difference(src, new, track.index, factor,
                                            untrimmed=track.codec == "mp3", cancel=cancel)
        except media.ReadError as e:
            fail(f"it no longer decodes cleanly ({e})")
        if error > EXACT_SAMPLES:
            fail("its sound changed by more than its volume")
    progress(0.4)

    # Decodes in full, and moved by exactly what was planned
    after = measure(new, after_info, lambda f: progress(0.4 + 0.6 * f), cancel)
    for b, a, change in zip(before, after, changes):
        if a.samples != b.samples:
            fail("it no longer decodes completely")
        if b.silent:
            continue
        if abs((a.volume - b.volume) - change) > TOLERANCE_DB:
            fail(f"it measured {a.volume - b.volume:+.2f} dB instead of {change:+.2f} dB")
    return after


def _verify_rewrite(src: Path, new: Path, info: Info, before: list[Measurement],
                    tracks: list, expected: list[float | None], plans: list[Plan],
                    target: Target, progress: Callable[[float], None],
                    cancel: threading.Event) -> list[Measurement]:
    """Prove the new file is the old one with only the planned tracks' sound changed,
    by the amount planned, and that sound complete and in step. Tracks changed
    losslessly must be the old sound scaled exactly."""
    def fail(why: str):
        raise LevelerError(f"Not changed: {why}. The original is untouched.")

    after_info = probe(new)
    if after_info.streams != info.streams:
        fail("its tracks came out different")
    if abs(after_info.duration - info.duration) > 0.1:
        fail(f"its length came out different ({after_info.duration:.2f} s, "
             f"not {info.duration:.2f} s)")
    changed = {t.index for t in tracks if t.gain_db is not None or t.steps}
    try:
        if difference := reencode.compare(src, new, changed, cancel):
            fail(difference)
        for track, t, p in zip(info.tracks, tracks, plans):
            if t.changes and t.gain_db is None:
                factor = 2 ** (t.steps / 4) if t.steps else 10 ** (p.change / 20)
                if media.scaled_difference(src, new, track.index, factor, untrimmed=False,
                                           cancel=cancel) > EXACT_SAMPLES:
                    fail("its sound changed by more than its volume")
    except media.ReadError as e:
        fail(f"it no longer reads cleanly ({e})")
    if difference := tags.differences(src, new):
        fail(f"its tags came out different ({difference})")
    progress(0.3)

    after = measure(new, after_info, lambda f: progress(0.3 + 0.7 * f), cancel)
    for b, a, t, level in zip(before, after, tracks, expected):
        if not t.changes:
            continue
        if a.samples != b.samples:
            fail(f"its sound came out {a.samples - b.samples:+d} samples long")
        if a.start is not None and b.start is not None and abs(a.start - b.start) > 0.001:
            fail(f"its sound came out {1000 * (a.start - b.start):+.0f} ms out of step")
        got = a.level(target.scale)
        if not math.isfinite(got) or abs(got - level) > REENCODE_TOLERANCE_DB:
            fail(f"it measured {got:.2f} instead of {level:.2f}")
        if target.prevent_clipping and a.clipping:
            fail("it would clip")
    return after


def _bytes_differing(a: Path, b: Path) -> int:
    count = 0
    with a.open("rb") as fa, b.open("rb") as fb:
        while chunk := fa.read(1 << 20):
            other = fb.read(len(chunk))
            if chunk != other:
                count += sum(x != y for x, y in zip(chunk, other))
    return count


def _round_half_away(x: float) -> int:
    """How mp3gain rounds: 2.5 is 3, -2.5 is -3."""
    return int(math.floor(abs(x) + 0.5)) * (1 if x >= 0 else -1)


def is_media(path: Path, exts: tuple[str, ...]) -> bool:
    return path.suffix.lower() in exts and ".leveler-partial" not in path.name
