"""The engine: changes are lossless and checked, it never runs another program, a
file that fails a check is never touched, and (where MP3Gain is installed to
compare against) its numbers and MP3 edits are exactly MP3Gain's."""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from leveler import engine, lossless, media, mp3
from leveler.engine import Target
from tests.make_media import make

MP3GAIN = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "MP3Gain" / "mp3gain.exe"
needs_mp3gain = pytest.mark.skipif(not MP3GAIN.exists(),
                                   reason="comparing needs MP3Gain installed")


def mp3gain_says(path: Path) -> tuple[int, float, float]:
    """(steps, dB gain, max amplitude) from MP3Gain itself; only the tests use it."""
    out = subprocess.run([str(MP3GAIN), "-o", "-q", "-s", "s", str(path)],
                         capture_output=True, text=True).stdout
    fields = out.splitlines()[1].split("\t")
    return int(fields[1]), float(fields[2]), float(fields[3])


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audio_bytes(path: Path) -> bytes:
    """Everything from the first audio frame to the end of the last."""
    data = path.read_bytes()
    found = mp3.frames(data)
    return data[found[0].pos:found[-1].pos + found[-1].length]


def run(src: Path, dest: Path, target: Target, keep_date: bool = True):
    cancel = threading.Event()
    info = engine.probe(src)
    measured = engine.measure(src, info, lambda f: None, cancel)
    result = engine.normalize(src, dest, info, measured, target, lambda f: None, cancel,
                              keep_date=keep_date)
    return info, measured, result


@pytest.fixture
def song(tmp_path) -> Path:
    return make(tmp_path / "song.mp3", "libmp3lame", bit_rate=192_000)


# --- Standalone ---------------------------------------------------------------------

def test_never_runs_another_program(tmp_path, monkeypatch, song):
    def refuse(*args, **kwargs):
        raise AssertionError(f"tried to run {args[0]!r}")
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    clip = make(tmp_path / "clip.mkv", "libopus", rate=48000, video="libx264")
    for src in (song, clip):
        info, measured, result = run(src, tmp_path / "out" / src.name, Target(89.0))
        assert not result.unchanged


# --- MP3 ----------------------------------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    dict(rate=44100, channels=2, bit_rate=320_000),
    dict(rate=48000, channels=1, bit_rate=128_000),
    dict(rate=22050, channels=2, bit_rate=64_000),
    dict(rate=11025, channels=1, bit_rate=32_000),
    dict(rate=44100, channels=2, options={"q": "2"}),  # VBR
])
def test_mp3_changes_losslessly_and_lands_on_target(tmp_path, kwargs):
    src = make(tmp_path / "song.mp3", "libmp3lame", **kwargs)
    dest = tmp_path / "out" / src.name
    info, measured, result = run(src, dest, Target(89.0))
    assert abs(result.measured[0].volume - 89.0) <= engine.MP3_STEP_DB / 2 + 0.02
    assert mp3.only_gains_differ(src.read_bytes(), dest.read_bytes())
    assert media.packets(src, threading.Event(), with_hash=False) == \
        media.packets(dest, threading.Event(), with_hash=False)


def test_mp3_change_reverses_byte_for_byte(song):
    original = song.read_bytes()
    data = bytearray(original)
    mp3.apply(data, 4)
    assert bytes(data) != original
    mp3.apply(data, -4)
    assert bytes(data) == original


def _set_bits(data: bytearray, bit: int, count: int, value: int) -> None:
    for n in range(count):
        byte, shift = divmod(bit + n, 8)
        mask = 0x80 >> shift
        data[byte] = data[byte] | mask if value >> (count - 1 - n) & 1 else data[byte] & ~mask


def _gain_255_at_end(path: Path, empty: bool) -> None:
    """Give the last frame's granules a gain of 255, as encoders do in closing frames
    that carry no audio. empty: also give them no audio data, as those frames have."""
    data = bytearray(path.read_bytes())
    last = mp3.frames(data)[-1]
    for bit in last.gain_bits():
        if empty:
            _set_bits(data, bit - 21, 21, 0)  # part2_3_length and big_values
        _set_bits(data, bit, 8, 255)
    path.write_bytes(data)


