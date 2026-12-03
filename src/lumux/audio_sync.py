"""Audio sync controller: drives the lights from the music that is playing.

Mirrors :class:`lumux.sync.SyncController` (start/stop/is_running/get_status/
get_stats) so the mode manager and GUI can treat both the same way.
"""

import queue
import threading
import time
from typing import Callable, Optional

from lumux.audio_analysis import AudioAnalyzer, AudioFeatures, AudioLightMapper
from lumux.audio_capture import SAMPLE_RATE, AudioCapture
from lumux.entertainment import EntertainmentStream
from lumux.utils.logging import timed_print


class AudioSyncController:
    def __init__(
        self,
        settings,
        entertainment_stream: Optional[EntertainmentStream] = None,
        capture: Optional[AudioCapture] = None,
    ):
        """
        Args:
            settings: An ``AudioSettings`` instance (read live every frame, so
                changes apply without restarting).
        """
        self.settings = settings
        self.entertainment_stream = entertainment_stream
        self.capture = capture or AudioCapture(device=settings.device)
        self.analyzer = AudioAnalyzer(
            sample_rate=SAMPLE_RATE, sensitivity=settings.sensitivity
        )
        self.mapper = AudioLightMapper(settings)

        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.queue: queue.Queue = queue.Queue(maxsize=100)
        self.lock = threading.Lock()
        self._on_stop_callback: Optional[Callable] = None
        self._stats = {"fps": 0.0, "frame_count": 0, "errors": 0}
        self.last_features = AudioFeatures()

    def set_on_stop_callback(self, callback: Callable):
        self._on_stop_callback = callback

    def start(self) -> bool:
        if self.running:
            return True
        if (
            not self.entertainment_stream
            or not self.entertainment_stream.is_connected()
        ):
            timed_print("Audio sync: entertainment stream not connected")
            return False

        self.capture.device = self.settings.device
        if not self.capture.start():
            timed_print(
                f"Audio sync: could not capture audio ({self.capture.last_error})"
            )
            return False

        self.analyzer.reset()
        self.mapper.reset()
        self._stats.update(fps=0.0, frame_count=0, errors=0)
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True, name="AudioSync")
        self.thread.start()
        return True

    def stop(self):
        if not self.running:
            return
        self.running = False
        if self.thread:
            self.thread.join(timeout=3)
            if self.thread.is_alive():
                timed_print("Warning: audio sync thread did not stop cleanly")
        self.capture.stop()
        if self._on_stop_callback:
            try:
                self._on_stop_callback()
            except Exception as e:
                timed_print(f"Error in audio sync stop callback: {e}")

    def is_running(self) -> bool:
        return self.running

    def _loop(self):
        frame_times = []
        positions = self.entertainment_stream.get_channel_positions()
        while self.running:
            started = time.monotonic()
            try:
                self.analyzer.sensitivity = float(self.settings.sensitivity)
                frames = self.capture.latest(self.analyzer.fft_size)
                features = self.analyzer.process(frames, now=started)
                self.last_features = features
                colors = self.mapper.map(features, positions, now=started)
                if colors and self.entertainment_stream.is_connected():
                    self.entertainment_stream.send_colors_xy(colors)
                self._queue_status("status", "syncing")
            except Exception as e:
                self._stats["errors"] += 1
                timed_print(f"Audio sync loop error: {e}")
                self._queue_status("error", str(e))
                time.sleep(1)

            fps = max(10, min(60, int(self.settings.fps)))
            time.sleep(max(0.0, 1.0 / fps - (time.monotonic() - started)))

            frame_times.append(time.monotonic() - started)
            frame_times = frame_times[-30:]
            with self.lock:
                self._stats["fps"] = len(frame_times) / sum(frame_times)
                self._stats["frame_count"] += 1

        self._queue_status("status", "stopped")

    def _queue_status(self, status_type: str, message, data=None):
        try:
            self.queue.put_nowait((status_type, message, data))
        except queue.Full:
            pass

    def get_status(self) -> Optional[tuple]:
        try:
            return self.queue.get_nowait()
        except queue.Empty:
            return None

    def get_stats(self) -> dict:
        with self.lock:
            return self._stats.copy()
