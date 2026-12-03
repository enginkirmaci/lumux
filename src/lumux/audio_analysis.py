"""Audio analysis and audio -> light mapping (pure numpy, no GStreamer)."""

import colorsys
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple

import numpy as np

from lumux.utils.rgb_xy_converter import rgb_to_xy

# (low Hz, high Hz)
BANDS = {"bass": (20.0, 150.0), "mid": (150.0, 2000.0), "high": (2000.0, 10000.0)}


@dataclass
class AudioFeatures:
    """Per-frame audio features, all levels normalised to 0..1."""

    bass: float = 0.0
    mid: float = 0.0
    high: float = 0.0
    left: float = 0.0
    right: float = 0.0
    beat: bool = False
    beat_strength: float = 0.0


class AudioAnalyzer:
    """FFT band analysis with automatic gain control and beat detection."""

    # Half-life (s) of the automatic gain control's peak tracker (stereo balance).
    AGC_HALF_LIFE = 4.0
    # Time constant (s) of each band's running average. Levels are measured
    # against it: an average-loudness band reads 0.5, twice that reads 1.0.
    AVG_TAU = 3.0
    # Anything quieter than this (linear amplitude) counts as silence.
    SILENCE_FLOOR = 1e-4
    MIN_PEAK = 1e-3
    BEAT_REFRACTORY = 0.18

    def __init__(
        self,
        sample_rate: int = 44100,
        fft_size: int = 2048,
        sensitivity: float = 1.0,
    ):
        self.sample_rate = sample_rate
        self.fft_size = fft_size
        self.sensitivity = sensitivity

        self._window = np.hanning(fft_size).astype(np.float32)
        self._window_gain = float(self._window.sum() / 2.0)
        freqs = np.fft.rfftfreq(fft_size, 1.0 / sample_rate)
        self._band_bins = {
            name: np.where((freqs >= lo) & (freqs < hi))[0]
            for name, (lo, hi) in BANDS.items()
        }

        self._avgs: Dict[str, float] = {}
        self._stereo_peak = self.MIN_PEAK
        self._last_time: Optional[float] = None
        self._bass_history: Deque[Tuple[float, float]] = deque()
        self._prev_bass = 0.0
        self._last_beat = -1e9

    def reset(self) -> None:
        self._avgs = {}
        self._stereo_peak = self.MIN_PEAK
        self._last_time = None
        self._bass_history.clear()
        self._prev_bass = 0.0
        self._last_beat = -1e9

    def _normalise(self, raw: float, name: str, dt: float) -> float:
        avg = self._avgs.get(name)
        if avg is None:
            avg = raw
        else:
            alpha = 1.0 - math.exp(-dt / self.AVG_TAU)
            avg += alpha * (raw - avg)
        self._avgs[name] = avg
        if raw < self.SILENCE_FLOOR:
            return 0.0
        return float(min(1.0, raw / (2.0 * max(avg, self.MIN_PEAK)) * self.sensitivity))

    def process(self, frames: np.ndarray, now: Optional[float] = None) -> AudioFeatures:
        """Analyse the latest stereo frames (N, 2) and return features."""
        if now is None:
            now = time.monotonic()
        dt = 0.0 if self._last_time is None else max(0.0, now - self._last_time)
        self._last_time = now
        decay = 0.5 ** (dt / self.AGC_HALF_LIFE)

        if frames.ndim == 1:
            frames = np.stack([frames, frames], axis=1)
        frames = frames[-self.fft_size :]
        if len(frames) < self.fft_size:
            pad = np.zeros((self.fft_size - len(frames), frames.shape[1]), np.float32)
            frames = np.vstack([pad, frames])

        mono = frames.mean(axis=1)
        spectrum = np.abs(np.fft.rfft(mono * self._window)) / self._window_gain

        levels: Dict[str, float] = {}
        for name, bins in self._band_bins.items():
            raw = float(np.sqrt(np.mean(spectrum[bins] ** 2))) if len(bins) else 0.0
            levels[name] = self._normalise(raw, name, dt)

        rms_l = float(np.sqrt(np.mean(frames[:, 0] ** 2)))
        rms_r = float(np.sqrt(np.mean(frames[:, -1] ** 2)))
        self._stereo_peak = max(self._stereo_peak * decay, rms_l, rms_r, self.MIN_PEAK)
        left = min(1.0, rms_l / self._stereo_peak)
        right = min(1.0, rms_r / self._stereo_peak)

        beat, strength = self._detect_beat(levels["bass"], now)

        return AudioFeatures(
            bass=levels["bass"],
            mid=levels["mid"],
            high=levels["high"],
            left=left,
            right=right,
            beat=beat,
            beat_strength=strength,
        )

    def _detect_beat(self, bass: float, now: float) -> Tuple[bool, float]:
        """A beat is a bass level that jumps clearly above its recent average."""
        history = self._bass_history
        while history and now - history[0][0] > 1.0:
            history.popleft()
        average = sum(v for _, v in history) / len(history) if history else 0.0
        history.append((now, bass))

        rising = bass - self._prev_bass > 0.04
        self._prev_bass = bass

        if (
            bass > 0.25
            and bass > average * 1.25 + 0.05
            and rising
            and now - self._last_beat > self.BEAT_REFRACTORY
        ):
            self._last_beat = now
            return True, min(1.0, bass)
        return False, 0.0


