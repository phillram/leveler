"""LUFS, true peaks and the limiter: right by the standards' own test signals, and the
same however the audio is cut into pieces."""

from __future__ import annotations

import numpy as np
import pytest

from leveler.loudness import R128, Limiter, TruePeak


def tone(db: float, seconds: float, rate: int = 48000, freq: float = 1000.0,
         channels: int = 2) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return np.tile(10 ** (db / 20) * np.sin(2 * np.pi * freq * t), (channels, 1))


def lufs(x: np.ndarray, rate: int = 48000, piece: int = 4800) -> float:
    meter = R128(rate, ["FL", "FR"][:x.shape[0]])
    for start in range(0, x.shape[1], piece):
        meter.feed(x[:, start:start + piece])
    return meter.integrated()


@pytest.mark.parametrize("rate", [48000, 44100, 32000])
@pytest.mark.parametrize("db", [-23.0, -33.0])
def test_ebu_tech_3341_steady_tones(rate, db):
    # Cases 1 and 2: a 1 kHz stereo tone at X dBFS measures X LUFS
    assert lufs(tone(db, 20, rate), rate) == pytest.approx(db, abs=0.1)


def test_ebu_tech_3341_relative_gate():
    # -36, -23, -36 dBFS for 10, 60, 10 s is -23 LUFS: the quiet parts fall under the
    # relative gate. Silence (-72) falls under the absolute one.
    x = np.concatenate([tone(db, s) for db, s in ((-72, 10), (-36, 10), (-23, 60), (-36, 10),
                                                  (-72, 10))], axis=1)
    assert lufs(x) == pytest.approx(-23.0, abs=0.1)


def test_a_change_is_predicted_across_the_gate():
    """Turning down a file with near-silent stretches pushes them under the -70 LUFS
    gate, so it measures louder than simply "now minus the change". gain_to allows
    for that and lands exactly."""
    from leveler.loudness import gain_to, integrated
    x = np.concatenate([tone(-60, 10), tone(-68.5, 40)], axis=1)
    meter = R128(48000, ["FL", "FR"])
    meter.feed(x)
    now = meter.integrated()
    gain = gain_to(meter.blocks(), -68.0)
    assert lufs(x * 10 ** ((-68.0 - now) / 20)) > -67   # the naive change would miss
    assert lufs(x * 10 ** (gain / 20)) == pytest.approx(-68.0, abs=0.01)
    assert integrated(meter.blocks(), gain) == pytest.approx(-68.0, abs=0.01)


def test_silence_and_short_sound_have_no_loudness():
    assert lufs(np.zeros((2, 48000 * 5))) is None
    assert lufs(tone(-20, 0.2)) is None


def test_surround_channels_weigh_more_and_lfe_not_at_all():
    # The same tone in both channels: -30 LUFS as front left and right
    x = tone(-30, 10)
    for second, weight in (("FR", 1.0), ("BL", 1.41), ("LFE", 0.0)):
        meter = R128(48000, ["FL", second])
        meter.feed(x)
        assert meter.integrated() == pytest.approx(-30 + 10 * np.log10((1 + weight) / 2), abs=0.1)


def test_true_peak_finds_peaks_between_samples():
    # A quarter-rate sine sampled 45 degrees off its crests: every sample is at 0.707
    t = np.arange(48000)
    x = (0.5 * np.sin(np.pi / 2 * t + np.pi / 4))[None, :]
    assert np.abs(x).max() == pytest.approx(0.5 * 0.7071, abs=1e-3)
    meter = TruePeak()
    for start in range(0, x.shape[1], 1000):
        meter.feed(x[:, start:start + 1000])
    assert meter.finish() == pytest.approx(0.5, rel=0.03)


def run_limiter(x, gain_db, ceiling_db, piece):
    limiter = Limiter(48000, x.shape[0], gain_db, ceiling_db)
    out = []
    for start in range(0, x.shape[1], piece):
        out += limiter.feed(x[:, start:start + piece])
    out += limiter.finish()
    return np.concatenate(out, axis=1), limiter


def peaky(seconds=20):
    rng = np.random.default_rng(7)
    x = 0.05 * rng.standard_normal((2, 48000 * seconds))
    x[:, ::48000] = 0.99    # a full-scale click every second
    return x


def test_limiter_holds_peaks_under_the_ceiling_and_leaves_the_rest_alone():
    x = peaky()
    y, limiter = run_limiter(x, 6.0, -1.0, 4096)
    assert y.shape == x.shape
    meter = TruePeak()
    meter.feed(y)
    assert 20 * np.log10(meter.finish()) <= -1.0 + 0.01
    assert limiter.deepest > 5
    # Away from the clicks, it's exactly 6 dB louder: not compressed
    untouched = np.isclose(y, x * 10 ** (6 / 20)).all(axis=0)
    assert untouched.mean() > 0.85


def test_limiter_is_exact_when_nothing_would_clip():
    x = peaky() * 0.1
    y, limiter = run_limiter(x, 3.0, -1.0, 1000)
    assert np.array_equal(y, x * 10 ** (3 / 20)) and limiter.deepest == 0


def test_limiter_gives_the_same_result_however_the_audio_is_cut():
    x = peaky(5)
    a, _ = run_limiter(x, 8.0, -1.0, 48000 * 5)
    b, _ = run_limiter(x, 8.0, -1.0, 777)
    assert np.allclose(a, b, atol=1e-12)