def test_mp3_empty_granules_at_the_top_dont_stop_a_raise(tmp_path, song):
    _gain_255_at_end(song, empty=True)
    dest = tmp_path / "out" / song.name
    info, measured, result = run(song, dest, Target(measured_volume(song) + 3))
    assert result.changes[0] > 0
    data = dest.read_bytes()
    assert [mp3._get8(data, b) for b in mp3.frames(data)[-1].gain_bits()] == [255] * 4


def test_mp3_granules_with_audio_at_the_top_still_refuse(tmp_path, song):
    _gain_255_at_end(song, empty=False)
    data = bytearray(song.read_bytes())
    with pytest.raises(mp3.Unsupported):
        mp3.apply(data, 2)
    assert bytes(data) == song.read_bytes()


def measured_volume(path: Path) -> float:
    info = engine.probe(path)
    return engine.measure(path, info, lambda f: None, threading.Event())[0].volume


def test_mp3gain_undo_record(tmp_path, song):
    from mutagen.apev2 import APEv2
    dest = tmp_path / "out" / song.name
    info, measured, result = run(song, dest, Target(95.0))
    steps = round(result.changes[0] / engine.MP3_STEP_DB)
    tag = APEv2(dest)
    assert str(tag["MP3GAIN_UNDO"]) == f"{-steps:+04d},{-steps:+04d},N"
    assert float(str(tag["REPLAYGAIN_TRACK_GAIN"]).split()[0]) == \
        pytest.approx(89.0 - result.measured[0].volume, abs=0.01)
    # A second change adds to the record, as MP3Gain does
    again = tmp_path / "again" / song.name
    info2, measured2, result2 = run(dest, again, Target(89.0))
    total = steps + round(result2.changes[0] / engine.MP3_STEP_DB)
    assert str(APEv2(again)["MP3GAIN_UNDO"]).startswith(f"{-total:+04d},")


def test_measuring_never_touches_the_file(song):
    before, mtime = sha(song), song.stat().st_mtime
    engine.measure(song, engine.probe(song), lambda f: None, threading.Event())
    assert sha(song) == before and song.stat().st_mtime == mtime


def test_unicode_names(tmp_path):
    src = make(tmp_path / "Homer in Time： Big Apple — 3 AM ♪.mp3", "libmp3lame")
    info, measured, result = run(src, tmp_path / "out" / src.name, Target(89.0))
    assert not result.unchanged


def test_clipping_is_prevented(tmp_path):
    src = make(tmp_path / "peaky.mp3", "libmp3lame", db=-30, clicks=True)
    info, measured, result = run(src, tmp_path / "out" / src.name, Target(100.0))
    assert "held back to keep it from clipping" in result.notes
    assert not result.measured[0].clipping


def test_mp3_tags_kept_replaygain_shifted_id3v1_kept(tmp_path, song):
    from mutagen.id3 import ID3, POPM, TIT2, TXXX, UFID, USLT
    tags = ID3()
    tags.add(TIT2(text="Song"))
    tags.add(UFID(owner="http://musicbrainz.org", data=b"abc-123"))
    tags.add(POPM(email="Windows Media Player 9 Series", rating=196))
    tags.add(USLT(lang="eng", desc="", text="la la"))
    tags.add(TXXX(desc="REPLAYGAIN_TRACK_GAIN", text="+10.00 dB"))
    tags.add(TXXX(desc="REPLAYGAIN_ALBUM_GAIN", text="+9.00 dB"))
    tags.save(song, v1=2)  # an ID3v1 tag at the end as well
    dest = tmp_path / "out" / song.name
    info, measured, result = run(song, dest, Target(89.0))
    out, change = ID3(dest), result.changes[0]
    assert float(out["TXXX:REPLAYGAIN_TRACK_GAIN"].text[0].split()[0]) == pytest.approx(10 - change, abs=0.01)
    assert float(out["TXXX:REPLAYGAIN_ALBUM_GAIN"].text[0].split()[0]) == pytest.approx(9 - change, abs=0.01)
    for key in ("UFID:http://musicbrainz.org", "POPM:Windows Media Player 9 Series", "USLT::eng", "TIT2"):
        assert repr(out[key]) == repr(tags[key])
    assert dest.read_bytes()[-128:-125] == b"TAG"  # ID3v1 still last, after the APE tag


