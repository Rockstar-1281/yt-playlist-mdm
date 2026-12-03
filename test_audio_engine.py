"""Headless tests for the streaming audio engine and DSP helpers."""
from __future__ import annotations

import math
import os
import time
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication

import audio_engine as ae

ROOT = Path(__file__).resolve().parent
FFMPEG = ROOT / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
pytestmark = pytest.mark.skipif(
    not FFMPEG.is_file(), reason="bundled ffmpeg is required for decode tests")


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def engine(qt_app):
    eng = ae.AudioEngine(audio_enabled=False, ffmpeg_path=str(FFMPEG))
    yield eng
    eng.stop()


def make_wav(path: Path, seconds: float = 1.0, frequency: float = 440.0,
             rate: int = 44100, amplitude: float = 0.3) -> Path:
    frames = int(seconds * rate)
    t = np.arange(frames, dtype=np.float64) / rate
    mono = (amplitude * 32767 * np.sin(2 * np.pi * frequency * t)).astype("<i2")
    stereo = np.column_stack((mono, mono)).reshape(-1)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(stereo.tobytes())
    return path


def test_equal_power_gains():
    out0, in0 = ae.equal_power_gains(0.0)
    out1, in1 = ae.equal_power_gains(1.0)
    outm, inm = ae.equal_power_gains(0.5)
    assert out0 == pytest.approx(1.0)
    assert in0 == pytest.approx(0.0)
    assert out1 == pytest.approx(0.0, abs=1e-9)
    assert in1 == pytest.approx(1.0)
    assert outm == pytest.approx(math.sqrt(0.5), abs=1e-6)
    assert inm == pytest.approx(math.sqrt(0.5), abs=1e-6)


def test_normalise_spec_variants():
    assert ae.normalise_spec("a.mp3").path == "a.mp3"
    assert ae.normalise_spec(("b.mp3", 12, -3)).duration == 12
    assert ae.normalise_spec({"path": "c.mp3", "gain_db": 2}).gain_db == 2
    assert ae.normalise_spec(None) is None


def test_decoder_reads_audio(tmp_path):
    path = make_wav(tmp_path / "tone.wav", seconds=0.4)
    decoder = ae._Decoder(str(FFMPEG), str(path), 48000)
    try:
        assert decoder.wait_for_buffer(4800, 5.0)
        chunk = decoder.read(4096)
        assert chunk.shape == (4096, 2)
        assert chunk.dtype == np.float32
        assert np.abs(chunk).max() > 0.05
    finally:
        decoder.stop()


def test_engine_accepts_ffmpeg_directory(qt_app, tmp_path):
    assert ae.resolve_ffmpeg_path(str(FFMPEG.parent)) == str(FFMPEG)
    engine = ae.AudioEngine(
        audio_enabled=False, ffmpeg_path=str(FFMPEG.parent))
    try:
        path = make_wav(tmp_path / "tone.wav", seconds=0.4)
        engine.play(path, duration=0.4)
        assert engine.state == "playing"
        assert engine.ffmpeg_path() == str(FFMPEG)
    finally:
        engine.stop()


def test_engine_play_and_render(engine, tmp_path):
    path = make_wav(tmp_path / "tone.wav", seconds=0.6)
    engine.play(path, duration=0.6)
    assert engine.state == "playing"
    rendered = engine._render(4096)
    assert rendered.shape == (4096, 2)
    assert np.abs(rendered).max() > 0.01
    assert 0.0 < engine.position() < 0.2
    engine.stop()
    assert engine.state == "stopped"


def test_engine_finishes_without_next(engine, tmp_path):
    path = make_wav(tmp_path / "short.wav", seconds=0.4)
    events = []
    engine.finished.connect(lambda: events.append("finished"))
    engine.play(path, duration=0.4)
    for _ in range(100):
        engine._render(1024)
        if events:
            break
        time.sleep(0.005)
    assert events == ["finished"]
    assert engine.state == "stopped"


def test_engine_seek(engine, tmp_path):
    path = make_wav(tmp_path / "seek.wav", seconds=1.2)
    engine.play(path, duration=1.2)
    engine._render(480)
    engine.seek(0.6)
    assert engine.position() == pytest.approx(0.6, abs=0.05)
    engine._render(4800)
    assert 0.6 < engine.position() < 0.85


