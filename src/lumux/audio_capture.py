"""System audio capture for audio sync.

Captures whatever is playing on the default output (the sink *monitor*) via
GStreamer and keeps a short rolling buffer of stereo float samples that the
audio analyzer can read from.

Two pipelines are tried in order:

1. ``pulsesrc`` on a monitor source: the configured device, or (auto) the
   monitor of the output that is currently playing, found with ``pactl``.
2. ``pipewiresrc`` with ``stream.capture.sink=true`` - the default sink's
   monitor via PipeWire, for systems without ``pactl``/``pulsesrc``.
"""

import shutil
import subprocess
import threading
from typing import List, Optional, Tuple

import numpy as np

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
from gi.repository import Gst, GstApp  # noqa: E402,F401

from lumux.utils.logging import timed_print  # noqa: E402

Gst.init(None)

SAMPLE_RATE = 44100
CHANNELS = 2
# Keep a little over a second of audio; analysis only ever needs the latest
# few thousand frames.
BUFFER_FRAMES = SAMPLE_RATE

_CAPS = (
    f"audio/x-raw,format=F32LE,channels={CHANNELS},rate={SAMPLE_RATE},"
    "layout=interleaved"
)
_SINK = "appsink name=sink emit-signals=true sync=false max-buffers=8 drop=true"


def _pactl(*args: str) -> Optional[str]:
    pactl = shutil.which("pactl")
    if not pactl:
        return None
    try:
        out = subprocess.run([pactl, *args], capture_output=True, text=True, timeout=3)
        return out.stdout if out.returncode == 0 else None
    except Exception:
        return None


def list_monitor_sources() -> List[Tuple[str, str]]:
    """Return ``(source_name, state)`` for every output monitor, e.g. RUNNING."""
    out = _pactl("list", "short", "sources")
    sources = []
    for line in (out or "").splitlines():
        cols = line.split("\t")
        if len(cols) >= 2 and cols[1].endswith(".monitor"):
            sources.append((cols[1], cols[-1].strip()))
    return sources


def auto_monitor_source() -> Optional[str]:
    """Pick the monitor of the output that is actually playing.

    The default sink's monitor wins if it is running. Otherwise the first
    running monitor is used (apps are often routed to a non-default output,
    e.g. a mixer or another sound card), falling back to the default sink.
    """
    sink = (_pactl("get-default-sink") or "").strip()
    default = f"{sink}.monitor" if sink else None
    running = [name for name, state in list_monitor_sources() if state == "RUNNING"]
    if default and default in running:
        return default
    if running:
        return running[0]
    return default


class AudioCapture:
    """Rolling buffer of the system's output audio."""

    def __init__(self, device: str = ""):
        """
        Args:
            device: Optional PulseAudio source name (e.g. ``foo.monitor``).
                Empty means "monitor of the default output".
        """
        self.device = device
        self._pipeline: Optional[Gst.Pipeline] = None
        self._lock = threading.Lock()
        self._buffer = np.zeros((BUFFER_FRAMES, CHANNELS), dtype=np.float32)
        self._frames_received = 0
        self._last_error: Optional[str] = None

    # -- pipeline construction ------------------------------------------------

    def _candidate_pipelines(self) -> List[str]:
        tail = f"audioconvert ! audioresample ! {_CAPS} ! {_SINK}"
        candidates: List[str] = []
        if self.device:
            return [f"pulsesrc device={self.device} ! {tail}"]
        monitor = auto_monitor_source() if Gst.ElementFactory.find("pulsesrc") else None
        if monitor:
            candidates.append(f"pulsesrc device={monitor} ! {tail}")
        if Gst.ElementFactory.find("pipewiresrc"):
            # No pactl (e.g. sandbox): fall back to the default sink's monitor.
            candidates.append(
                'pipewiresrc stream-properties="props,stream.capture.sink=true,'
                'media.role=Production" ! ' + tail
            )
        return candidates

    # -- lifecycle ------------------------------------------------------------

    def start(self) -> bool:
        """Start capturing. Returns True once audio data is flowing."""
        if self._pipeline is not None:
            return True

        candidates = self._candidate_pipelines()
        if not candidates:
            self._last_error = "No usable GStreamer audio source (pipewiresrc/pulsesrc)"
            timed_print(f"Audio capture: {self._last_error}")
            return False

        for description in candidates:
            if self._try_pipeline(description):
                return True
        return False

    def _try_pipeline(self, description: str) -> bool:
        try:
            pipeline = Gst.parse_launch(description)
        except Exception as e:
            self._last_error = str(e)
            timed_print(f"Audio capture: bad pipeline ({e})")
            return False

        sink = pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_new_sample)

        self._frames_received = 0
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            pipeline.set_state(Gst.State.NULL)
            self._last_error = "pipeline failed to start"
            return False

        # PipeWire negotiates asynchronously; wait for the pipeline to settle.
        pipeline.get_state(2 * Gst.SECOND)
        bus = pipeline.get_bus()
        msg = bus.pop_filtered(Gst.MessageType.ERROR)
        if msg is not None:
            err, _ = msg.parse_error()
            self._last_error = err.message
            timed_print(f"Audio capture: {err.message}")
            pipeline.set_state(Gst.State.NULL)
            return False

        self._pipeline = pipeline
        timed_print(f"Audio capture started: {description.split('!')[0].strip()}")
        return True

    def stop(self) -> None:
        if self._pipeline is not None:
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None
        with self._lock:
            self._buffer[:] = 0
            self._frames_received = 0

    def is_running(self) -> bool:
        return self._pipeline is not None

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    @property
    def frames_received(self) -> int:
        return self._frames_received

    # -- data -----------------------------------------------------------------

    def _on_new_sample(self, sink) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            frames = np.frombuffer(info.data, dtype=np.float32)
            frames = frames[: (len(frames) // CHANNELS) * CHANNELS]
            frames = frames.reshape(-1, CHANNELS)
            self.push(frames)
        finally:
            buf.unmap(info)
        return Gst.FlowReturn.OK

    def push(self, frames: np.ndarray) -> None:
        """Append stereo frames (N, 2) to the rolling buffer."""
        n = len(frames)
        if n == 0:
            return
        with self._lock:
            if n >= BUFFER_FRAMES:
                self._buffer[:] = frames[-BUFFER_FRAMES:]
            else:
                self._buffer[:-n] = self._buffer[n:]
                self._buffer[-n:] = frames
            self._frames_received += n

    def latest(self, n: int) -> np.ndarray:
        """Return a copy of the most recent ``n`` stereo frames."""
        n = max(1, min(n, BUFFER_FRAMES))
        with self._lock:
            return self._buffer[-n:].copy()