@needs_mp3gain
@pytest.mark.parametrize("kwargs", [
    dict(rate=44100, channels=2, bit_rate=256_000),
    dict(rate=22050, channels=1, bit_rate=48_000),
    dict(rate=48000, channels=2, options={"q": "4"}),
])
def test_numbers_match_mp3gain(tmp_path, kwargs):
    src = make(tmp_path / "song.mp3", "libmp3lame", db=-12, **kwargs)
    info = engine.probe(src)
    m = engine.measure(src, info, lambda f: None, threading.Event())[0]
    steps, db_gain, amplitude = mp3gain_says(src)
    assert 89.0 - m.volume == pytest.approx(db_gain, abs=0.005)
    assert m.peak * 32768 == pytest.approx(amplitude, rel=1e-3)
    assert engine.plan(m, info, Target(89.0, prevent_clipping=False)).steps == steps


@needs_mp3gain
def test_edits_are_byte_identical_to_mp3gains(tmp_path, song):
    for steps in (3, -2):
        theirs = tmp_path / f"theirs{steps}.mp3"
        shutil.copyfile(song, theirs)
        subprocess.run([str(MP3GAIN), "-g", str(steps), "-q", "-s", "s", str(theirs)],
                       check=True, capture_output=True)
        ours = bytearray(song.read_bytes())
        mp3.apply(ours, steps)
        assert bytes(ours) == theirs.read_bytes()


@needs_mp3gain
def test_mp3gain_reads_our_result_and_undoes_it(tmp_path, song):
    dest = tmp_path / "out" / song.name
    info, measured, result = run(song, dest, Target(95.0))
    steps, db_gain, _ = mp3gain_says(dest)
    assert db_gain == pytest.approx(89.0 - result.measured[0].volume, abs=0.01)
    subprocess.run([str(MP3GAIN), "-u", "-q", str(dest)], check=True, capture_output=True)
    assert audio_bytes(dest) == audio_bytes(song)


# --- Opus ---------------------------------------------------------------------------

def test_ogg_opus_gain_is_exact_and_reversible(tmp_path):
    src = make(tmp_path / "song.opus", "libopus", rate=48000)
    original = src.read_bytes()
    data = bytearray(original)
    applied = lossless.ogg_opus_apply(data, 7.3)
    assert applied == pytest.approx(7.3, abs=1 / 256)
    lossless.ogg_opus_apply(data, -applied)
    assert bytes(data) == original


def test_ogg_opus_lands_exactly_and_keeps_its_tags(tmp_path):
    from mutagen.flac import Picture
    from mutagen.oggopus import OggOpus
    src = make(tmp_path / "song.opus", "libopus", rate=48000)
    picture = Picture()
    picture.type, picture.mime, picture.data = 3, "image/jpeg", b"\xff\xd8not really a jpeg"
    tagged = OggOpus(src)
    tagged["metadata_block_picture"] = [base64.b64encode(picture.write()).decode()]
    tagged["title"] = "Song"
    tagged["R128_TRACK_GAIN"] = "1000"
    tagged.save()
    dest = tmp_path / "out" / src.name

    info, measured, result = run(src, dest, Target(89.0))

    assert result.measured[0].volume == pytest.approx(89.0, abs=0.03)
    assert media.packets(dest, threading.Event()) == media.packets(src, threading.Event())
    out = OggOpus(dest)
    assert out["metadata_block_picture"] == tagged["metadata_block_picture"]
    assert int(out["R128_TRACK_GAIN"][0]) == 1000 - round(result.changes[0] * 256)


@pytest.mark.parametrize("name, video", [("clip.mkv", "libx264"), ("clip.webm", "libvpx-vp9")])
def test_opus_in_matroska_changes_only_its_header(tmp_path, name, video):
    src = make(tmp_path / name, "libopus", rate=48000, video=video)
    dest = tmp_path / "out" / src.name
    info, measured, result = run(src, dest, Target(89.0))
    assert result.measured[0].volume == pytest.approx(89.0, abs=0.03)
    assert media.packets(dest, threading.Event()) == media.packets(src, threading.Event())
    assert dest.stat().st_size == src.stat().st_size


