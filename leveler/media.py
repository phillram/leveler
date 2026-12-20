"""Reading media files: what's in them, their decoded sound, and a fingerprint of
every packet. All in-process, with PyAV (FFmpeg's libraries, built into Leveler).
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import av
import numpy as np

from leveler.loudness import R128, TruePeak
from leveler.replaygain import Analyzer

av.logging.set_level(av.logging.PANIC)  # problems surface as exceptions, not console noise


class Cancelled(Exception):
    pass


class ReadError(Exception):
    pass


@dataclass
class Stream:
    index: int
    kind: str               # "audio", "video", "subtitle", "attachment", "data"
    codec: str
    sample_rate: int = 0
    channels: int = 0
    bit_rate: int = 0
    cover: bool = False     # a picture attached as cover art
    profile: str = ""       # e.g. "LC" or "HE-AAC"
    id: int = 0             # the container's own track number


@dataclass
class Contents:
    duration: float
    streams: list[Stream]


@dataclass
class Loudness:
    gain: float | None      # dB to 89 (MP3Gain's "dB gain"); None if too short to tell
    peak: float             # largest sample, 0-1 scale (above 1 it clips)
    samples: int            # how many were decoded, per channel
    lufs: float | None = None       # integrated loudness; None if too short or silent
    blocks: np.ndarray | None = None    # power of each 400 ms block, to predict a change
    true_peak: float = 0.0          # loudest point between samples too, 0-1 scale
    start: float | None = None      # time of the first sample, seconds


def contents(path: Path) -> Contents:
    try:
        with av.open(str(path)) as c:
            streams = []
            for s in c.streams:
                ctx = getattr(s, "codec_context", None)  # data streams have none
                streams.append(Stream(
                    index=s.index, kind=s.type,
                    codec=ctx.codec.canonical_name if ctx and ctx.codec else "?",  # "mp3", not "mp3float"
                    sample_rate=getattr(ctx, "sample_rate", 0) or 0,
                    channels=getattr(ctx, "channels", 0) or 0,
                    bit_rate=getattr(s, "bit_rate", 0) or getattr(ctx, "bit_rate", 0) or 0,
                    cover=bool(s.disposition & av.stream.Disposition.attached_pic),
                    profile=(getattr(ctx, "profile", None) or "") if ctx else "",
                    id=s.id or 0))
            duration = c.duration / av.time_base if c.duration else 0.0
            if not duration:
                duration = max((float(s.duration * s.time_base) for s in c.streams
                                if s.duration and s.time_base), default=0.0)
            return Contents(duration=duration, streams=streams)
    except av.FFmpegError as e:
        raise ReadError(_message(e)) from None


def loudness(path: Path, index: int, untrimmed: bool, duration: float,
             progress: Callable[[float], None], cancel: threading.Event) -> Loudness:
    """Decode one audio stream and analyze it, on MP3Gain's scale and in LUFS.
    untrimmed keeps the encoder's delay and padding, as MP3Gain's decoder does;
    without it, numbers drift by up to 0.1 dB from MP3Gain's."""
    try:
        with av.open(str(path)) as c:
            stream = next(s for s in c.streams if s.index == index)
            if untrimmed:
                stream.codec_context.options = {"flags2": "+skip_manual"}
            analyzer = Analyzer(stream.codec_context.sample_rate)
            meter = true_peak = None
            converter = None
            samples, start = 0, None
            for packet in c.demux(stream):
                if cancel.is_set():
                    raise Cancelled()
                for frame in packet.decode():
                    if frame.format.name not in ("fltp", "dblp"):
                        converter = converter or av.AudioResampler(format="fltp")
                        decoded = [f.to_ndarray() for f in converter.resample(frame)]
                        array = np.concatenate(decoded, axis=1) if decoded else np.zeros((1, 0))
                    else:
                        array = frame.to_ndarray()
                    if meter is None:
                        names = [ch.name for ch in frame.layout.channels][:array.shape[0]]
                        meter, true_peak = R128(frame.sample_rate, names), TruePeak()
                        if frame.time is not None:
                            start = frame.time
                    array = array.astype(np.float64)
                    analyzer.feed(array * 32768)
                    meter.feed(array)
                    true_peak.feed(array)
                    samples += array.shape[1]
                    if duration and frame.time is not None:
                        progress(max(0.0, min(1.0, frame.time / duration)))
            gain = analyzer.gain()
            return Loudness(gain=gain, peak=analyzer.peak / 32768, samples=samples,
                            lufs=meter.integrated() if meter else None,
                            blocks=meter.blocks() if meter else None,
                            true_peak=true_peak.finish() if true_peak else 0.0, start=start)
    except av.FFmpegError as e:
        raise ReadError(_message(e)) from None


