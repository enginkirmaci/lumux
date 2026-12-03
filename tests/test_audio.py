"""Tests for audio analysis, mapping and settings (no hardware needed)."""

import numpy as np

from lumux.audio_analysis import (
    AudioAnalyzer,
    AudioFeatures,
    AudioLightMapper,
    PALETTES,
    palette_color,
)
from lumux.config.settings_manager import AudioSettings

SR = 44100


def tone(freq, n=2048, amp=0.5, stereo=(1.0, 1.0)):
    t = np.arange(n) / SR
    mono = (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)
    return np.stack([mono * stereo[0], mono * stereo[1]], axis=1)


def run(analyzer, frames, seconds=3.0, fps=40):
    f = None
    for i in range(int(seconds * fps)):
        f = analyzer.process(frames, now=i / fps)
    return f


def test_silence_gives_zero_levels():
    f = run(AudioAnalyzer(), np.zeros((2048, 2), np.float32))
    assert (f.bass, f.mid, f.high) == (0.0, 0.0, 0.0)
    assert not f.beat


def test_bands_follow_frequency():
    low = run(AudioAnalyzer(), tone(80))
    mid = run(AudioAnalyzer(), tone(800))
    high = run(AudioAnalyzer(), tone(5000))
    assert low.bass > 0.3 and low.high < 0.05
    assert mid.mid > 0.3 and mid.bass < 0.05
    assert high.high > 0.3 and high.mid < 0.05


def test_stereo_balance():
    f = run(AudioAnalyzer(), tone(440, stereo=(1.0, 0.2)))
    assert f.left > f.right


def test_beat_on_bass_hit_after_quiet_bass():
    a = AudioAnalyzer()
    quiet = tone(80, amp=0.02)
    for i in range(40):
        a.process(quiet, now=i / 40)
    f = a.process(tone(80, amp=0.8), now=1.0)
    assert f.beat and f.beat_strength > 0.25
    # refractory period: an immediate second hit is not a new beat
    assert not a.process(tone(80, amp=0.9), now=1.05).beat


def test_palettes_return_valid_rgb():
    for name in PALETTES:
        for t in (0.0, 0.3, 0.99, 1.7, -0.4):
            assert all(0 <= c <= 255 for c in palette_color(name, t))


POSITIONS = {
    0: {"x": -1.0, "y": 0.0, "z": -1.0},
    1: {"x": 1.0, "y": 0.0, "z": -1.0},
    2: {"x": -1.0, "y": 0.0, "z": 1.0},
    3: {"x": 1.0, "y": 0.0, "z": 1.0},
}


def test_mapper_height_selects_band():
    m = AudioLightMapper(AudioSettings(intensity="aggressive"))
    bass_only = AudioFeatures(bass=1.0, left=1.0, right=1.0)
    out = m.map(bass_only, POSITIONS, now=0.0)
    # low lights (z=-1) brighter than high lights (z=+1) for bass
    assert out[0][1] > out[2][1]
    assert set(out) == set(POSITIONS)


def test_mapper_brightness_limits_and_silence_floor():
    s = AudioSettings(min_brightness=0.1, max_brightness=0.5)
    m = AudioLightMapper(s)
    silent = m.map(AudioFeatures(), POSITIONS, now=0.0)
    loud = m.map(
        AudioFeatures(bass=1, mid=1, high=1, left=1, right=1), POSITIONS, now=0.025
    )
    for ch in POSITIONS:
        assert 1 <= silent[ch][1] <= 254
        assert silent[ch][1] < loud[ch][1] <= int(254 * 0.5)


def test_mapper_works_with_flat_layout_and_no_channels():
    m = AudioLightMapper(AudioSettings())
    flat = {i: {"x": 0.0, "y": 0.0, "z": 0.0} for i in range(3)}
    assert len(m.map(AudioFeatures(bass=1), flat, now=0.0)) == 3
    assert m.map(AudioFeatures(), {}, now=0.0) == {}


def test_beat_advances_palette():
    m = AudioLightMapper(AudioSettings(color_speed=1.0))
    a = m.map(AudioFeatures(), POSITIONS, now=0.0)
    b = m.map(AudioFeatures(beat=True, beat_strength=1.0), POSITIONS, now=0.025)
    assert a[0][0] != b[0][0]


def test_audio_settings_validation(tmp_path, monkeypatch):
    from lumux.config.settings_manager import SettingsManager

    monkeypatch.setenv("HOME", str(tmp_path))
    SettingsManager._instance = None
    try:
        sm = SettingsManager()
        sm.audio.sensitivity = 99
        sm.audio.palette = "nope"
        sm.audio.fps = 1000
        sm.save()
        assert sm.audio.sensitivity == 3.0
        assert sm.audio.palette == "spectrum"
        assert sm.audio.fps == 60
        SettingsManager._instance = None
        assert SettingsManager().audio.sensitivity == 3.0
    finally:
        SettingsManager._instance = None


def _brightness_trace(intensity):
    """Brightness of one light over 6s of a steady 2 Hz bass pulse."""
    m = AudioLightMapper(AudioSettings(intensity=intensity))
    trace = []
    for i in range(240):
        t = i / 40
        on = (t * 2) % 1.0 < 0.2
        f = AudioFeatures(
            bass=1.0 if on else 0.1,
            mid=0.3,
            high=0.2,
            left=1,
            right=1,
            beat=on and (t * 2) % 1.0 < 0.025,
            beat_strength=1.0,
        )
        trace.append(m.map(f, POSITIONS, now=t)[0][1])
    return trace[80:]  # skip warm-up


def test_intensity_presets_get_calmer():
    swings = {k: np.std(_brightness_trace(k)) for k in ("aggressive", "medium", "calm")}
    assert swings["aggressive"] > swings["medium"] > swings["calm"]


def test_calm_has_no_beat_flash():
    m = AudioLightMapper(AudioSettings(intensity="calm"))
    m.map(AudioFeatures(), POSITIONS, now=0.0)
    m.map(AudioFeatures(beat=True, beat_strength=1.0), POSITIONS, now=0.025)
    assert m._beat_env == 0.0


def test_silence_still_goes_dark_in_every_intensity():
    for k in ("aggressive", "medium", "calm"):
        m = AudioLightMapper(AudioSettings(intensity=k, min_brightness=0.0))
        loud = AudioFeatures(bass=1, mid=1, high=1, left=1, right=1)
        for i in range(80):
            m.map(loud, POSITIONS, now=i / 40)
        for i in range(80, 600):  # 13s of silence
            out = m.map(AudioFeatures(), POSITIONS, now=i / 40)
        assert out[0][1] <= 12, k
