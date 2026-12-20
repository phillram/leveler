"""Make small test files with PyAV: sine tones, optionally with video."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import av
import numpy as np


def make(path: Path, codec: str | list[str], *, seconds: float = 6, db: float = -24,
         rate: int = 44100, channels: int = 2, bit_rate: int | None = None, tracks: int = 1,
         video: str | None = None, options: dict | None = None,
         clicks: bool = False, bits: int = 0) -> Path:
    """A tone at db dBFS (or silence if db is None) for each audio track; clicks adds
    a full-scale blip each second, to give a quiet file loud peaks. codec may list one
    per track; bits=24 writes 24-bit samples where the codec allows."""
    layout = "mono" if channels == 1 else "stereo"
    codecs = codec if isinstance(codec, list) else [codec] * tracks
    with av.open(str(path), "w") as out:
        picture = None
        if video:
            picture = out.add_stream(video, rate=25)
            picture.width, picture.height, picture.pix_fmt = 160, 120, "yuv420p"
        streams = []
        for name in codecs:
            s = out.add_stream(name, rate=rate, options=options or {})
            s.layout = layout
            if bit_rate:
                s.bit_rate = bit_rate
            if bits == 24:
                s.format = next(f.name for f in s.codec_context.codec.audio_formats
                                if f.name.startswith("s32"))
                s.codec_context.bits_per_raw_sample = 24
            streams.append(s)

        total = int(seconds * rate)
        for n, s in enumerate(streams):
            t = np.arange(total) / rate
            level = 0.0 if db is None else 10 ** ((db - 6 * n) / 20)
            wave = (level * np.sin(2 * np.pi * (440 / (n + 1)) * t)).astype(np.float32)
            if clicks:
                wave[(np.arange(total) % rate) < rate // 200] = 0.95
            data = np.tile(wave, (channels, 1))
            for start in range(0, total, 1024):
                chunk = np.ascontiguousarray(data[:, start:start + 1024])
                frame = av.AudioFrame.from_ndarray(chunk, format="fltp", layout=layout)
                frame.sample_rate, frame.pts, frame.time_base = rate, start, Fraction(1, rate)
                out.mux(s.encode(frame))
            out.mux(s.encode(None))

        if picture:
            for i in range(int(seconds * 25)):
                image = np.full((120, 160, 3), (i * 7) % 255, dtype=np.uint8)
                frame = av.VideoFrame.from_ndarray(image, format="rgb24")
                frame.pts = i
                out.mux(picture.encode(frame))
            out.mux(picture.encode(None))
    return path


def make_rich(path: Path, codec: str = "libopus") -> Path:
    """An MKV with everything a video can carry: a video track, two audio tracks with
    languages and titles, subtitles in two languages, chapters, an attached font and
    cover, and file- and track-level tags."""
    with av.open(str(path), "w") as out:
        out.metadata.update({"title": "Rich Clip", "artist": "Someone", "comment": "keep me",
                             "date": "2026"})
        picture = out.add_stream("libx264", rate=25)
        picture.width, picture.height, picture.pix_fmt = 160, 120, "yuv420p"
        picture.metadata.update({"title": "Main video"})
        audio = []
        for lang, title, level in (("eng", "English", -24), ("jpn", "Japanese", -30)):
            s = out.add_stream(codec, rate=48000)
            s.layout = "stereo"
            s.metadata.update({"language": lang, "title": title})
            audio.append((s, level))
        subs = []
        for lang in ("eng", "spa"):
            s = out.add_mux_stream("subrip")
            s.metadata.update({"language": lang, "title": f"Subtitles {lang}"})
            s.time_base = Fraction(1, 1000)
            subs.append(s)
        out.add_attachment("font.ttf", "application/x-truetype-font", b"\0\1\0\0 pretend font" * 50)
        out.add_attachment("cover.jpg", "image/jpeg", b"\xff\xd8\xff\xe0 pretend cover" * 50)
        out.set_chapters([
            {"id": 1, "start": 0, "end": 3000, "time_base": Fraction(1, 1000),
             "metadata": {"title": "Opening"}},
            {"id": 2, "start": 3000, "end": 6000, "time_base": Fraction(1, 1000),
             "metadata": {"title": "Ending"}},
        ])

        rate, total = 48000, 6 * 48000
        for s, level in audio:
            t = np.arange(total) / rate
            wave = np.tile((10 ** (level / 20) * np.sin(2 * np.pi * 440 * t)).astype(np.float32), (2, 1))
            for start in range(0, total, 960):
                frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(wave[:, start:start + 960]),
                                                   format="fltp", layout="stereo")
                frame.sample_rate, frame.pts, frame.time_base = rate, start, Fraction(1, rate)
                out.mux(s.encode(frame))
            out.mux(s.encode(None))
        for i in range(150):
            frame = av.VideoFrame.from_ndarray(np.full((120, 160, 3), (i * 7) % 255, dtype=np.uint8),
                                               format="rgb24")
            frame.pts = i
            out.mux(picture.encode(frame))
        out.mux(picture.encode(None))
        for s, words in zip(subs, ("Hello there", "Hola")):
            for n in range(3):
                packet = av.Packet(f"{words} {n}".encode())
                packet.stream, packet.time_base = s, Fraction(1, 1000)
                packet.pts = packet.dts = n * 2000
                packet.duration = 1500
                out.mux(packet)
    return path
