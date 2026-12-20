"""Re-encoding the sound: lands on target, keeps its codec, rate and bit depth, keeps
every other track, tag, cover and chapter, stays in step with the picture, and a
failed check still leaves the original alone."""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
from fractions import Fraction
from pathlib import Path

import av
import pytest

from leveler import engine, reencode
from leveler.engine import Target
from tests.make_media import make

LUFS = Target(volume=-18.0, scale="lufs", reencode=True)


def run(src: Path, dest: Path, target: Target = LUFS):
    cancel = threading.Event()
    info = engine.probe(src)
    measured = engine.measure(src, info, lambda f: None, cancel)
    result = engine.normalize(src, dest, info, measured, target, lambda f: None, cancel)
    return info, measured, result


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def video_packets(path: Path) -> list:
    with av.open(str(path)) as c:
        v = [s for s in c.streams if s.type == "video"
             and not s.disposition & av.stream.Disposition.attached_pic]
        return [(Fraction(p.pts) * p.time_base, p.size, hashlib.md5(bytes(p)).hexdigest())
                for p in c.demux(v) if p.size]


def audio_stream(path: Path, n: int = 0):
    with av.open(str(path)) as c:
        s = [s for s in c.streams if s.type == "audio"][n]
        ctx = s.codec_context
        return ctx.codec.canonical_name, ctx.sample_rate, ctx.channels, \
            ctx.bits_per_raw_sample, s.bit_rate or ctx.bit_rate


@pytest.mark.parametrize("name, codec, kwargs", [
    ("clip.mov", "alac", dict(video="libx264", rate=48000)),
    ("song.m4a", "alac", dict(rate=44100)),
    ("clip.mkv", "flac", dict(video="libx264", rate=48000)),
    ("song.flac", "flac", dict(rate=44100)),
    ("song.flac", "flac", dict(rate=96000, bits=24)),
    ("song.wav", "pcm_s16le", dict(rate=44100)),
    ("song.wav", "pcm_s24le", dict(rate=48000)),
    ("clip.mkv", "ac3", dict(rate=48000, video="libx264")),
    ("song.mka", "mp3", dict(rate=44100)),
    ("clip.mp4", "alac", dict(rate=48000, video="libx264")),
])
def test_lands_on_target_in_its_own_format(tmp_path, name, codec, kwargs):
    encoder = {"mp3": "libmp3lame"}.get(codec, codec)
    src = make(tmp_path / name, encoder, db=-30, **kwargs)
    dest = tmp_path / "out" / name
    info, measured, result = run(src, dest)
    assert engine.method(info, LUFS) == "reencode"
    assert result.measured[0].lufs == pytest.approx(-18.0, abs=0.1)
    before, after = audio_stream(src), audio_stream(dest)
    assert after[:4] == before[:4]          # codec, sample rate, channels, bit depth
    assert result.measured[0].samples == measured[0].samples
    assert result.measured[0].start == pytest.approx(measured[0].start, abs=0.001)
    if kwargs.get("video"):
        assert video_packets(dest) == video_packets(src)


def test_lossy_audio_gets_a_generous_bitrate():
    assert reencode.bit_rate("aac", 2, 96_000) == 256_000
    assert reencode.bit_rate("aac", 2, 320_000) == 400_000      # never less than it had
    assert reencode.bit_rate("aac", 6, 384_000) == 576_000
    assert reencode.bit_rate("libopus", 2, 128_000) == 192_000
    assert reencode.bit_rate("ac3", 6, 448_000) == 576_000
    assert reencode.bit_rate("ac3", 6, 640_000) <= 640_000      # AC-3's own limit
    assert reencode.bit_rate("libmp3lame", 2, 128_000) == 320_000
    assert reencode.bit_rate("flac", 2, 900_000) is None


def test_peaks_are_limited_not_held_back(tmp_path):
    src = make(tmp_path / "peaky.mka", "ac3", rate=48000, db=-30, clicks=True)
    info, measured, result = run(src, tmp_path / "out" / src.name, Target(-12.0, scale="lufs",
                                                                          reencode=True))
    assert engine.plan(measured[0], info, Target(-12.0, scale="lufs", reencode=True)).limited
    assert result.measured[0].lufs == pytest.approx(-12.0, abs=0.15)
    assert not result.measured[0].clipping
    assert any("held down" in note for note in result.notes)


def test_mp3gain_scale_works_too(tmp_path):
    src = make(tmp_path / "song.flac", "flac", db=-30)
    info, measured, result = run(src, tmp_path / "out" / src.name,
                                 Target(92.0, scale="mp3gain", reencode=True))
    assert result.measured[0].volume == pytest.approx(92.0, abs=0.15)