def _samples(path: Path, index: int, untrimmed: bool, cancel: threading.Event):
    """Decoded samples of one audio stream, in pieces, as float64 (channels, n)."""
    with av.open(str(path)) as c:
        stream = next(s for s in c.streams if s.index == index)
        if untrimmed:
            stream.codec_context.options = {"flags2": "+skip_manual"}
        converter = av.AudioResampler(format="fltp")
        for n, packet in enumerate(c.demux(stream)):
            if n % 256 == 0 and cancel.is_set():
                raise Cancelled()
            for frame in packet.decode():
                for f in converter.resample(frame):
                    yield f.to_ndarray().astype(np.float64)


def scaled_difference(a: Path, b: Path, index: int, factor: float, untrimmed: bool,
                      cancel: threading.Event) -> float:
    """The largest difference between b's samples and a's multiplied by factor, on a
    full-scale-is-1 scale. Infinity if they don't even have the same number."""
    try:
        left, right = _samples(a, index, untrimmed, cancel), _samples(b, index, untrimmed, cancel)
        pending_a = pending_b = np.zeros((0, 0))
        worst = 0.0
        while True:
            while pending_a.shape[1] == 0:
                chunk = next(left, None)
                if chunk is None:
                    break
                pending_a = chunk
            while pending_b.shape[1] == 0:
                chunk = next(right, None)
                if chunk is None:
                    break
                pending_b = chunk
            if pending_a.shape[1] == 0 or pending_b.shape[1] == 0:
                return worst if pending_a.shape[1] == pending_b.shape[1] == 0 else float("inf")
            if pending_a.shape[0] != pending_b.shape[0]:
                return float("inf")
            n = min(pending_a.shape[1], pending_b.shape[1])
            worst = max(worst, float(np.abs(pending_b[:, :n] - pending_a[:, :n] * factor).max()))
            pending_a, pending_b = pending_a[:, n:], pending_b[:, n:]
    except av.FFmpegError as e:
        raise ReadError(_message(e)) from None


def packets(path: Path, cancel: threading.Event, with_hash: bool = True) -> list[tuple]:
    """(stream, pts, dts, duration, size, hash) for every audio, video and subtitle
    packet. Cover art is left to the tag comparison."""
    result = []
    try:
        with av.open(str(path)) as c:
            wanted = [s for s in c.streams if s.type in ("audio", "video", "subtitle")
                      and not s.disposition & av.stream.Disposition.attached_pic]
            if not wanted:
                return []
            for n, packet in enumerate(c.demux(wanted)):
                if n % 256 == 0 and cancel.is_set():
                    raise Cancelled()
                if packet.size == 0:
                    continue  # end-of-stream marker
                digest = hashlib.md5(bytes(packet)).hexdigest() if with_hash else ""
                result.append((packet.stream.index, packet.pts, packet.dts, packet.duration,
                               packet.size, digest))
    except av.FFmpegError as e:
        raise ReadError(_message(e)) from None
    return result


def _message(e: Exception) -> str:
    text = getattr(e, "strerror", None) or str(e)
    return text.split(": '")[0].strip() or type(e).__name__
