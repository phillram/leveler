"""Changing the volume of files that can't be changed losslessly, by re-encoding
their sound and nothing else.

The file is rewritten in the same kind of container. Every video, subtitle and
cover picture is copied packet for packet; attachments, chapters, tags, track
names, languages and flags come across too. Each audio track that needs a change
is decoded, turned up or down, held under a ceiling by the limiter where a peak
would clip, and encoded again with the codec it had, at its own sample rate and
channel layout, and at a generous bitrate so that one more generation costs as
little as possible. Lossless codecs (FLAC, ALAC, PCM) stay lossless, at their
own bit depth, dithered. A track that needs no change is copied as it is, and an
AAC or Opus track beside the re-encoded ones still changes losslessly: AAC by
the global gains in each packet as it's copied (aac.py), Opus by its header.

compare() then checks that everything except that sound came through unchanged.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable

import av
import numpy as np

from leveler import aac, lossless
from leveler.loudness import R128, Limiter
from leveler.media import Cancelled, ReadError, _message
from leveler.replaygain import Analyzer
from leveler.tags import is_volume

# Decoded codec -> the encoder that writes it again
ENCODERS = {
    "aac": "aac", "opus": "libopus", "mp3": "libmp3lame", "ac3": "ac3", "eac3": "eac3",
    "mp2": "mp2", "flac": "flac", "alac": "alac",
    "pcm_s16le": "pcm_s16le", "pcm_s24le": "pcm_s24le", "pcm_s32le": "pcm_s32le",
    "pcm_f32le": "pcm_f32le", "pcm_s16be": "pcm_s16be", "pcm_s24be": "pcm_s24be",
}
LOSSLESS = {"flac", "alac"} | {c for c in ENCODERS if c.startswith("pcm_")}
MP4_EXTS = (".mp4", ".m4v", ".m4a", ".m4b", ".mov")
MATROSKA_EXTS = (".mkv", ".mka", ".webm")
CONTAINER_EXTS = MP4_EXTS + MATROSKA_EXTS + (".flac", ".wav", ".aif", ".aiff")

GAP_SECONDS = 0.005         # timestamps this far from where the sound has got to are a gap
CEILING_LOSSY = -1.0        # dBTP: room for the encoder's own overshoot
CEILING_LOSSLESS = -0.3     # dBTP
# Tags that describe the encoding rather than the content, and may change
TECHNICAL_TAGS = {"encoder", "duration", "bps", "number_of_frames", "number_of_bytes",
                  "_statistics_writing_app", "_statistics_writing_date_utc", "_statistics_tags",
                  "vendor_id", "major_brand", "minor_version", "compatible_brands"}


class Unsupported(Exception):
    """This file can't be re-encoded safely."""


def check(path: Path, streams) -> str:
    """Why the file can't be re-encoded, or "" if it can."""
    ext = path.suffix.lower()
    if ext not in CONTAINER_EXTS:
        return f"Can't rewrite {ext or 'this kind of'} files"
    for s in streams:
        if s.kind == "audio" and s.codec not in ENCODERS:
            return f"No encoder for {s.codec.upper()} audio"
        if s.kind == "data":
            return "It has a data track Leveler can't copy"
        if s.kind == "video" and s.cover and ext not in MP4_EXTS + MATROSKA_EXTS + (".flac",):
            return "Can't carry its cover picture over"
    return ""


def ceiling_for(codec: str) -> float:
    return CEILING_LOSSLESS if codec in LOSSLESS else CEILING_LOSSY