def test_every_opus_track_in_a_matroska_file(tmp_path):
    src = make(tmp_path / "two.mka", "libopus", rate=48000, tracks=2)
    info, measured, result = run(src, tmp_path / "out" / src.name, Target(89.0))
    assert len(result.measured) == 2
    assert all(m.volume == pytest.approx(89.0, abs=0.03) for m in result.measured)


def test_damaged_matroska_checksum_is_refused(tmp_path):
    src = make(tmp_path / "clip.mka", "libopus", rate=48000)
    data = bytearray(src.read_bytes()[:engine.HEAD_BYTES])
    tracks = lossless.matroska_opus_tracks(data)
    if not tracks.masters:
        pytest.skip("no checksums written")
    data[tracks.gains[0] - 10] ^= 0xFF
    with pytest.raises(lossless.Unsupported):
        lossless.matroska_opus_tracks(data)


# --- Refusing, and never breaking anything ----------------------------------------------

@pytest.mark.parametrize("name, codec, rate", [
    ("song.m4a", "alac", 44100), ("song.flac", "flac", 44100), ("clip.mkv", "ac3", 48000)])
def test_formats_that_would_need_reencoding_are_refused(tmp_path, name, codec, rate):
    src = make(tmp_path / name, codec, rate=rate)
    before = sha(src)
    info = engine.probe(src)
    assert not info.route and "losslessly" in info.reason
    measured = engine.measure(src, info, lambda f: None, threading.Event())
    assert measured[0].volume < 89  # still measured, so its volume can be shown
    with pytest.raises(engine.NotLossless):
        engine.normalize(src, src, info, measured, Target(), lambda f: None, threading.Event())
    assert sha(src) == before


@pytest.mark.parametrize("name, codec, rate", [("song.mp3", "libmp3lame", 44100),
                                               ("song.opus", "libopus", 48000)])
def test_a_failed_check_leaves_the_original_alone(tmp_path, monkeypatch, name, codec, rate):
    src = make(tmp_path / name, codec, rate=rate)
    before = sha(src)
    info = engine.probe(src)
    measured = engine.measure(src, info, lambda f: None, threading.Event())
    real = media.packets
    monkeypatch.setattr(media, "packets", lambda p, c, with_hash=True:
                        real(p, c, with_hash) + ([("x",)] if "partial" in p.name else []))
    with pytest.raises(engine.LevelerError, match="original is untouched"):
        engine.normalize(src, src, info, measured, Target(), lambda f: None, threading.Event())
    assert sha(src) == before
    assert [p.name for p in tmp_path.iterdir()] == [name]


def test_replace_in_place_updates_the_date(tmp_path):
    src = make(tmp_path / "song.opus", "libopus", rate=48000)
    os.utime(src, (1_000_000_000, 1_000_000_000))
    run(src, src, Target(89.0), keep_date=False)
    assert src.stat().st_mtime > 1_000_000_000 + 1000
    assert engine.measure(src, engine.probe(src), lambda f: None,
                          threading.Event())[0].volume == pytest.approx(89.0, abs=0.03)
    assert [p.name for p in tmp_path.iterdir()] == ["song.opus"]


def test_copies_keep_the_date(tmp_path, song):
    os.utime(song, (1_000_000_000, 1_000_000_000))
    dest = tmp_path / "out" / song.name
    run(song, dest, Target(89.0))
    assert dest.stat().st_mtime == pytest.approx(1_000_000_000, abs=1)


def test_on_target_is_copied_as_is(tmp_path):
    src = make(tmp_path / "song.opus", "libopus", rate=48000)
    info = engine.probe(src)
    m = engine.measure(src, info, lambda f: None, threading.Event())
    dest = tmp_path / "out" / src.name
    result = engine.normalize(src, dest, info, m, Target(m[0].volume), lambda f: None,
                              threading.Event())
    assert result.unchanged and sha(dest) == sha(src)


