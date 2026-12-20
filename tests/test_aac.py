"""AAC changed losslessly, as aacgain does: only the global gain fields move, the
decoded sound is the old sound times exactly 2^(steps/4), nothing else in the file
changes, and changing it back gives the original byte for byte."""

from __future__ import annotations

import hashlib
import shutil
import threading
import zlib
from pathlib import Path

import av
import numpy as np
import pytest

from leveler import aac, engine
from leveler.engine import Target
from tests.make_media import make

LUFS = Target(volume=-18.0, scale="lufs")           # re-encoding NOT allowed


def run(src: Path, dest: Path, target: Target = LUFS):
    cancel = threading.Event()
    info = engine.probe(src)
    measured = engine.measure(src, info, lambda f: None, cancel)
    result = engine.normalize(src, dest, info, measured, target, lambda f: None, cancel)
    return info, measured, result


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pcm(path: Path, n: int = 0) -> np.ndarray:
    with av.open(str(path)) as c:
        s = [s for s in c.streams if s.type == "audio"][n]
        r = av.AudioResampler(format="fltp")
        return np.concatenate([f.to_ndarray() for fr in c.decode(s) for f in r.resample(fr)],
                              axis=1).astype(np.float64)


@pytest.mark.parametrize("name, kwargs", [
    ("clip.mp4", dict(video="libx264", rate=48000)),
    ("clip.mkv", dict(video="libx264", rate=48000)),
    ("clip.mov", dict(video="libx264", rate=44100)),
    ("song.m4a", dict(rate=44100)),
    ("song.m4a", dict(rate=22050, channels=1)),
    ("song.aac", dict(rate=48000)),
    ("two.mka", dict(rate=48000, tracks=2)),
])
def test_lossless_and_on_target(tmp_path, name, kwargs):
    src = make(tmp_path / name, "aac", db=-30, **kwargs)
    dest = tmp_path / "out" / name
    info, measured, result = run(src, dest)
    assert info.route and engine.method(info, LUFS) == "lossless"
    for m in result.measured:
        assert abs(m.lufs - -18.0) <= engine.MP3_STEP_DB / 2 + 0.02
    assert dest.stat().st_size == src.stat().st_size
    for n, (b, a) in enumerate(zip(measured, result.measured)):
        steps = round((a.volume - b.volume) / engine.MP3_STEP_DB)
        assert steps
        assert np.abs(pcm(dest, n) - pcm(src, n) * 2 ** (steps / 4)).max() < 1e-6


@pytest.mark.parametrize("name, codecs", [
    ("mixed.mkv", ["libopus", "aac"]),          # Opus header + AAC frames, in Matroska
    ("opus.mp4", ["libopus"]),                  # Opus's dOps box in an MP4
    ("mixed.mp4", ["aac", "libopus"]),
])
def test_every_track_its_own_lossless_way(tmp_path, name, codecs):
    src = make(tmp_path / name, codecs, rate=48000, video="libx264", db=-30)
    dest = tmp_path / "out" / name
    info, measured, result = run(src, dest)
    assert info.route and engine.method(info, LUFS) == "lossless"
    assert result.method == "lossless"
    assert dest.stat().st_size == src.stat().st_size
    for track, m in zip(info.tracks, result.measured):
        allowed = engine.MP3_STEP_DB / 2 + 0.02 if track.how == engine.STEPS else 0.02
        assert abs(m.lufs - -18.0) <= allowed
    if name.endswith(".mkv"):
        assert matroska_checksums_ok(dest)


def test_every_other_byte_is_untouched(tmp_path):
    src = make(tmp_path / "clip.mp4", "aac", video="libx264", rate=48000, db=-30)
    dest = tmp_path / "out" / src.name
    run(src, dest)
    a, b = src.read_bytes(), dest.read_bytes()
    differing = sum(x != y for x, y in zip(a, b))
    frames = 6 * 48000 // 1024
    assert 0 < differing <= 2 * 2 * (frames + 2)    # two channels, a byte or two each


def test_changing_back_gives_the_original_byte_for_byte(tmp_path):
    for name in ("clip.mp4", "clip.mkv"):
        src = make(tmp_path / name, "aac", video="libx264", rate=48000)
        index = engine.probe(src).tracks[0].index
        copy = tmp_path / f"copy-{name}"
        shutil.copyfile(src, copy)
        for steps in (3, -3):
            found = aac.scan(copy, [index], lambda f: None, threading.Event())
            changed = aac.apply(copy, found, [steps])
            if name.endswith(".mkv"):
                aac.fix_matroska_checksums(copy, changed)
        assert sha(copy) == sha(src)


def test_running_again_changes_nothing(tmp_path):
    src = make(tmp_path / "clip.mp4", "aac", video="libx264", rate=48000, db=-30)
    first = tmp_path / "first" / src.name
    run(src, first)
    second = tmp_path / "second" / src.name
    info, measured, result = run(first, second)
    assert result.unchanged and sha(second) == sha(first)


def matroska_checksums_ok(path: Path) -> int:
    """Check the CRC-32 of every cluster that has one; returns how many there were."""
    from leveler.lossless import CLUSTER, CRC32, _element
    data = path.read_bytes()
    eid, start, size = _element(data, 0)
    eid, pos, seg_size = _element(data, start + size)
    checked = 0
    while pos < len(data):
        eid, body, size = _element(data, pos)
        if eid == CLUSTER and data[body] == CRC32:
            stored = int.from_bytes(data[body + 2:body + 6], "little")
            assert stored == zlib.crc32(data[body + 6:body + size])
            checked += 1
        pos = body + size
    return checked


