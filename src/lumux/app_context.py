"""Application wiring and shared services."""

import threading
from dataclasses import dataclass

from lumux.config.settings_manager import SettingsManager
from lumux.hue_bridge import HueBridge
from lumux.capture import ScreenCapture
from lumux.colors import ColorAnalyzer
from lumux.entertainment import EntertainmentStream
from lumux.sync import SyncController
from lumux.audio_sync import AudioSyncController
from lumux.zones import ZoneProcessor
from lumux.mode_manager import ModeManager
from lumux.utils.logging import timed_print


@dataclass(frozen=True)
class BridgeStatus:
    connected: bool
    configured: bool
    bridge_ip: str
    entertainment_zone_name: str = ""
    entertainment_channel_count: int = 0
    entertainment_connected: bool = False


class AppContext:
    def __init__(self, settings: SettingsManager):
        self.settings = settings

        self.bridge = HueBridge(settings.hue.bridge_ip, settings.hue.app_key)
        self.capture = ScreenCapture(
            scale_factor=settings.capture.scale_factor,
            black_bar_settings=settings.black_bar,
            source_type=settings.capture.source_type,
            restore_token=settings.capture.restore_token,
        )
        self.capture.set_on_restore_token_changed(self._on_restore_token_changed)
        self.zone_processor = ZoneProcessor(settings=settings.zones)
        self.color_analyzer = ColorAnalyzer(
            brightness_scale=settings.sync.brightness_scale, gamma=settings.sync.gamma
        )
        self.zone_mapping = settings.get_zone_mapping()

        self.entertainment_stream = None
        if settings.hue.client_key and settings.hue.entertainment_config_id:
            self.entertainment_stream = EntertainmentStream(
                bridge_ip=settings.hue.bridge_ip,
                app_key=settings.hue.app_key,
                client_key=settings.hue.client_key,
                entertainment_config_id=settings.hue.entertainment_config_id,
            )

        self.sync_controller = SyncController(
            bridge=self.bridge,
            capture=self.capture,
            zone_processor=self.zone_processor,
            color_analyzer=self.color_analyzer,
            zone_mapping=self.zone_mapping,
            settings=settings.sync,
            entertainment_stream=self.entertainment_stream,
        )

        self.audio_controller = AudioSyncController(
            settings=settings.audio,
            entertainment_stream=self.entertainment_stream,
        )

        self.mode_manager = ModeManager(
            bridge=self.bridge,
            sync_controller=self.sync_controller,
            entertainment_stream=self.entertainment_stream,
            reading_mode=settings.reading_mode,
            entertainment_config_id=settings.hue.entertainment_config_id,
            audio_controller=self.audio_controller,
        )

        self.sync_controller.set_on_stop_callback(
            self.mode_manager.on_video_sync_stopped
        )
        self.audio_controller.set_on_stop_callback(
            self.mode_manager.on_audio_sync_stopped
        )

        self._settings_lock = threading.Lock()

    def start(self) -> BridgeStatus:
        """Start background workers and attempt bridge connection."""
        return self.get_bridge_status(attempt_connect=True)

    def start_entertainment(self) -> bool:
        """Connect to entertainment streaming zone."""
        if not self.entertainment_stream:
            timed_print(
                "Entertainment stream not configured. Set client_key and entertainment_config_id."
            )
            return False

        if not self.bridge.test_connection():
            timed_print("Bridge not connected. Connect to bridge first.")
            return False

        return self.entertainment_stream.connect(self.bridge)

    def stop_entertainment(self):
        """Disconnect from entertainment streaming zone."""
        if self.entertainment_stream and self.entertainment_stream.is_connected():
            self.entertainment_stream.disconnect(self.bridge)

    def shutdown(self) -> None:
        """Stop background workers and any running sync, turning off lights."""
        if hasattr(self, "mode_manager"):
            self.mode_manager.turn_off(turn_off_lights=True)
        else:
            try:
                if self.sync_controller.is_running():
                    self.sync_controller.stop()
            finally:
                self.stop_entertainment()

    def apply_settings(self) -> None:
        """Apply current settings to live components atomically."""
        with self._settings_lock:
            hue = self.settings.hue
            if (self.bridge.bridge_ip, self.bridge.app_key) != (
                hue.bridge_ip,
                hue.app_key,
            ):
                self.bridge.bridge_ip = hue.bridge_ip
                self.bridge.app_key = hue.app_key
                self.bridge.hue = None
                self.bridge.bridge = None

            capture = self.settings.capture
            self.capture.update_scale_factor(capture.scale_factor)
            self.capture.source_type = capture.source_type

            self.capture.update_black_bar_settings(self.settings.black_bar)

            self.color_analyzer.brightness_scale = self.settings.sync.brightness_scale
            self.color_analyzer.gamma = self.settings.sync.gamma

            self.zone_processor.rows = int(self.settings.zones.rows)
            self.zone_processor.cols = int(self.settings.zones.cols)
            self.zone_processor._rebuild_zone_ids()

            if hue.client_key and hue.entertainment_config_id:
                if (
                    self.entertainment_stream is None
                    or self.entertainment_stream.entertainment_config_id
                    != hue.entertainment_config_id
                ):
                    self.stop_entertainment()
                    self.entertainment_stream = EntertainmentStream(
                        bridge_ip=hue.bridge_ip,
                        app_key=hue.app_key,
                        client_key=hue.client_key,
                        entertainment_config_id=hue.entertainment_config_id,
                    )
                    self.sync_controller.entertainment_stream = (
                        self.entertainment_stream
                    )
                    self.audio_controller.entertainment_stream = (
                        self.entertainment_stream
                    )

            if hasattr(self, "mode_manager"):
                self.mode_manager.reading_settings = self.settings.reading_mode

    def _on_restore_token_changed(self, token: str) -> None:
        """Persist the portal restore token so screen-share consent survives
        app restarts. Called by ScreenCapture whenever the portal issues or
        refreshes a token.
        """
        self.settings.capture.restore_token = token
        try:
            self.settings.save()
            if token:
                print(
                    f"[settings] Screen-share consent token saved to disk "
                    f"({len(token)} chars) — will persist across restarts"
                )
            else:
                print("[settings] Screen-share consent token cleared from disk")
        except Exception as e:
            timed_print(f"Error persisting capture restore token: {e}")

    def get_bridge_status(self, attempt_connect: bool = False) -> BridgeStatus:
        """Return current bridge status, optionally attempting a connection."""
        configured = bool(self.settings.hue.bridge_ip and self.settings.hue.app_key)
        connected = self.bridge.test_connection()

        if attempt_connect and configured and not connected:
            connected = self.bridge.connect()

        entertainment_zone_name = ""
        entertainment_channel_count = 0
        if connected and self.settings.hue.entertainment_config_id:
            configs = self.bridge.get_entertainment_configurations()
            for config in configs:
                if config.get("id") == self.settings.hue.entertainment_config_id:
                    entertainment_zone_name = config.get("name", "")
                    entertainment_channel_count = len(config.get("channels", []))
                    break

        entertainment_connected = (
            self.entertainment_stream is not None
            and self.entertainment_stream.is_connected()
        )

        return BridgeStatus(
            connected=connected,
            configured=configured,
            bridge_ip=self.settings.hue.bridge_ip,
            entertainment_zone_name=entertainment_zone_name,
            entertainment_channel_count=entertainment_channel_count,
            entertainment_connected=entertainment_connected,
        )

    def get_bridge_status_async(self, callback, attempt_connect: bool = False):
        """Fetch bridge status in a background thread and deliver via callback.

        Args:
            callback: Function to call with BridgeStatus result
            attempt_connect: Whether to attempt connection if not connected
        """

        def _worker():
            try:
                status = self.get_bridge_status(attempt_connect=attempt_connect)
            except Exception as e:
                timed_print(f"Error getting bridge status: {e}")
                status = BridgeStatus(
                    connected=False,
                    configured=bool(
                        self.settings.hue.bridge_ip and self.settings.hue.app_key
                    ),
                    bridge_ip=self.settings.hue.bridge_ip,
                )
            try:
                from gi.repository import GLib

                GLib.idle_add(callback, status)
            except Exception:
                callback(status)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