def test_mp4_tags_cover_and_replaygain(tmp_path):
    from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
    src = make(tmp_path / "song.m4a", "alac", db=-30)
    tagged = MP4(src)
    tagged["\xa9nam"] = ["Song"]
    tagged["\xa9ART"] = ["Artist"]
    tagged["trkn"] = [(3, 12)]
    tagged["covr"] = [MP4Cover(b"\xff\xd8\xff\xe0 pretend cover" * 40, MP4Cover.FORMAT_JPEG)]
    tagged["----:com.apple.iTunes:MusicBrainz Album Id"] = [MP4FreeForm(b"xyz")]
    tagged["----:com.apple.iTunes:replaygain_track_gain"] = [MP4FreeForm(b"+5.00 dB")]
    tagged["----:com.apple.iTunes:iTunSMPB"] = [MP4FreeForm(b" 00000000 00000840 000001C0")]
    tagged.save()
    dest = tmp_path / "out" / src.name
    info, measured, result = run(src, dest)
    out = MP4(dest)
    for key in ("\xa9nam", "\xa9ART", "trkn", "covr", "----:com.apple.iTunes:MusicBrainz Album Id"):
        assert out[key] == tagged[key]
    gain = float(bytes(out["----:com.apple.iTunes:replaygain_track_gain"][0]).split()[0])
    assert gain == pytest.approx(5.0 - result.changes[0], abs=0.15)
    assert "----:com.apple.iTunes:iTunSMPB" not in out  # described the old encoding


def test_flac_tags_and_pictures(tmp_path):
    from mutagen.flac import FLAC, Picture
    src = make(tmp_path / "song.flac", "flac", db=-30)
    tagged = FLAC(src)
    tagged["title"], tagged["artist"], tagged["musicbrainz_trackid"] = "Song", "Artist", "abc"
    picture = Picture()
    picture.type, picture.mime, picture.data = 3, "image/png", b"\x89PNG pretend" * 40
    tagged.add_picture(picture)
    tagged.save()
    dest = tmp_path / "out" / src.name
    run(src, dest)
    out = FLAC(dest)
    assert sorted(out.tags) == sorted(tagged.tags)
    assert [p.data for p in out.pictures] == [picture.data]


def test_a_rich_matroska_keeps_everything(tmp_path):
    """Subtitles, attachments, a cover, chapters, track names and languages, tags."""
    from tests.make_media import make_rich
    from tests.test_engine import everything
    src = make_rich(tmp_path / "rich.mkv", codec="ac3")
    dest = tmp_path / "out" / src.name
    info, measured, result = run(src, dest)
    assert all(m.lufs == pytest.approx(-18.0, abs=0.1) for m in result.measured)
    before, after = everything(src), everything(dest)
    audio = {n for n, s in enumerate(before["streams"]) if s["type"] == "audio"}
    for key in ("tags", "chapters"):
        assert after[key] == before[key]
    clean = [{**s, "metadata": {k: v for k, v in s["metadata"].items()
                                if k.lower() not in reencode.TECHNICAL_TAGS}}
             for s in before["streams"]]
    assert [{**s, "metadata": {k: v for k, v in s["metadata"].items()
                               if k.lower() not in reencode.TECHNICAL_TAGS}}
            for s in after["streams"]] == clean
    keep = [p for p in before["packets"] if p[0] not in audio]
    assert [p for p in after["packets"] if p[0] not in audio] == keep


def test_a_track_that_needs_nothing_is_copied(tmp_path):
    src = make(tmp_path / "two.mka", "ac3", tracks=2, db=-24, rate=48000)
    info = engine.probe(src)
    measured = engine.measure(src, info, lambda f: None, threading.Event())
    target = Target(volume=measured[0].lufs, scale="lufs", reencode=True)   # first is on target
    dest = tmp_path / "out" / src.name
    result = engine.normalize(src, dest, info, measured, target, lambda f: None, threading.Event())
    assert result.changes[0] == 0.0 and abs(result.changes[1]) > 1
    with av.open(str(src)) as a, av.open(str(dest)) as b:
        first = [[bytes(p) for p in c.demux(c.streams.audio[0]) if p.size] for c in (a, b)]
    assert first[0] == first[1]


@pytest.mark.parametrize("name, codecs", [
    ("mixed.mkv", ["libopus", "aac", "ac3"]),
    ("mixed.mp4", ["aac", "ac3"]),
])
def test_only_the_tracks_that_must_be_re_encoded_are(tmp_path, name, codecs):
    """AC-3 has to be re-encoded; the AAC and Opus tracks beside it still change
    losslessly in the same pass."""
    src = make(tmp_path / name, codecs, rate=48000, video="libx264", db=-30)
    dest = tmp_path / "out" / src.name
    info, measured, result = run(src, dest)
    assert not info.route and engine.method(info, LUFS) == "reencode"
    assert [t.how for t in info.tracks] == [
        {"libopus": engine.EXACT, "aac": engine.STEPS, "ac3": engine.REENCODE}[c] for c in codecs]
    assert result.method == "reencode"
    for track, m in zip(info.tracks, result.measured):
        allowed = engine.MP3_STEP_DB / 2 + 0.02 if track.how == engine.STEPS else 0.1
        assert abs(m.lufs - -18.0) <= allowed
    with av.open(str(src)) as a, av.open(str(dest)) as b:
        for track in info.tracks:
            if track.how == engine.REENCODE:
                continue
            before = [p for p in a.demux(a.streams[track.index]) if p.size]
            after = [p for p in b.demux(b.streams[track.index]) if p.size]
            assert [p.size for p in before] == [p.size for p in after]   # not re-encoded
            if track.how == engine.EXACT:
                assert [bytes(p) for p in before] == [bytes(p) for p in after]
            a.seek(0)
            b.seek(0)