def bit_rate(encoder: str, channels: int, source: int) -> int | None:
    """Generous: a re-encode should sound like its source, not like a copy of a copy."""
    if encoder in ("libmp3lame",):
        return 320_000
    per_channel, top = {"aac": (128_000, 256_000), "libopus": (96_000, 256_000),
                        "ac3": (128_000, 640_000 // max(channels, 1)),
                        "eac3": (128_000, 256_000), "mp2": (192_000, 192_000)}.get(encoder, (0, 0))
    if not per_channel:
        return None
    if channels > 2:
        per_channel = min(per_channel, 96_000)
    wanted = max(per_channel * channels, int(source * 1.25))
    return min(wanted, top * channels)


@dataclass
class TrackPlan:
    index: int                  # stream index in the source
    gain_db: float | None       # re-encode at this gain; None: copy the track's packets
    ceiling_db: float | None    # None: no limiting
    steps: int | None = None    # AAC copied with its global gains moved this many steps
    opus_gain: float | None = None  # Opus copied with this added to its header gain

    @property
    def changes(self) -> bool:
        return self.gain_db is not None or bool(self.steps) or bool(self.opus_gain)


# --- Rewriting ---------------------------------------------------------------------

def rewrite(src: Path, dest: Path, tracks: list[TrackPlan], duration: float,
            progress: Callable[[float], None], cancel: threading.Event) -> list[float]:
    """Write dest: src with the planned audio tracks re-encoded. Returns how far each
    track's limiter dipped at most, in dB (0 where it never did)."""
    ext = dest.suffix.lower()
    try:
        pictures = _attached_pictures(src) if ext in MATROSKA_EXTS else {}
        with av.open(str(src)) as inp, av.open(str(dest), "w", options=_options(src, ext)) as out:
            out.metadata.update(_clean(inp.metadata))
            plans = {t.index: t for t in tracks}
            routes, pipes, stepped = {}, {}, {}
            for s in inp.streams:
                cover = bool(s.disposition & av.stream.Disposition.attached_pic)
                if s.type == "attachment":
                    out.add_attachment(s.name, s.mimetype, bytes(s.data))
                    continue
                if cover:
                    if ext in MATROSKA_EXTS:
                        name = s.metadata.get("filename") or f"cover{s.index}.jpg"
                        mime = s.metadata.get("mimetype") or "image/jpeg"
                        out.add_attachment(name, mime, pictures[s.index])
                    # MP4 and FLAC covers are tags, and come across with them
                    continue
                plan = plans.get(s.index)
                if s.type == "audio" and plan and plan.gain_db is not None:
                    pipe = _Pipe(out, s, plan)
                    pipes[s.index] = pipe
                    o = pipe.stream
                else:
                    o = out.add_stream_from_template(s)
                    o.time_base = s.time_base
                    if plan and plan.steps:
                        stepped[s.index] = (aac.rate_index(s.codec_context.sample_rate),
                                            plan.steps)
                    if plan and plan.opus_gain:
                        o.codec_context.extradata, _ = lossless.set_opus_head_gain(
                            bytes(s.codec_context.extradata or b""), plan.opus_gain)
                o.metadata.update(_clean(s.metadata))
                o.disposition = s.disposition
                routes[s.index] = o
            if chapters := inp.chapters():
                out.set_chapters(chapters)

            wanted = [s for s in inp.streams if s.index in routes]
            for n, packet in enumerate(inp.demux(wanted)):
                if n % 256 == 0:
                    if cancel.is_set():
                        raise Cancelled()
                    if duration and packet.pts is not None and packet.time_base:
                        progress(max(0.0, min(1.0, float(packet.pts * packet.time_base) / duration)))
                index = packet.stream.index
                if index in pipes:
                    pipes[index].feed(packet)
                elif packet.size and index in stepped:
                    rate, steps = stepped[index]
                    new = av.Packet(aac.patch(bytes(packet), rate, steps))
                    new.pts, new.dts, new.duration = packet.pts, packet.dts, packet.duration
                    new.time_base, new.is_keyframe = packet.time_base, packet.is_keyframe
                    new.stream = routes[index]
                    out.mux(new)
                elif packet.size:
                    packet.stream = routes[index]
                    out.mux(packet)
            for pipe in pipes.values():
                pipe.finish()
        progress(1.0)
        return [pipes[t.index].limiter.deepest if t.index in pipes else 0.0 for t in tracks]
    except av.FFmpegError as e:
        raise ReadError(_message(e)) from None
    except (aac.Unsupported, lossless.Unsupported) as e:
        raise Unsupported(str(e)) from None


class _Pipe:
    """One audio track on its way through: decoded, levelled, encoded, muxed."""

    def __init__(self, out, source, plan: TrackPlan):
        ctx = source.codec_context
        self.out, self.source = out, source
        self.rate, self.layout = ctx.sample_rate, ctx.layout.name
        self.channels = ctx.channels
        encoder = ENCODERS[ctx.codec.canonical_name]
        self.stream = s = out.add_stream(encoder, rate=self.rate)
        s.layout = self.layout
        s.time_base = Fraction(1, self.rate)
        self.format, self.bits = _sample_format(encoder, ctx)
        s.format = self.format
        if self.bits:
            s.codec_context.bits_per_raw_sample = self.bits
        if rate := bit_rate(encoder, self.channels, ctx.bit_rate or source.bit_rate or 0):
            s.bit_rate = rate
        self.limiter = Limiter(self.rate, self.channels, plan.gain_db, plan.ceiling_db)
        self.converter = av.AudioResampler(format="fltp", layout=self.layout, rate=self.rate)
        self.pts: int | None = None
        self.expected = 0          # where the next decoded frame should start, in samples
        self.dither = np.random.default_rng(0x1E7E1E7)

    def feed(self, packet) -> None:
        for frame in packet.decode():
            at = round(frame.time * self.rate) if frame.time is not None else None
            if self.pts is None:
                self.pts = self.expected = at or 0
            elif at is not None and abs(at - self.expected) > self.rate * GAP_SECONDS:
                # The sound is written out without gaps, so a gap here would leave
                # everything after it out of step with the picture
                raise Unsupported(f"its sound has a {'gap' if at > self.expected else 'overlap'} "
                                  f"at {self.expected / self.rate:.2f} s, so re-encoding it would "
                                  "put it out of step with the picture")
            self.expected += frame.samples
            for f in self.converter.resample(frame):
                self._write(self.limiter.feed(f.to_ndarray().astype(np.float64)))

    def finish(self) -> None:
        for f in self.converter.resample(None):
            self._write(self.limiter.feed(f.to_ndarray().astype(np.float64)))
        self._write(self.limiter.finish())
        for p in self.stream.encode(None):
            self.out.mux(p)

    def _write(self, pieces: list[np.ndarray]) -> None:
        for x in pieces:
            if not x.shape[1]:
                continue
            frame = av.AudioFrame.from_ndarray(self._samples(x), format=self.format,
                                               layout=self.layout)
            frame.sample_rate = self.rate
            frame.pts, frame.time_base = self.pts or 0, Fraction(1, self.rate)
            self.pts = (self.pts or 0) + x.shape[1]
            for p in self.stream.encode(frame):
                self.out.mux(p)

    def _samples(self, x: np.ndarray) -> np.ndarray:
        """In the encoder's own sample format, so no conversion happens after this.
        Integer formats get TPDF dither at their real bit depth."""
        fmt = av.AudioFormat(self.format)
        if fmt.name.startswith("flt") or fmt.name.startswith("dbl"):
            data = x.astype(np.float32 if fmt.name.startswith("flt") else np.float64)
        else:
            bits = self.bits or fmt.bits
            scale = 2 ** (bits - 1)
            noise = self.dither.random(x.shape) - self.dither.random(x.shape)
            q = np.clip(np.round(x * scale + noise), -scale, scale - 1)
            container = 16 if fmt.name.startswith("s16") else 32
            q = q * 2 ** (container - bits)
            data = q.astype(np.int16 if container == 16 else np.int32)
        return np.ascontiguousarray(data if fmt.is_planar else data.T.reshape(1, -1))


def _sample_format(encoder: str, ctx) -> tuple[str, int]:
    """(the encoder's sample format, bits per sample when that's narrower than the format)."""
    formats = [f.name for f in av.Codec(encoder, "w").audio_formats or []]
    if encoder not in LOSSLESS:
        for name in ("fltp", "flt", "s16p", "s16"):
            if name in formats:
                return name, 0
        return formats[0], 0
    bits = ctx.bits_per_raw_sample or ctx.format.bits
    if ctx.format.name.startswith("flt"):
        return next(f for f in formats if f.startswith("flt")), 0
    want = ("s16", "s16p") if bits <= 16 else ("s32", "s32p")
    name = next(f for f in formats if f in want)
    return name, (bits if 16 < bits < 32 else 0)


def _attached_pictures(path: Path) -> dict[int, bytes]:
    with av.open(str(path)) as c:
        wanted = [s for s in c.streams if s.disposition & av.stream.Disposition.attached_pic]
        found: dict[int, bytes] = {}
        if wanted:
            for packet in c.demux(wanted):
                if packet.size and packet.stream.index not in found:
                    found[packet.stream.index] = bytes(packet)
                if len(found) == len(wanted):
                    break
    return found


def _options(src: Path, ext: str) -> dict:
    """MP4s whose index comes first (so they start playing while still loading) keep
    it first."""
    if ext in MP4_EXTS and _mp4_index_first(src):
        return {"movflags": "+faststart"}
    return {}


def _mp4_index_first(path: Path) -> bool:
    with path.open("rb") as f:
        while header := f.read(8):
            if len(header) < 8:
                return False
            size, kind = int.from_bytes(header[:4], "big"), header[4:]
            if kind == b"moov":
                return True
            if kind == b"mdat":
                return False
            if size == 1:
                size = int.from_bytes(f.read(8), "big") - 8
            elif size == 0:
                return False
            f.seek(size - 8, 1)
    return False


def _clean(metadata) -> dict:
    """Tags worth carrying over: not the ones that describe the old encoding, which
    the new file writes for itself."""
    return {k: v for k, v in metadata.items()
            if k.lower() not in TECHNICAL_TAGS and not k.lower().startswith("_statistics")}


# --- Checking -------------------------------------------------------------------------

def compare(src: Path, new: Path, changed: set[int], cancel: threading.Event) -> str:
    """The first way new differs from src other than the sound of the re-encoded audio
    tracks (stream indexes in changed). Empty when there's none."""
    a, b = _summary(src, changed, cancel), _summary(new, changed, cancel)
    if a["tags"] != b["tags"]:
        name = next(k for k in sorted(set(a["tags"]) | set(b["tags"]))
                    if a["tags"].get(k) != b["tags"].get(k))
        return f"its tag {name} came out different"
    for key in ("streams", "chapters", "attachments", "covers", "packets"):
        if a[key] != b[key]:
            return {"streams": "its tracks", "tags": "its tags", "chapters": "its chapters",
                    "attachments": "its attachments", "covers": "its cover picture",
                    "packets": "its video or subtitle data"}[key] + " came out different"
    return ""


def _summary(path: Path, changed: set[int], cancel: threading.Event) -> dict:
    with av.open(str(path)) as c:
        streams, covers, attachments, wanted = [], [], [], []
        for s in c.streams:
            ctx = getattr(s, "codec_context", None)
            entry = [s.type, ctx.codec.canonical_name if ctx and ctx.codec else "?",
                     int(s.disposition),
                     sorted((k.lower(), v) for k, v in _clean(s.metadata).items())]
            if s.type == "audio":
                entry += [ctx.sample_rate, ctx.channels]
            streams.append(entry)
            if s.type == "attachment":
                attachments.append((s.name, s.mimetype, hashlib.md5(bytes(s.data)).hexdigest()))
            elif s.disposition & av.stream.Disposition.attached_pic:
                covers.append(s)
            elif s.type in ("video", "subtitle") or (s.type == "audio" and s.index not in changed):
                wanted.append(s)
        tags = {k.lower(): v for k, v in _clean(c.metadata).items() if not is_volume(k)}
        chapters = [(Fraction(ch["start"]) * ch["time_base"], Fraction(ch["end"]) * ch["time_base"],
                     ch.get("metadata", {}).get("title")) for ch in c.chapters()]
        cover_data = sorted(hashlib.md5(data).hexdigest()
                            for data in _attached_pictures(path).values()) if covers else []
        packets = []
        if wanted:
            order = {s.index: n for n, s in enumerate(wanted)}
            for n, packet in enumerate(c.demux(wanted)):
                if n % 256 == 0 and cancel.is_set():
                    raise Cancelled()
                if not packet.size:
                    continue
                tb = packet.time_base

                def at(t):
                    return None if t is None else Fraction(t) * tb
                packets.append((order[packet.stream.index], at(packet.pts), at(packet.dts),
                                packet.size, hashlib.md5(bytes(packet)).hexdigest()))
            packets.sort(key=lambda p: (p[0], p[2] if p[2] is not None else -1, p[1] or 0))
    return {"streams": streams, "tags": tags, "chapters": chapters,
            "attachments": sorted(attachments), "covers": cover_data,
            "packets": packets}


# --- Rehearsing ---------------------------------------------------------------------

def rehearse(src: Path, index: int, gain_db: float, ceiling_db: float,
             cancel: threading.Event) -> tuple[float | None, float | None, float]:
    """Run one track through the limiter without writing anything: (its loudness
    after on MP3Gain's scale, in LUFS, how far the limiter dipped). Limiting takes
    a little loudness off, so a heavily limited track is aimed again from this."""
    try:
        with av.open(str(src)) as c:
            stream = next(s for s in c.streams if s.index == index)
            ctx = stream.codec_context
            limiter = Limiter(ctx.sample_rate, ctx.channels, gain_db, ceiling_db)
            converter = av.AudioResampler(format="fltp", layout=ctx.layout.name, rate=ctx.sample_rate)
            analyzer = Analyzer(ctx.sample_rate)
            meter = R128(ctx.sample_rate, [ch.name for ch in ctx.layout.channels])

            def take(pieces):
                for x in pieces:
                    analyzer.feed(x * 32768)
                    meter.feed(x)
            for n, packet in enumerate(c.demux(stream)):
                if n % 256 == 0 and cancel.is_set():
                    raise Cancelled()
                for frame in packet.decode():
                    for f in converter.resample(frame):
                        take(limiter.feed(f.to_ndarray().astype(np.float64)))
            take(limiter.finish())
            gain = analyzer.gain()
            return (89.0 - gain if gain is not None else None, meter.integrated(), limiter.deepest)
    except av.FFmpegError as e:
        raise ReadError(_message(e)) from None
