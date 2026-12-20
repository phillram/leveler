"""Loudness as people hear it, true peaks, and a limiter, for audio fed in pieces.

    R128        integrated loudness in LUFS, by ITU-R BS.1770-4 / EBU R128: the
                K-weighted level of the whole file, ignoring silence and quiet
                stretches (gating)
    TruePeak    the loudest the sound gets between samples as well as on them,
                found by upsampling 4x, as BS.1770 describes
    Limiter     a gain change that also holds the rare peaks that would clip
                under a ceiling, smoothly, and leaves everything else alone

None of these keep the whole file in memory.
"""

from __future__ import annotations

import math

import numpy as np
from scipy.ndimage import minimum_filter1d, uniform_filter1d
from scipy.signal import lfilter, resample_poly

OVERSAMPLE = 4
SURROUND = {"BL", "BR", "SL", "SR", "SIDE_LEFT", "SIDE_RIGHT", "BACK_LEFT", "BACK_RIGHT"}


def k_weighting(rate: int) -> list[tuple[np.ndarray, np.ndarray]]:
    """BS.1770's two filters, a high shelf then a high pass, for any sample rate
    (the standard's 48 kHz coefficients, re-derived through the bilinear transform)."""
    gain, q, fc = 3.999843853973347, 0.7071752369554196, 1681.974450955533
    k = math.tan(math.pi * fc / rate)
    vh = 10 ** (gain / 20)
    vb = vh ** 0.4996667741545416
    a0 = 1 + k / q + k * k
    shelf = (np.array([(vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0,
                       (vh - vb * k / q + k * k) / a0]),
             np.array([1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]))
    q, fc = 0.5003270373238773, 38.13547087602444
    k = math.tan(math.pi * fc / rate)
    a0 = 1 + k / q + k * k
    high_pass = (np.array([1.0, -2.0, 1.0]),
                 np.array([1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]))
    return [shelf, high_pass]


def channel_weights(names: list[str]) -> np.ndarray:
    """BS.1770's weights: 1 for front channels, 1.41 for surrounds, 0 for LFE."""
    return np.array([0.0 if "LFE" in n.upper() else 1.41 if n.upper() in SURROUND else 1.0
                     for n in names])


class R128:
    """Integrated loudness. feed() float samples shaped (channels, n), -1..1."""

    def __init__(self, rate: int, channel_names: list[str]):
        self.rate = rate
        self.hop = int(round(rate * 0.1))       # 100 ms: blocks are 400 ms, overlapping 75%
        self.filters = k_weighting(rate)
        self.weights = channel_weights(channel_names)[:, None]
        n = len(channel_names)
        self.state = [np.zeros((n, 2)) for _ in self.filters]
        self.pending = np.zeros(0)              # weighted power not yet a whole hop
        self.hops: list[float] = []             # mean weighted power of each 100 ms

    def feed(self, x: np.ndarray) -> None:
        if x.shape[1] == 0:
            return
        y = x
        for i, (b, a) in enumerate(self.filters):
            y, self.state[i] = lfilter(b, a, y, axis=1, zi=self.state[i])
        power = np.concatenate([self.pending, (self.weights * y * y).sum(axis=0)])
        whole = len(power) // self.hop * self.hop
        if whole:
            self.hops.extend(power[:whole].reshape(-1, self.hop).mean(axis=1).tolist())
        self.pending = power[whole:]

    def blocks(self) -> np.ndarray:
        """The power of every 400 ms block, before gating."""
        hops = np.array(self.hops)
        if len(hops) < 4:
            return np.zeros(0)
        return (hops[:-3] + hops[1:-2] + hops[2:-1] + hops[3:]) / 4

    def integrated(self) -> float | None:
        """LUFS, or None when there's under 400 ms of sound above the absolute gate."""
        return integrated(self.blocks())


def integrated(blocks: np.ndarray, gain_db: float = 0.0) -> float | None:
    """Integrated loudness from block powers, as it would be gain_db louder. Not simply
    the loudness now plus gain_db: quiet blocks cross the -70 LUFS gate as the level
    changes, so a file with near-silent stretches moves a little more or less."""
    if not len(blocks):
        return None
    blocks = blocks * 10 ** (gain_db / 10)
    blocks = blocks[_lufs(blocks) > -70]
    if not len(blocks):
        return None
    relative = _lufs(blocks.mean()) - 10
    gated = blocks[_lufs(blocks) > relative]
    return float(_lufs(gated.mean())) if len(gated) else None


def gain_to(blocks: np.ndarray, target: float) -> float | None:
    """The gain, in dB, that brings integrated loudness to target exactly."""
    now = integrated(blocks)
    if now is None:
        return None
    gain = target - now
    for _ in range(20):
        level = integrated(blocks, gain)
        if level is None:
            break
        miss = target - level
        if abs(miss) < 0.001:
            break
        gain += miss
    return gain


def _lufs(power):
    return -0.691 + 10 * np.log10(np.maximum(power, 1e-20))


class TruePeak:
    """The largest absolute value between and on samples, by 4x upsampling."""

    CONTEXT = 32    # samples kept from the last piece, so joins upsample cleanly

    def __init__(self):
        self.tail: np.ndarray | None = None
        self.peak = 0.0

    def feed(self, x: np.ndarray) -> None:
        if x.shape[1] == 0:
            return
        self.peak = max(self.peak, float(np.abs(x).max()))
        if self.tail is None:   # the start: pad as if silence came before
            joined = np.concatenate([np.zeros((x.shape[0], self.CONTEXT)), x], axis=1)
        else:
            joined = np.concatenate([self.tail, x], axis=1)
        half = self.CONTEXT // 2
        if joined.shape[1] > self.CONTEXT:
            up = upsampled_peaks(joined)
            self.peak = max(self.peak, float(up[half:len(up) - half].max(initial=0.0)))
        self.tail = joined[:, -self.CONTEXT:]

    def finish(self) -> float:
        if self.tail is not None:   # the end: as if silence came after
            self.feed(np.zeros((self.tail.shape[0], self.CONTEXT)))
        return self.peak


def upsampled_peaks(x: np.ndarray) -> np.ndarray:
    """For each sample, the loudest point across channels from it up to the next one."""
    up = np.abs(resample_poly(x, OVERSAMPLE, 1, axis=1))
    return up.max(axis=0).reshape(-1, OVERSAMPLE).max(axis=1)


class Limiter:
    """Turn audio up or down by gain_db, and hold true peaks under ceiling_db.

    Where a peak would go over, the gain dips just enough, starting 5 ms before it
    and recovering over about 100 ms after, so the dip is smooth and short. Away
    from peaks the gain is exactly gain_db: the sound is not compressed.

    Audio goes in and comes out in pieces of any size; the output runs a little
    behind the input, and finish() returns the rest."""

    ATTACK, RELEASE = 0.005, 0.050
    BLOCK = 1.0     # seconds worked on at a time

    def __init__(self, rate: int, channels: int, gain_db: float, ceiling_db: float | None):
        self.gain = 10 ** (gain_db / 20)
        self.ceiling = None if ceiling_db is None else 10 ** (ceiling_db / 20)
        self.attack = max(1, round(rate * self.ATTACK))
        self.release = max(1, round(rate * self.RELEASE))
        # Every gain is decided by the samples within this distance of it
        self.margin = 4 * self.attack + 2 * self.release + TruePeak.CONTEXT
        self.block = int(rate * self.BLOCK)
        self.buffer = np.zeros((channels, self.margin))   # silence before the start
        self.done = self.margin                            # where unreturned output starts
        self.deepest = 0.0                                  # the most it ever dipped, dB

    def feed(self, x: np.ndarray) -> list[np.ndarray]:
        self.buffer = np.concatenate([self.buffer, x * self.gain], axis=1)
        out = []
        while self.buffer.shape[1] - self.done >= self.block + self.margin:
            out.append(self._run(self.block))
        return out

    def finish(self) -> list[np.ndarray]:
        remaining = self.buffer.shape[1] - self.done
        self.buffer = np.concatenate(
            [self.buffer, np.zeros((self.buffer.shape[0], self.margin))], axis=1)
        return [self._run(remaining)] if remaining else []

    def _run(self, n: int) -> np.ndarray:
        start = self.done - self.margin
        window = self.buffer[:, start:self.done + n + self.margin]
        part = window[:, self.margin:self.margin + n]
        if self.ceiling is not None:
            gain = self._gain(window)[self.margin:self.margin + n]
            if gain.min() < 1:
                self.deepest = max(self.deepest, -20 * math.log10(max(gain.min(), 1e-9)))
                part = part * gain
        self.buffer = self.buffer[:, self.done + n - self.margin:]
        self.done = self.margin
        return part

    def _gain(self, y: np.ndarray) -> np.ndarray:
        peaks = upsampled_peaks(y)
        need = np.minimum(1.0, self.ceiling / np.maximum(peaks, 1e-12))
        if need.min() >= 1:
            return need
        # Hold each dip for an attack either side, then average over the same span:
        # every average then covers only values at or below the dip, so it never
        # lets a peak through, and it moves smoothly.
        a = 2 * self.attack + 1
        fast = uniform_filter1d(minimum_filter1d(need, a), a)
        # Release: stay down for a while after a dip, then come back up gradually.
        r = self.release
        held = minimum_filter1d(fast, r, origin=(r - 1) // 2)       # the last r values
        slow = uniform_filter1d(held, r, origin=(r - 1) // 2)
        return np.minimum(fast, slow)
