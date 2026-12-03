"""Streaming audio engine built on ffmpeg + numpy + QAudioSink.

Design
------
* ffmpeg decodes any supported container/codec to float32 stereo at the output
  device's sample rate, applying playback speed with ``atempo``.
* Each track gets a decoder thread that fills a bounded frame buffer.
* A timer pushes rendered blocks into QAudioSink (push mode) from the GUI
  thread, so the mixing/crossfade state machine is single-threaded.
* Equal-power crossfade pulls the next track from a provider callback, which
  the controller wires to the playback queue. Crossfade 0 still allows gapless
  playback because the next decoder is pre-rolled.
* A 10-band FFT equalizer (overlap-save) and a spectrum tap sit between the
  mixer and the sink.

The engine never touches the filesystem beyond ffmpeg/ffprobe. All queue and
library policy lives in ``MusicController``. ``audio_enabled=False`` skips
QAudioSink creation, which keeps unit tests headless.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np
from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtMultimedia import QAudio, QAudioFormat, QAudioSink, QMediaDevices

EQ_FREQS = (31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)
MIN_SPEED = 0.5
MAX_SPEED = 2.0
MAX_CROSSFADE = 12.0
_BUFFER_SECONDS = 0.5
_READ_FRAMES = 2048
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _creation_flags() -> int:
    return _CREATE_NO_WINDOW


def _app_base() -> Path:
    frozen_dir = getattr(sys, "_MEIPASS", None)
    if frozen_dir:
        return Path(frozen_dir)
    return Path(__file__).resolve().parent


def default_ffmpeg_path() -> str:
    names = ("ffmpeg.exe", "ffmpeg") if os.name == "nt" else ("ffmpeg",)
    candidates = []
    for name in names:
        candidates.extend((
            _app_base() / "bin" / name,
            _app_base() / name,
        ))
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return "ffmpeg"


def resolve_ffmpeg_path(value) -> str:
    """Accept either an ffmpeg executable or the directory containing it."""
    raw = str(value or "").strip()
    if not raw:
        return default_ffmpeg_path()
    candidate = Path(raw)
    try:
        if candidate.is_dir():
            executable = candidate / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            if executable.is_file():
                return str(executable)
            return default_ffmpeg_path()
    except OSError:
        pass
    return raw


def _ffprobe_for(ffmpeg_path: str) -> str:
    path = Path(ffmpeg_path)
    stem = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    candidate = path.with_name(stem)
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("ffprobe")
    return found or "ffprobe"


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def equal_power_gains(progress: float) -> tuple[float, float]:
    progress = clamp(progress, 0.0, 1.0)
    angle = progress * (np.pi / 2.0)
    return float(np.cos(angle)), float(np.sin(angle))


@dataclass
class TrackSpec:
    path: str
    duration: float = 0.0
    gain_db: float = 0.0


def normalise_spec(spec) -> Optional[TrackSpec]:
    if spec is None:
        return None
    if isinstance(spec, TrackSpec):
        return spec
    if isinstance(spec, (str, os.PathLike)):
        return TrackSpec(str(spec))
    if isinstance(spec, dict):
        return TrackSpec(
            str(spec.get("path", "")),
            float(spec.get("duration") or 0.0),
            float(spec.get("gain_db") or 0.0),
        )
    if isinstance(spec, (tuple, list)) and spec:
        duration = float(spec[1]) if len(spec) > 1 and spec[1] else 0.0
        gain = float(spec[2]) if len(spec) > 2 and spec[2] else 0.0
        return TrackSpec(str(spec[0]), duration, gain)
    path = getattr(spec, "path", None)
    if path:
        return TrackSpec(
            str(path),
            float(getattr(spec, "duration", 0) or 0),
            float(getattr(spec, "replaygain", 0) or 0),
        )
    return None


class _Decoder:
    """ffmpeg subprocess plus a bounded thread-safe frame buffer."""

    def __init__(
        self,
        ffmpeg_path: str,
        path: str,
        sample_rate: int,
        speed: float = 1.0,
        start: float = 0.0,
        chunk_frames: int = 4096,
    ) -> None:
        self.path = path
        self.sample_rate = sample_rate
        self.speed = speed
        self.start = max(0.0, float(start))
        self.error = ""
        self._chunk_frames = chunk_frames
        self._lock = threading.Condition()
        self._chunks: list[np.ndarray] = []
        self._buffered = 0
        self._eof = False
        self._stop = threading.Event()
        self._process: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._max_buffer = int(sample_rate * 8)
        self._start_process(ffmpeg_path)

    def _command(self, ffmpeg_path: str) -> list[str]:
        cmd = [
            ffmpeg_path,
            "-nostdin",
            "-v", "error",
            "-ss", f"{self.start:.3f}",
            "-i", self.path,
            "-vn",
            "-map", "0:a:0?",
            "-f", "f32le",
            "-acodec", "pcm_f32le",
            "-ar", str(self.sample_rate),
            "-ac", "2",
        ]
        if abs(self.speed - 1.0) > 1e-4:
            cmd.extend(["-af", f"atempo={self.speed:.5f}"])
        cmd.append("-")
        return cmd

    def _start_process(self, ffmpeg_path: str) -> None:
        try:
            self._process = subprocess.Popen(
                self._command(ffmpeg_path),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=_creation_flags(),
            )
        except OSError as exc:
            self.error = str(exc)
            self._eof = True
            return
        self._thread = threading.Thread(
            target=self._reader, name="audio-decode", daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            self._set_eof()
            return
        bytes_per_chunk = self._chunk_frames * 8
        try:
            while not self._stop.is_set():
                data = process.stdout.read(bytes_per_chunk)
                if not data:
                    break
                usable = len(data) - (len(data) % 8)
                if usable <= 0:
                    continue
                frames = np.frombuffer(data[:usable], dtype="<f4").reshape(-1, 2)
                with self._lock:
                    while (
                        self._buffered + len(frames) > self._max_buffer
                        and not self._stop.is_set()
                    ):
                        self._lock.wait(0.1)
                    if self._stop.is_set():
                        break
                    self._chunks.append(frames.copy())
                    self._buffered += len(frames)
                    self._lock.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            self._set_eof()

    def _set_eof(self) -> None:
        with self._lock:
            self._eof = True
            self._lock.notify_all()

    @property
    def eof(self) -> bool:
        with self._lock:
            return self._eof

    @property
    def buffered_frames(self) -> int:
        with self._lock:
            return self._buffered

    def read(self, frames: int) -> np.ndarray:
        if frames <= 0:
            return np.zeros((0, 2), dtype=np.float32)
        pieces: list[np.ndarray] = []
        remaining = int(frames)
        with self._lock:
            while remaining > 0 and self._chunks:
                chunk = self._chunks[0]
                if len(chunk) <= remaining:
                    pieces.append(chunk)
                    self._chunks.pop(0)
                    self._buffered -= len(chunk)
                    remaining -= len(chunk)
                else:
                    pieces.append(chunk[:remaining].copy())
                    self._chunks[0] = chunk[remaining:]
                    self._buffered -= remaining
                    remaining = 0
            self._lock.notify_all()
        if not pieces:
            return np.zeros((0, 2), dtype=np.float32)
        if len(pieces) == 1:
            return pieces[0]
        return np.concatenate(pieces, axis=0)

    def wait_for_buffer(self, frames: int, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            while self._buffered < frames and not self._eof:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._lock.wait(min(0.05, remaining))
            return self._buffered >= frames or self._eof

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._lock.notify_all()
        process = self._process
        if process is not None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    process.kill()
                except OSError:
                    pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            self._chunks.clear()
            self._buffered = 0
            self._eof = True


class Equalizer:
    """10-band graphic EQ using frequency-domain overlap-save filtering."""

    N = 4096
    HOP = 512

    def __init__(self, sample_rate: int) -> None:
        self.sample_rate = int(sample_rate)
        self.gains: list[float] = [0.0] * len(EQ_FREQS)
        self.preamp = 0.0
        self._response: Optional[np.ndarray] = None
        self._history: Optional[np.ndarray] = None
        self._in = np.zeros((0, 2), dtype=np.float32)
        self._out = np.zeros((0, 2), dtype=np.float32)

    @property
    def active(self) -> bool:
        return abs(self.preamp) > 0.01 or any(abs(g) > 0.01 for g in self.gains)

    def set_gains(self, gains, preamp: float = 0.0) -> None:
        cleaned = []
        for index in range(len(EQ_FREQS)):
            try:
                value = float(gains[index])
            except (IndexError, TypeError, ValueError):
                value = 0.0
            cleaned.append(round(clamp(value, -12.0, 12.0), 2))
        self.gains = cleaned
        self.preamp = clamp(float(preamp or 0.0), -12.0, 12.0)
        if self.active:
            self._response = self._design()
        else:
            self._response = None
            self.reset()

    def reset(self) -> None:
        self._history = None
        self._in = np.zeros((0, 2), dtype=np.float32)
        self._out = np.zeros((0, 2), dtype=np.float32)

    def refresh_sample_rate(self, sample_rate: int) -> None:
        sample_rate = int(sample_rate)
        if sample_rate == self.sample_rate:
            return
        self.sample_rate = sample_rate
        if self.active:
            self._response = self._design()
        self.reset()

    def _design(self) -> np.ndarray:
        freqs = np.fft.rfftfreq(self.N, 1.0 / self.sample_rate)
        response = np.ones(freqs.shape, dtype=np.complex128)
        z = np.exp(-2j * np.pi * freqs / self.sample_rate)
        for frequency, gain in zip(EQ_FREQS, self.gains):
            if abs(gain) < 0.01 or frequency >= self.sample_rate / 2:
                continue
            amplitude = 10.0 ** (gain / 40.0)
            omega = 2.0 * np.pi * frequency / self.sample_rate
            alpha = np.sin(omega) / (2.0 * 1.41)
            b0 = 1.0 + alpha * amplitude
            b1 = -2.0 * np.cos(omega)
            b2 = 1.0 - alpha * amplitude
            a0 = 1.0 + alpha / amplitude
            a1 = -2.0 * np.cos(omega)
            a2 = 1.0 - alpha / amplitude
            numerator = b0 + b1 * z + b2 * z * z
            denominator = a0 + a1 * z + a2 * z * z
            response *= numerator / denominator
        response *= 10.0 ** (self.preamp / 20.0)
        return response

    def process(self, frames: np.ndarray) -> np.ndarray:
        if not self.active or self._response is None:
            if len(self._in) or len(self._out):
                self.reset()
            return frames
        frames = np.asarray(frames, dtype=np.float32)
        if frames.ndim == 1:
            frames = frames.reshape(-1, 2)
        if len(frames) == 0:
            return frames
        self._in = np.concatenate((self._in, frames), axis=0)
        while len(self._in) >= self.HOP:
            chunk = self._in[: self.HOP]
            self._in = self._in[self.HOP:]
            if self._history is None:
                history = np.zeros((self.N - self.HOP, 2), dtype=np.float32)
            else:
                history = self._history
            block = np.concatenate((history, chunk), axis=0)
            spectrum = np.fft.rfft(block, axis=0) * self._response[:, None]
            filtered = np.fft.irfft(spectrum, n=self.N, axis=0)
            self._out = np.concatenate(
                (self._out, filtered[-self.HOP:].astype(np.float32)), axis=0)
            self._history = block[-(self.N - self.HOP):].copy()
        if len(self._out) >= len(frames):
            result = self._out[: len(frames)]
            self._out = self._out[len(frames):]
            return result
        result = np.zeros((len(frames), 2), dtype=np.float32)
        if len(self._out):
            result[: len(self._out)] = self._out
            self._out = np.zeros((0, 2), dtype=np.float32)
        return result


class AudioEngine(QObject):
    track_started = pyqtSignal(str)
    state_changed = pyqtSignal(str)
    finished = pyqtSignal()
    error = pyqtSignal(str)
    position_changed = pyqtSignal(float, float)

    def __init__(
        self,
        parent=None,
        ffmpeg_path: Optional[str] = None,
        audio_enabled: bool = True,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg = resolve_ffmpeg_path(ffmpeg_path)
        self._audio_enabled = bool(audio_enabled)
        self._device_name = ""
        self._sample_rate = 48000
        self._sample_format = QAudioFormat.SampleFormat.Float
        self._sink: Optional[QAudioSink] = None
        self._io = None
        self._timer = QTimer(self)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self._pump)
        self._state = "stopped"
        self._volume = 1.0
        self._speed = 1.0
        self._crossfade = 0.0
        self._gapless = True
        self._replaygain = True
        self._eq = Equalizer(self._sample_rate)
        self._eq_enabled = False
        self._eq_gains = [0.0] * len(EQ_FREQS)
        self._eq_preamp = 0.0
        self._active: Optional[_Decoder] = None
        self._active_spec: Optional[TrackSpec] = None
        self._active_gain = 1.0
        self._start_offset = 0.0
        self._frames_consumed = 0
        self._duration = 0.0
        self._pending: Optional[_Decoder] = None
        self._pending_spec: Optional[TrackSpec] = None
        self._pending_gain = 1.0
        self._pending_consumed = 0
        self._fading = False
        self._fade_total = 0
        self._fade_left = 0
        self._next_provider: Optional[Callable[[], object]] = None
        self._next_requested = False
        self._no_next = False
        self._last_path = ""
        self._last_duration = 0.0
        self._last_position = 0.0
        self._viz = np.zeros((0, 2), dtype=np.float32)
        self._probe_cache: dict[str, tuple[float, float]] = {}
        self._ending = False

    # -- configuration -----------------------------------------------------
    def set_ffmpeg_path(self, path: str) -> None:
        self._ffmpeg = resolve_ffmpeg_path(path)
        self._probe_cache.clear()

    def ffmpeg_path(self) -> str:
        return self._ffmpeg

    def set_next_provider(self, provider: Optional[Callable[[], object]]) -> None:
        self._next_provider = provider

    def set_output_device(self, name: str) -> None:
        name = str(name or "")
        if name == self._device_name:
            return
        self._device_name = name
        if self._active is not None:
            position = self.position()
            was_playing = self._state == "playing"
            self._teardown_output()
            self._ensure_output()
            if self._active is not None:
                self._restart_at(position, was_playing)

    def output_devices(self) -> list[str]:
        return [device.description() for device in QMediaDevices.audioOutputs()]

    def set_volume(self, value: float) -> None:
        self._volume = clamp(float(value), 0.0, 1.0)
        if self._sink is not None:
            self._sink.setVolume(self._volume)

    @property
    def volume(self) -> float:
        return self._volume

    def set_speed(self, value: float) -> None:
        new_speed = round(clamp(float(value), MIN_SPEED, MAX_SPEED), 2)
        if abs(new_speed - self._speed) < 1e-3:
            return
        position = self.position()
        was_playing = self._state == "playing"
        self._speed = new_speed
        if self._active is not None:
            self._restart_at(position, was_playing)

    @property
    def speed(self) -> float:
        return self._speed

    def set_crossfade(self, seconds: float) -> None:
        self._crossfade = round(clamp(float(seconds), 0.0, MAX_CROSSFADE), 1)

    @property
    def crossfade(self) -> float:
        return self._crossfade

    def set_gapless(self, enabled: bool) -> None:
        self._gapless = bool(enabled)

    @property
    def gapless(self) -> bool:
        return self._gapless

    def set_replaygain_enabled(self, enabled: bool) -> None:
        self._replaygain = bool(enabled)
        self._active_gain = self._track_gain(self._active_spec)
        self._pending_gain = self._track_gain(self._pending_spec)

    def set_equalizer(self, gains, preamp: float = 0.0, enabled: bool = True) -> None:
        self._eq_enabled = bool(enabled)
        self._eq_gains = [
            clamp(float(value), -12.0, 12.0)
            for value in (list(gains) + [0.0] * len(EQ_FREQS))[: len(EQ_FREQS)]
        ]
        self._eq_preamp = clamp(float(preamp or 0.0), -12.0, 12.0)
        self._apply_equalizer()

    def _apply_equalizer(self) -> None:
        if self._eq_enabled:
            self._eq.set_gains(self._eq_gains, self._eq_preamp)
        else:
            self._eq.set_gains([0.0] * len(EQ_FREQS), 0.0)

    def equalizer_gains(self) -> list[float]:
        return list(self._eq.gains)

    # -- transport ---------------------------------------------------------
    def play(
        self,
        path,
        duration: float = 0.0,
        gain_db: float = 0.0,
        start: float = 0.0,
    ) -> None:
        spec = TrackSpec(str(path), float(duration or 0.0), float(gain_db or 0.0))
        if not spec.path:
            self.error.emit("No track selected")
            return
        self._teardown_output()
        self._stop_decoders()
        self._ending = False
        self._last_path = spec.path
        self._last_duration = spec.duration
        self._last_position = max(0.0, float(start))
        if spec.duration <= 0:
            spec.duration = self.probe_duration(spec.path)
        self._ensure_output()
        self._active_spec = spec
        self._duration = spec.duration
        self._start_offset = max(0.0, float(start))
        self._frames_consumed = 0
        self._active_gain = self._track_gain(spec)
        self._eq.reset()
        self._active = _Decoder(
            self._ffmpeg, spec.path, self._sample_rate, self._speed, self._start_offset)
        self._next_requested = False
        self._no_next = False
        ready = self._active.wait_for_buffer(int(self._sample_rate * 0.2), 1.5)
        if self._active.error:
            message = f"Could not start playback with FFmpeg: {self._active.error}"
            self.error.emit(message)
            self._stop_decoders()
            self._state = "stopped"
            self.state_changed.emit(self._state)
            return
        if self._active.eof and self._active.buffered_frames == 0:
            self.error.emit(f"Could not decode audio from {Path(spec.path).name}")
            self._stop_decoders()
            self._state = "stopped"
            self.state_changed.emit(self._state)
            return
        self._state = "playing"
        self._start_sink()
        self._timer.start()
        self.track_started.emit(spec.path)
        self.state_changed.emit(self._state)
        self._pump()

    def pause(self) -> None:
        if self._state != "playing":
            return
        self._state = "paused"
        self._timer.stop()
        if self._sink is not None:
            self._sink.suspend()
        self.state_changed.emit(self._state)

    def resume(self) -> None:
        if self._state != "paused" or self._active is None:
            return
        self._state = "playing"
        if self._sink is not None:
            sink_state = self._sink.state()
            if sink_state == QAudio.State.SuspendedState:
                self._sink.resume()
            elif sink_state == QAudio.State.StoppedState:
                self._start_sink()
        self._timer.start()
        self.state_changed.emit(self._state)
        self._pump()

    def toggle_pause(self) -> None:
        if self._state == "playing":
            self.pause()
        elif self._state == "paused":
            self.resume()

    def stop(self) -> None:
        self._timer.stop()
        self._teardown_output()
        self._stop_decoders()
        self._last_position = 0.0
        if self._active_spec is not None:
            self._last_path = self._active_spec.path
        self._active_spec = None
        self._active = None
        self._duration = 0.0
        self._state = "stopped"
        self.state_changed.emit(self._state)

    def seek(self, seconds: float) -> None:
        if self._active_spec is None:
            return
        position = clamp(float(seconds), 0.0, self._duration or 1e9)
        was_playing = self._state == "playing"
        self._stop_pending()
        self._cancel_fade()
        self._restart_at(position, was_playing)

    def _restart_at(self, position: float, playing: bool) -> None:
        spec = self._active_spec
        if spec is None:
            return
        self._timer.stop()
        if self._sink is not None:
            try:
                self._sink.stop()
                self._sink.reset()
            except RuntimeError:
                pass
        self._io = None
        self._stop_decoders()
        self._start_offset = max(0.0, float(position))
        self._frames_consumed = 0
        self._last_position = self._start_offset
        self._active = _Decoder(
            self._ffmpeg, spec.path, self._sample_rate, self._speed, self._start_offset)
        self._next_requested = False
        self._no_next = False
        self._active.wait_for_buffer(int(self._sample_rate * 0.15), 1.0)
        self._fading = False
        self._fade_left = 0
        if playing:
            self._state = "playing"
            self._start_sink()
            self._timer.start()
            self.state_changed.emit(self._state)
            self._pump()
        else:
            self._state = "paused"
            self._start_sink()
            if self._sink is not None:
                self._sink.suspend()
            self.state_changed.emit(self._state)

    # -- status ------------------------------------------------------------
    @property
    def state(self) -> str:
        return self._state

    @property
    def duration(self) -> float:
        return float(self._duration or self._last_duration or 0.0)

    def current_path(self) -> str:
        return self._last_path

    def position(self) -> float:
        if self._active is None:
            return self._last_position
        source = self._start_offset + (self._frames_consumed / self._sample_rate) * self._speed
        if self._duration > 0:
            source = min(source, self._duration)
        self._last_position = max(0.0, source)
        return self._last_position

    def spectrum(self, bands: int = 48) -> list[float]:
        bands = max(4, int(bands))
        if len(self._viz) < 256:
            return [0.0] * bands
        block = self._viz[-4096:]
        mono = block.mean(axis=1).astype(np.float32)
        mono = mono * np.hanning(len(mono))
        spectrum = np.abs(np.fft.rfft(mono))
        freqs = np.fft.rfftfreq(len(mono), 1.0 / self._sample_rate)
        low = max(30.0, freqs[1] if len(freqs) > 1 else 30.0)
        high = min(16000.0, self._sample_rate / 2)
        edges = np.geomspace(low, max(high, low * 2), bands + 1)
        values = np.zeros(bands, dtype=np.float32)
        for index in range(bands):
            selected = (freqs >= edges[index]) & (freqs < edges[index + 1])
            if np.any(selected):
                values[index] = float(np.sqrt(np.mean(spectrum[selected] ** 2)))
        peak = float(values.max())
        if peak <= 1e-9:
            return [0.0] * bands
        return [float(clamp(value / peak, 0.0, 1.0)) for value in values]

    def probe_duration(self, path) -> float:
        path = str(path)
        try:
            stat = os.stat(path)
        except OSError:
            return 0.0
        cached = self._probe_cache.get(path)
        if cached is not None and abs(cached[0] - stat.st_mtime) < 1e-6:
            return cached[1]
        duration = 0.0
        ffprobe = _ffprobe_for(self._ffmpeg)
        try:
            result = subprocess.run(
                [
                    ffprobe, "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    path,
                ],
                capture_output=True, text=True, timeout=8.0,
                creationflags=_creation_flags(),
            )
            if result.returncode == 0:
                duration = float((result.stdout or "").strip().splitlines()[0])
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            duration = 0.0
        if duration <= 0:
            try:
                result = subprocess.run(
                    [self._ffmpeg, "-hide_banner", "-i", path],
                    capture_output=True, text=True, timeout=8.0,
                    creationflags=_creation_flags(),
                )
                text = (result.stderr or "") + (result.stdout or "")
                match = re.search(
                    r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
                if match:
                    duration = (
                        int(match.group(1)) * 3600
                        + int(match.group(2)) * 60
                        + float(match.group(3))
                    )
            except (OSError, ValueError, subprocess.TimeoutExpired):
                duration = 0.0
        self._probe_cache[path] = (stat.st_mtime, max(0.0, duration))
        return max(0.0, duration)

    # -- output ------------------------------------------------------------
    def _device(self):
        devices = QMediaDevices.audioOutputs()
        if self._device_name:
            for device in devices:
                if device.description() == self._device_name:
                    return device
        if devices:
            return devices[0]
        return QMediaDevices.defaultAudioOutput()

    def _pick_format(self, device) -> QAudioFormat:
        preferred = device.preferredFormat()
        rate = preferred.sampleRate() or 48000
        formats = []
        for sample in (QAudioFormat.SampleFormat.Float, QAudioFormat.SampleFormat.Int16):
            candidate = QAudioFormat()
            candidate.setSampleRate(rate)
            candidate.setChannelCount(2)
            candidate.setSampleFormat(sample)
            formats.append(candidate)
        for candidate in formats:
            try:
                if device.isFormatSupported(candidate):
                    return candidate
            except Exception:  # noqa: BLE001 - some backends raise on query
                continue
        fallback = QAudioFormat()
        fallback.setSampleRate(rate)
        fallback.setChannelCount(2)
        fallback.setSampleFormat(
            preferred.sampleFormat()
            if preferred.sampleFormat() in (
                QAudioFormat.SampleFormat.Float, QAudioFormat.SampleFormat.Int16)
            else QAudioFormat.SampleFormat.Int16
        )
        return fallback

    def _ensure_output(self) -> None:
        if not self._audio_enabled:
            self._sample_rate = 48000
            self._eq.refresh_sample_rate(self._sample_rate)
            return
        device = self._device()
        if device is None or device.isNull():
            self._audio_enabled = False
            self._sample_rate = 48000
            self._eq.refresh_sample_rate(self._sample_rate)
            self.error.emit("No audio output device was found")
            return
        fmt = self._pick_format(device)
        self._sample_rate = fmt.sampleRate() or 48000
        self._eq.refresh_sample_rate(self._sample_rate)
        self._sample_format = fmt.sampleFormat()
        self._sink = QAudioSink(device, fmt, self)
        bytes_per_frame = max(2, fmt.bytesPerFrame() or 8)
        self._sink.setBufferSize(int(self._sample_rate * _BUFFER_SECONDS * bytes_per_frame))
        self._sink.setVolume(self._volume)
        self._sink.stateChanged.connect(self._on_sink_state)

    def _start_sink(self) -> None:
        if self._sink is None:
            return
        try:
            self._io = self._sink.start()
        except Exception as exc:  # noqa: BLE001
            self.error.emit(f"Audio output failed: {exc}")
            self._io = None

    def _teardown_output(self) -> None:
        self._timer.stop()
        if self._sink is not None:
            try:
                self._sink.stop()
            except RuntimeError:
                pass
            self._sink.deleteLater()
            self._sink = None
        self._io = None

    def _on_sink_state(self, state) -> None:
        if state == QAudio.State.StoppedState and self._state == "playing":
            if self._active is not None and not self._ending:
                return

    def _write_output(self, frames: np.ndarray) -> None:
        if self._io is None or not len(frames):
            return
        if self._sample_format == QAudioFormat.SampleFormat.Float:
            payload = frames.astype("<f4", copy=False).tobytes()
        elif self._sample_format == QAudioFormat.SampleFormat.Int16:
            clipped = np.clip(frames, -1.0, 1.0)
            payload = (clipped * 32767.0).astype("<i2").tobytes()
        else:
            payload = frames.astype("<f4").tobytes()
        try:
            self._io.write(payload)
        except RuntimeError:
            self._io = None

    def _pump(self) -> None:
        if self._state != "playing" or self._active is None:
            return
        if self._sink is None:
            return
        free = self._sink.bytesFree()
        if free <= 0:
            return
        bytes_per_frame = max(2, self._sink.format().bytesPerFrame() or 8)
        frames = min(
            int(free // bytes_per_frame),
            max(1, int(self._sample_rate * 0.1)),
        )
        if frames <= 0:
            return
        data = self._render(frames)
        if self._state != "playing":
            return
        self._write_output(data)
        self.position_changed.emit(self.position(), self.duration)

    # -- mixing ------------------------------------------------------------
    def _track_gain(self, spec: Optional[TrackSpec]) -> float:
        if spec is None or not self._replaygain:
            return 1.0
        return float(10.0 ** (clamp(spec.gain_db, -24.0, 24.0) / 20.0))

    def _remaining_output_frames(self) -> float:
        if self._duration <= 0:
            return float("inf")
        source_pos = self._start_offset + (
            self._frames_consumed / self._sample_rate) * self._speed
        remaining_source = max(0.0, self._duration - source_pos)
        return remaining_source * self._sample_rate / self._speed

    def _request_next(self) -> Optional[TrackSpec]:
        if self._next_requested:
            return None
        self._next_requested = True
        if self._next_provider is None:
            self._no_next = True
            return None
        try:
            spec = normalise_spec(self._next_provider())
        except Exception as exc:  # noqa: BLE001
            self.error.emit(str(exc))
            spec = None
        if spec is None or not spec.path:
            self._no_next = True
            return None
        if spec.duration <= 0:
            spec.duration = self.probe_duration(spec.path)
        return spec

    def _maybe_prefetch(self) -> None:
        if self._active is None or self._pending is not None or self._no_next:
            return
        if not (self._gapless or self._crossfade > 0):
            return
        if self._duration <= 0:
            return
        remaining = self._remaining_output_frames()
        window = (
            self._crossfade * self._sample_rate + self._sample_rate * 1.0
            if self._crossfade > 0
            else self._sample_rate * 1.5
        )
        if remaining > window:
            return
        spec = self._request_next()
        if spec is None:
            return
        self._pending_spec = spec
        self._pending_gain = self._track_gain(spec)
        self._pending = _Decoder(
            self._ffmpeg, spec.path, self._sample_rate, self._speed, 0.0)
        self._pending_consumed = 0

    def _start_fade_if_due(self) -> None:
        if self._fading or self._pending is None or self._crossfade <= 0:
            return
        remaining = self._remaining_output_frames()
        fade_frames = int(self._crossfade * self._sample_rate)
        if remaining > fade_frames:
            return
        if self._pending.buffered_frames <= 0 and not self._pending.eof:
            return
        self._fading = True
        self._fade_total = max(1, int(min(remaining, fade_frames)))
        self._fade_left = self._fade_total
        self._pending_consumed = 0

    def _swap_to_next(self) -> bool:
        if self._pending is None or self._pending_spec is None:
            return False
        old = self._active
        was_fading = self._fading
        self._active = self._pending
        self._active_spec = self._pending_spec
        self._active_gain = self._pending_gain
        self._duration = self._pending_spec.duration or self.probe_duration(
            self._pending_spec.path)
        self._start_offset = 0.0
        self._frames_consumed = self._pending_consumed if was_fading else 0
        self._pending = None
        self._pending_spec = None
        self._pending_gain = 1.0
        self._pending_consumed = 0
        self._fading = False
        self._fade_left = 0
        self._next_requested = False
        self._no_next = False
        self._last_path = self._active_spec.path
        self._last_duration = self._duration
        if old is not None and old is not self._active:
            old.stop()
        self.track_started.emit(self._last_path)
        return True

    def _stop_pending(self) -> None:
        if self._pending is not None:
            self._pending.stop()
        self._pending = None
        self._pending_spec = None
        self._pending_gain = 1.0
        self._pending_consumed = 0
        self._fading = False
        self._fade_left = 0
        self._next_requested = False
        self._no_next = False

    def _cancel_fade(self) -> None:
        self._fading = False
        self._fade_left = 0

    def _finish_playback(self) -> None:
        if self._ending:
            return
        self._ending = True
        self._timer.stop()
        self._last_position = self.position()
        if self._sink is not None:
            try:
                self._sink.stop()
            except RuntimeError:
                pass
        self._stop_decoders()
        self._active = None
        self._active_spec = None
        self._duration = 0.0
        self._state = "stopped"
        self.state_changed.emit(self._state)
        self.finished.emit()

    def _stop_decoders(self) -> None:
        active = self._active
        pending = self._pending
        self._active = None
        self._pending = None
        self._pending_spec = None
        self._pending_consumed = 0
        self._fading = False
        self._fade_left = 0
        if active is not None:
            active.stop()
        if pending is not None:
            pending.stop()

    def _render(self, frames: int) -> np.ndarray:
        output = np.zeros((frames, 2), dtype=np.float32)
        if self._active is None:
            return output
        offset = 0
        chained = 0
        while offset < frames and chained < 8:
            chained += 1
            self._maybe_prefetch()
            self._start_fade_if_due()
            if self._fading and self._pending is not None:
                want = frames - offset
                available_a = self._active.buffered_frames if self._active else 0
                available_b = self._pending.buffered_frames
                count = min(want, self._fade_left, available_a, available_b)
                if count <= 0:
                    if self._active is not None and self._active.eof and available_a == 0:
                        if self._fade_left > 0:
                            self._fade_left = 0
                        self._swap_to_next()
                        continue
                    if self._pending.eof and available_b == 0:
                        self._swap_to_next()
                        continue
                    break
                active_frames = self._active.read(count)
                next_frames = self._pending.read(count)
                count = min(len(active_frames), len(next_frames), count)
                if count <= 0:
                    break
                progress_start = 1.0 - (self._fade_left / max(1, self._fade_total))
                steps = (np.arange(count, dtype=np.float32) + 1.0) / max(
                    1, self._fade_total)
                progress = progress_start + steps
                gain_out = np.cos(np.clip(progress, 0.0, 1.0) * (np.pi / 2.0))
                gain_in = np.sin(np.clip(progress, 0.0, 1.0) * (np.pi / 2.0))
                mixed = (
                    active_frames[:count] * gain_out[:, None] * self._active_gain
                    + next_frames[:count] * gain_in[:, None] * self._pending_gain
                )
                output[offset: offset + count] = mixed.astype(np.float32)
                self._frames_consumed += count
                self._pending_consumed += count
                self._fade_left -= count
                offset += count
                if self._fade_left <= 0:
                    self._swap_to_next()
                continue
            active = self._active
            if active is None:
                break
            chunk = active.read(min(frames - offset, _READ_FRAMES))
            if len(chunk) == 0:
                if active.eof:
                    if self._pending is not None:
                        self._swap_to_next()
                        continue
                    spec = self._request_next()
                    if spec is not None:
                        self._pending_spec = spec
                        self._pending_gain = self._track_gain(spec)
                        self._pending = _Decoder(
                            self._ffmpeg, spec.path, self._sample_rate,
                            self._speed, 0.0)
                        self._swap_to_next()
                        continue
                    self._finish_playback()
                    break
                break
            output[offset: offset + len(chunk)] = (
                chunk.astype(np.float32) * self._active_gain)
            self._frames_consumed += len(chunk)
            offset += len(chunk)
        if self._eq_enabled or self._eq.active:
            output = self._eq.process(output)
        elif len(self._eq._in) or len(self._eq._out):
            self._eq.reset()
        if offset > 0:
            self._viz = np.concatenate((self._viz, output[:offset]), axis=0)[-8192:]
        self._last_position = self.position()
        return output