# --------------------------------------------------------------------------
# Palettes
# --------------------------------------------------------------------------

Color = Tuple[int, int, int]

_ANCHORS: Dict[str, List[Color]] = {
    "fire": [(255, 40, 0), (255, 120, 0), (255, 200, 30), (255, 40, 60)],
    "ocean": [(0, 60, 255), (0, 180, 255), (0, 255, 200), (120, 60, 255)],
    "neon": [(255, 0, 200), (120, 0, 255), (0, 200, 255), (0, 255, 120)],
}

PALETTES = ["spectrum", "fire", "ocean", "neon"]


def palette_color(name: str, t: float) -> Color:
    """Return an RGB colour for position ``t`` (wraps, any real number)."""
    t = t % 1.0
    anchors = _ANCHORS.get(name)
    if anchors is None:  # "spectrum" and anything unknown
        r, g, b = colorsys.hsv_to_rgb(t, 1.0, 1.0)
        return int(r * 255), int(g * 255), int(b * 255)
    scaled = t * len(anchors)
    i = int(scaled) % len(anchors)
    frac = scaled - int(scaled)
    c0, c1 = anchors[i], anchors[(i + 1) % len(anchors)]
    return tuple(int(c0[k] + (c1[k] - c0[k]) * frac) for k in range(3))  # type: ignore[return-value]


# --------------------------------------------------------------------------
# Mapping features -> per-channel light colours
# --------------------------------------------------------------------------

ChannelColors = Dict[int, Tuple[Tuple[float, float], int]]

# How lively the lights are. Each preset tweaks the mapper:
#   attack_tau    - seconds lights take to rise towards a louder level (0 = instant)
#   release_scale - multiplies the fade-out time from the "Fade Out" setting
#   beat_flash    - how much of a beat flashes all lights
#   beat_jump     - how far the palette jumps on a beat
#   drift         - multiplies the slow palette drift
#   range         - dynamic range: 1 = full swings, lower = closer to the
#                   average brightness (calmer)
INTENSITIES = ["calm", "medium", "aggressive"]
INTENSITY_PRESETS = {
    "aggressive": dict(
        attack_tau=0.0,
        release_scale=1.0,
        beat_flash=0.6,
        beat_jump=1.0,
        drift=1.0,
        range=1.0,
    ),
    "medium": dict(
        attack_tau=0.10,
        release_scale=2.5,
        beat_flash=0.25,
        beat_jump=0.5,
        drift=0.6,
        range=0.65,
    ),
    "calm": dict(
        attack_tau=0.45,
        release_scale=6.0,
        beat_flash=0.0,
        beat_jump=0.0,
        drift=0.3,
        range=0.35,
    ),
}