def test_engine_crossfade_to_next(engine, tmp_path):
    first = make_wav(tmp_path / "one.wav", seconds=0.8, frequency=330)
    second = make_wav(tmp_path / "two.wav", seconds=0.8, frequency=660)
    calls = []

    def provider():
        if calls:
            return None
        calls.append("next")
        return (str(second), 0.8, 0.0)

    started = []
    finished = []
    engine.track_started.connect(started.append)
    engine.finished.connect(lambda: finished.append(True))
    engine.set_next_provider(provider)
    engine.set_crossfade(0.3)
    engine.play(first, duration=0.8)
    for _ in range(200):
        engine._render(1024)
        if str(second) in started or finished:
            break
        time.sleep(0.005)
    assert calls == ["next"]
    assert str(second) in started
    assert finished == []
    for _ in range(200):
        engine._render(1024)
        if finished:
            break
        time.sleep(0.005)
    assert finished == [True]


def test_engine_gapless_prefetch(engine, tmp_path):
    first = make_wav(tmp_path / "g1.wav", seconds=0.6, frequency=220)
    second = make_wav(tmp_path / "g2.wav", seconds=0.6, frequency=550)
    provided = []

    def provider():
        if provided:
            return None
        provided.append(True)
        return second

    engine.set_next_provider(provider)
    engine.set_crossfade(0.0)
    engine.set_gapless(True)
    started = []
    engine.track_started.connect(started.append)
    engine.play(first, duration=0.6)
    for _ in range(60):
        engine._render(1024)
        if str(second) in started:
            break
    assert str(second) in started


def test_equalizer_boosts_band():
    rate = 48000
    t = np.arange(rate, dtype=np.float64) / rate
    signal = np.column_stack((
        np.sin(2 * np.pi * 1000 * t) * 0.2,
        np.sin(2 * np.pi * 1000 * t) * 0.2,
    )).astype(np.float32)
    flat = ae.Equalizer(rate)
    flat.set_gains([0.0] * len(ae.EQ_FREQS), 0.0)
    assert not flat.active
    boosted = ae.Equalizer(rate)
    gains = [0.0] * len(ae.EQ_FREQS)
    gains[ae.EQ_FREQS.index(1000)] = 9.0
    boosted.set_gains(gains, 0.0)
    assert boosted.active
    baseline = flat.process(signal)
    louder = boosted.process(signal)
    assert louder.shape == baseline.shape
    start = int(rate * 0.4)
    rms_base = float(np.sqrt(np.mean(baseline[start:] ** 2)))
    rms_boost = float(np.sqrt(np.mean(louder[start:] ** 2)))
    assert rms_boost > rms_base * 1.8


def test_engine_spectrum_and_gain(engine, tmp_path):
    path = make_wav(tmp_path / "spectrum.wav", seconds=0.5, frequency=1000)
    engine.play(path, duration=0.5)
    for _ in range(8):
        engine._render(2048)
    spectrum = engine.spectrum(32)
    assert len(spectrum) == 32
    assert max(spectrum) > 0.0
    assert engine._track_gain(ae.TrackSpec("x", 0, -6.0)) == pytest.approx(
        10 ** (-6 / 20), rel=1e-6)
    engine.set_replaygain_enabled(False)
    assert engine._track_gain(ae.TrackSpec("x", 0, -6.0)) == 1.0


def test_engine_probe_duration(engine, tmp_path):
    path = make_wav(tmp_path / "probe.wav", seconds=1.0)
    duration = engine.probe_duration(path)
    assert duration == pytest.approx(1.0, abs=0.1)


def test_engine_invalid_file_reports_error(engine, tmp_path):
    errors = []
    engine.error.connect(errors.append)
    engine.play(tmp_path / "does-not-exist.mp3")
    assert errors
    assert engine.state == "stopped"


def test_engine_clamps_settings(engine):
    engine.set_volume(2.0)
    assert engine.volume == 1.0
    engine.set_speed(5)
    assert engine.speed == ae.MAX_SPEED
    engine.set_crossfade(99)
    assert engine.crossfade == ae.MAX_CROSSFADE
    engine.set_equalizer([99] * len(ae.EQ_FREQS), 99, enabled=True)
    assert engine.equalizer_gains()[0] == 12.0