def test_left_alone_without_permission_to_re_encode(tmp_path):
    src = make(tmp_path / "clip.mkv", "ac3", rate=48000, video="libx264")
    info = engine.probe(src)
    measured = engine.measure(src, info, lambda f: None, threading.Event())
    with pytest.raises(engine.NotLossless):
        engine.normalize(src, src, info, measured, Target(scale="lufs", volume=-18),
                         lambda f: None, threading.Event())


def test_containers_it_cant_rewrite_are_refused(tmp_path):
    src = make(tmp_path / "clip.avi", "mp2", video="mpeg4")
    info = engine.probe(src)
    assert engine.method(info, LUFS) == ""
    assert "avi" in engine.why_not(info, LUFS)


def test_a_failed_check_leaves_the_original_alone(tmp_path, monkeypatch):
    src = make(tmp_path / "clip.mp4", "ac3", rate=48000, video="libx264")
    before = sha(src)
    monkeypatch.setattr(reencode, "compare", lambda *a: "its video came out different")
    with pytest.raises(engine.LevelerError, match="original is untouched"):
        run(src, src)
    assert sha(src) == before
    assert [p.name for p in tmp_path.iterdir()] == [src.name]


def test_replacing_in_place(tmp_path):
    src = make(tmp_path / "clip.mkv", "ac3", rate=48000, video="libx264", db=-30)
    run(src, src)
    m = engine.measure(src, engine.probe(src), lambda f: None, threading.Event())
    assert m[0].lufs == pytest.approx(-18.0, abs=0.1)
    assert [p.name for p in tmp_path.iterdir()] == [src.name]


def test_cancel_leaves_nothing_behind(tmp_path):
    src = make(tmp_path / "long.m4a", "alac", seconds=300, db=-30)
    info = engine.probe(src)
    measured = engine.measure(src, info, lambda f: None, threading.Event())
    cancel = threading.Event()

    def stop_soon(fraction):
        if fraction > 0.3:
            cancel.set()
    with pytest.raises(engine.Cancelled):
        engine.normalize(src, tmp_path / "out" / src.name, info, measured, LUFS, stop_soon, cancel)
    assert not list((tmp_path / "out").iterdir())


def test_still_never_runs_another_program(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"tried to run {args[0]!r}")
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    for codec in ("aac", "ac3"):        # changed losslessly, and re-encoded
        src = make(tmp_path / f"clip-{codec}.mp4", codec, rate=48000, video="libx264", db=-30)
        run(src, tmp_path / "out" / src.name)


def test_running_again_never_re_encodes_again(tmp_path):
    src = make(tmp_path / "clip.mkv", "ac3", rate=48000, video="libx264", db=-30)
    first = tmp_path / "first" / src.name
    run(src, first)
    second = tmp_path / "second" / src.name
    info, measured, result = run(first, second)
    assert result.unchanged and sha(second) == sha(first)


def test_a_gap_in_the_sound_is_refused_not_closed_up(tmp_path):
    """Re-encoding writes the sound without gaps; closing one up would put everything
    after it out of step with the picture."""
    src = tmp_path / "gappy.mka"
    with av.open(str(src), "w") as out:
        s = out.add_stream("ac3", rate=48000)
        s.layout = "stereo"
        import numpy as np
        t = np.arange(1536) / 48000
        tone = np.tile((0.03 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), (2, 1))
        for n in range(200):
            frame = av.AudioFrame.from_ndarray(tone, format="fltp", layout="stereo")
            frame.sample_rate, frame.time_base = 48000, Fraction(1, 48000)
            frame.pts = n * 1536 + (48000 if n >= 100 else 0)     # a second's gap halfway
            for p in s.encode(frame):
                out.mux(p)
        for p in s.encode(None):
            out.mux(p)
    before = sha(src)
    with pytest.raises(engine.LevelerError, match="gap"):
        run(src, tmp_path / "out" / src.name)
    assert sha(src) == before and not (tmp_path / "out" / src.name).exists()


def test_lossless_files_aim_at_lufs_exactly(tmp_path):
    src = make(tmp_path / "song.opus", "libopus", rate=48000, db=-30)
    info, measured, result = run(src, tmp_path / "out" / src.name)
    assert engine.method(info, LUFS) == "lossless"
    assert result.measured[0].lufs == pytest.approx(-18.0, abs=0.02)