def test_matroska_cluster_checksums_are_redone(tmp_path):
    src = make(tmp_path / "clip.mkv", "aac", video="libx264", rate=48000, db=-30)
    assert matroska_checksums_ok(src)
    dest = tmp_path / "out" / src.name
    run(src, dest)
    assert matroska_checksums_ok(dest)


def test_clipping_is_prevented_by_stopping_short(tmp_path):
    src = make(tmp_path / "peaky.m4a", "aac", db=-30, clicks=True)
    info, measured, result = run(src, tmp_path / "out" / src.name, Target(-10.0, scale="lufs"))
    assert "held back to keep it from clipping" in result.notes
    assert not result.measured[0].clipping


def test_mp4_tags_kept_and_replaygain_shifted(tmp_path):
    from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
    src = make(tmp_path / "song.m4a", "aac", db=-30)
    tagged = MP4(src)
    tagged["\xa9nam"] = ["Song"]
    tagged["covr"] = [MP4Cover(b"\xff\xd8\xff\xe0 pretend cover" * 40, MP4Cover.FORMAT_JPEG)]
    tagged["----:com.apple.iTunes:replaygain_track_gain"] = [MP4FreeForm(b"+5.00 dB")]
    tagged["----:com.apple.iTunes:iTunSMPB"] = [MP4FreeForm(b" 00000000 00000840 000001C0")]
    tagged.save()
    dest = tmp_path / "out" / src.name
    info, measured, result = run(src, dest)
    out = MP4(dest)
    for key in ("\xa9nam", "covr", "----:com.apple.iTunes:iTunSMPB"):  # same encoding: kept
        assert out[key] == tagged[key]
    gain = float(bytes(out["----:com.apple.iTunes:replaygain_track_gain"][0]).split()[0])
    assert gain == pytest.approx(5.0 - result.changes[0], abs=0.01)


def test_he_aac_isnt_taken_for_plain_aac():
    track = engine.Track(index=0, codec="aac", sample_rate=44100, channels=2, bit_rate=None,
                         profile="HE-AAC")
    route, reason = engine._route(Path("song.m4a"), [track])
    assert route == "" and "HE-AAC" in reason


def test_sbr_in_a_frame_is_refused():
    # A frame holding only a fill element announcing SBR data, then END
    bits = "110" + "0010" + "1101" + "0" * 12 + "111"
    bits += "0" * (-len(bits) % 8)
    frame = int(bits, 2).to_bytes(len(bits) // 8, "big")
    with pytest.raises(aac.Unsupported, match="HE-AAC"):
        aac.parse(frame, 3)


def test_falls_back_to_re_encoding_only_when_allowed(tmp_path, monkeypatch):
    src = make(tmp_path / "clip.mp4", "aac", video="libx264", rate=48000, db=-30)
    before = sha(src)

    def refuse(*args, **kwargs):
        raise aac.Unsupported("pretend it's odd")
    monkeypatch.setattr(aac, "scan", refuse)
    with pytest.raises(engine.LevelerError, match="pretend it's odd"):
        run(src, tmp_path / "a" / src.name)
    assert sha(src) == before
    assert not (tmp_path / "a").exists() or not list((tmp_path / "a").iterdir())
    info, measured, result = run(src, tmp_path / "b" / src.name,
                                 Target(-18.0, scale="lufs", reencode=True))
    assert "re-encoded" in result.notes[0]
    assert result.measured[0].lufs == pytest.approx(-18.0, abs=0.15)


def test_a_change_that_touches_more_than_the_gains_is_caught(tmp_path, monkeypatch):
    src = make(tmp_path / "clip.mp4", "aac", video="libx264", rate=48000, db=-30)
    before = sha(src)
    real = aac.apply

    def sloppy(path, tracks, steps):
        changed = real(path, tracks, steps)
        with path.open("r+b") as f:          # one extra bit flipped, deep in the audio
            bit = tracks[0].positions[len(tracks[0].positions) // 2] + 40
            f.seek(bit // 8)
            byte = f.read(1)[0]
            f.seek(bit // 8)
            f.write(bytes([byte ^ 1]))
        return changed + [bit // 8]
    monkeypatch.setattr(aac, "apply", sloppy)
    with pytest.raises(engine.LevelerError, match="original is untouched"):
        run(src, src)
    assert sha(src) == before


def test_real_world_frames_parse_to_the_bit(tmp_path):
    """Frames from FFmpeg's encoder at several rates, both window types, with noise
    substitution and mid/side stereo: every one must add up to its exact length."""
    rng = np.random.default_rng(3)
    for rate in (8000, 22050, 44100, 48000, 96000):
        path = tmp_path / f"noise{rate}.m4a"
        with av.open(str(path), "w") as out:
            s = out.add_stream("aac", rate=rate)
            s.layout = "stereo"
            from fractions import Fraction
            for n in range(60):
                level = 0.5 if n % 7 == 0 else 0.01      # sudden attacks: short windows
                x = (level * rng.standard_normal((2, 1024))).astype(np.float32)
                frame = av.AudioFrame.from_ndarray(x, format="fltp", layout="stereo")
                frame.sample_rate, frame.pts, frame.time_base = rate, n * 1024, Fraction(1, rate)
                for p in s.encode(frame):
                    out.mux(p)
            for p in s.encode(None):
                out.mux(p)
        found = aac.scan(path, [0], lambda f: None, threading.Event())
        assert len(found[0].positions) >= 2 * 60