def test_cancel_leaves_nothing_behind(tmp_path):
    src = make(tmp_path / "long.mka", "libopus", rate=48000, seconds=600)
    info = engine.probe(src)
    measured = engine.measure(src, info, lambda f: None, threading.Event())
    cancel = threading.Event()

    def stop_soon(fraction):
        if fraction > 0.4:
            cancel.set()
    with pytest.raises(engine.Cancelled):
        engine.normalize(src, tmp_path / "out" / src.name, info, measured, Target(),
                         stop_soon, cancel)
    assert not list((tmp_path / "out").iterdir())


def test_silence_is_left_alone(tmp_path):
    src = make(tmp_path / "silent.opus", "libopus", rate=48000, db=None)
    info = engine.probe(src)
    m = engine.measure(src, info, lambda f: None, threading.Event())
    assert engine.verdict(m[0], info, Target()) == "Silent"


# --- Everything else is kept ------------------------------------------------------------

def everything(path: Path) -> dict:
    """All a file holds besides the audio's volume: tags, every stream with its
    language, title and flags, chapters, attachments, and every packet."""
    import av
    with av.open(str(path)) as c:
        streams = []
        for s in c.streams:
            entry = {"type": s.type, "metadata": {k: v for k, v in s.metadata.items() if k != "DURATION"},
                     "disposition": int(s.disposition)}
            if s.type == "attachment":
                entry["data"] = hashlib.md5(bytes(s.data)).hexdigest() if hasattr(s, "data") else None
            streams.append(entry)
        return {"tags": dict(c.metadata), "streams": streams, "chapters": c.chapters(),
                "packets": media.packets(path, threading.Event())}


def test_a_rich_video_keeps_everything(tmp_path):
    from tests.make_media import make_rich
    src = make_rich(tmp_path / "rich.mkv")
    dest = tmp_path / "out" / src.name
    info, measured, result = run(src, dest, Target(89.0))
    assert len(result.measured) == 2 and not result.unchanged
    assert all(m.volume == pytest.approx(89.0, abs=0.03) for m in result.measured)
    before, after = everything(src), everything(dest)
    assert [s["type"] for s in after["streams"]] == \
        ["video", "audio", "audio", "subtitle", "subtitle", "attachment", "video"]
    assert after == before
    # Only the two gain fields and one checksum changed, out of the whole file
    assert dest.stat().st_size == src.stat().st_size
    assert engine._bytes_differing(src, dest) <= 2 * 2 + 4


def test_a_richly_tagged_mp3_keeps_everything(tmp_path, song):
    from mutagen.id3 import APIC, CHAP, COMM, ID3, POPM, TALB, TIT2, TPE1, TRCK, TXXX, UFID, USLT
    tags = ID3()
    for frame in (TIT2(text="Song"), TPE1(text="Artist"), TALB(text="Album"), TRCK(text="3/12"),
                  COMM(lang="eng", desc="", text="a comment"), USLT(lang="eng", desc="", text="la la"),
                  UFID(owner="http://musicbrainz.org", data=b"abc-123"),
                  POPM(email="Windows Media Player 9 Series", rating=196),
                  TXXX(desc="MusicBrainz Album Id", text="xyz"),
                  APIC(mime="image/jpeg", type=3, desc="Cover", data=b"\xff\xd8 cover" * 100),
                  CHAP(element_id="ch1", start_time=0, end_time=3000, sub_frames=[TIT2(text="Part 1")])):
        tags.add(frame)
    tags.save(song)
    dest = tmp_path / "out" / song.name
    run(song, dest, Target(95.0))
    out = ID3(dest)
    assert sorted(out.keys()) == sorted(tags.keys())
    assert all(repr(out[k]) == repr(tags[k]) for k in tags.keys())
    assert media.packets(dest, threading.Event(), with_hash=False) == \
        media.packets(song, threading.Event(), with_hash=False)


def test_a_full_drive_is_caught_before_anything_is_written(tmp_path, monkeypatch, song):
    from collections import namedtuple
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda p: usage(10**9, 10**9, 1000))
    before = sha(song)
    with pytest.raises(engine.LevelerError, match="free"):
        run(song, tmp_path / "out" / song.name, Target(95.0))
    assert sha(song) == before and not list((tmp_path / "out").iterdir())