class AudioLightMapper:
    """Turns audio features into colours for each entertainment channel.

    * Height (z) picks the frequency band: low lights follow the bass, high
      lights follow the treble.
    * Horizontal position (x) picks the stereo side.
    * The palette drifts slowly and jumps forward on every beat; beats also
      give every light a short flash.
    """

    def __init__(self, settings):
        self.settings = settings
        self._phase = 0.0
        self._beat_env = 0.0
        self._env: Dict[int, float] = {}
        self._mean = 0.0  # slow average loudness, the centre of the dynamic range
        self._last_time: Optional[float] = None

    def reset(self) -> None:
        self._mean = 0.0
        self._phase = 0.0
        self._beat_env = 0.0
        self._env.clear()
        self._last_time = None

    def map(
        self,
        features: AudioFeatures,
        positions: Dict[int, dict],
        now: Optional[float] = None,
    ) -> ChannelColors:
        if now is None:
            now = time.monotonic()
        dt = (
            0.0
            if self._last_time is None
            else min(0.25, max(0.0, now - self._last_time))
        )
        self._last_time = now
        s = self.settings

        preset = INTENSITY_PRESETS.get(
            getattr(s, "intensity", "medium"), INTENSITY_PRESETS["medium"]
        )

        # Palette motion and beat flash
        self._phase += dt * float(s.color_speed) * 0.05 * preset["drift"]
        self._beat_env *= math.exp(-dt / 0.18)
        if features.beat and preset["beat_flash"] > 0:
            self._phase += (
                0.07
                * features.beat_strength
                * float(s.color_speed)
                * preset["beat_jump"]
            )
            self._beat_env = max(
                self._beat_env, features.beat_strength * preset["beat_flash"] / 0.6
            )

        release = math.exp(
            -dt / ((0.04 + 0.4 * float(s.smoothing)) * preset["release_scale"])
        )
        attack_tau = preset["attack_tau"]
        attack = 1.0 if attack_tau <= 0 else 1.0 - math.exp(-dt / attack_tau)
        min_b = max(0.0, min(1.0, float(s.min_brightness)))
        max_b = max(0.05, min(1.0, float(s.max_brightness)))

        zs = [p.get("z", 0.0) for p in positions.values()]
        z_lo, z_hi = (min(zs), max(zs)) if zs else (0.0, 0.0)
        z_span = z_hi - z_lo

        total_lr = features.left + features.right

        out: ChannelColors = {}
        env_sum = 0.0
        for channel_id, pos in positions.items():
            x = max(-1.0, min(1.0, pos.get("x", 0.0)))
            if z_span > 1e-6:
                zn = (pos.get("z", 0.0) - z_lo) / z_span
                wb, wm, wh = 1.0 - zn, 1.0 - abs(2.0 * zn - 1.0) + 0.2, zn
            else:  # all lights at one height: blend the bands evenly
                zn = 0.5
                wb, wm, wh = 0.5, 0.3, 0.2
            level = (wb * features.bass + wm * features.mid + wh * features.high) / (
                wb + wm + wh
            )

            if total_lr > 1e-6:  # favour the louder stereo side
                balance = (features.right - features.left) / total_lr
                level *= 1.0 + 0.5 * x * balance
            level = max(0.0, min(1.0, level))

            env = self._env.get(channel_id, 0.0)
            if level > env:
                env += (level - env) * attack
            else:
                env = env * release + level * (1.0 - release)
            self._env[channel_id] = env
            env_sum += env

            # Squeeze swings towards the average loudness for calmer presets
            shaped = self._mean + (env - self._mean) * preset["range"]
            intensity = max(0.0, min(1.0, max(shaped, self._beat_env)))
            brightness = int(254 * max_b * (min_b + (1.0 - min_b) * intensity))
            brightness = max(1, min(254, brightness))

            t = self._phase + 0.12 * zn + 0.06 * (x + 1.0)
            r, g, b = palette_color(s.palette, t)
            out[channel_id] = (rgb_to_xy(r, g, b), brightness)

        if positions:
            alpha = 1.0 - math.exp(-dt / 4.0)
            self._mean += alpha * (env_sum / len(positions) - self._mean)
        return out
