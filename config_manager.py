#config_manager.py

# Manages persistent application settings, priority ordering, Focus Mode
# exemptions, monitor-to-audio-device mappings, and executable aliasing for Duckify.


from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


DEFAULT_CONFIG_PATH = os.path.join(
    os.path.expanduser("~"), ".duckify", "config.json"
)

# Maps helper/sub-process executables to their primary application executable
APP_ALIASES: Dict[str, str] = {
    "steamwebhelper.exe": "steam.exe",
}


def normalize_app_name(app_name: str) -> str:
    """
    Normalizes an executable name to its canonical application entry.
    Groups helper processes (such as `steamwebhelper.exe`) under their parent app.
    """
    if not app_name:
        return app_name
    return APP_ALIASES.get(app_name.lower(), app_name)


def _dedupe_normalized_list(items: List[Any]) -> List[str]:
    """Normalizes strings and removes duplicates while preserving order."""
    result: List[str] = []
    for item in items:
        norm = normalize_app_name(str(item))
        if norm and norm not in result:
            result.append(norm)
    return result


@dataclass
class DuckifyConfig:
    """Represents all configurable Duckify parameters."""

    # Core ducking envelope parameters
    duck_time_ms: int = 180              # Attack ramp duration (ms) to reach ducked volume
    release_time_ms: int = 400           # Release ramp duration (ms) back to baseline volume
    duck_release_delay_ms: int = 0        # Hold time before ramping back to baseline
    ducked_volume: float = 0.25          # Lowest volume multiplier (0.0 to 1.0) when ducked
    duck_sensitivity: float = 0.03       # Peak amplitude threshold (0.0 to 1.0) to trigger ducking

    # Ordered list of executable names (index 0 = highest priority, never ducked)
    priority_order: List[str] = field(default_factory=list)

    # Focus Mode settings
    focus_mode_enabled: bool = False
    focus_peek_duration_sec: float = 3.5     # How long notification audio stays faded in
    focus_fade_ms: int = 250                 # Fade-in/fade-out time for Focus Mode peeks
    focus_exempt_apps: List[str] = field(default_factory=list)

    # Monitor Audio Switching settings
    monitor_switching_enabled: bool = False
    # Maps Windows monitor device name (e.g. "\\\\.\\DISPLAY2") -> audio output device ID
    monitor_audio_map: Dict[str, str] = field(default_factory=dict)

    # UI preferences
    show_inactive_apps: bool = False
    ignored_audio_streams: List[str] = field(default_factory=list)


class ConfigManager:
    """Thread-safe manager for reading, modifying, and saving DuckifyConfig."""

    def __init__(self, config_path: str = DEFAULT_CONFIG_PATH) -> None:
        self.config_path = config_path
        self._lock = threading.RLock()
        self.config = DuckifyConfig()
        self.load()

    def load(self) -> DuckifyConfig:
        """Loads configuration from disk if available; creates defaults otherwise."""
        with self._lock:
            if not os.path.exists(self.config_path):
                self.save()
                return self.config

            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    raw: Dict[str, Any] = json.load(f)

                priority_order = _dedupe_normalized_list(list(raw.get("priority_order", [])))
                focus_exempt = sorted(
                    set(_dedupe_normalized_list(list(raw.get("focus_exempt_apps", []))))
                )

                self.config = DuckifyConfig(
                    duck_time_ms=int(raw.get("duck_time_ms", 180)),
                    release_time_ms=int(raw.get("release_time_ms", 400)),
                    duck_release_delay_ms=int(raw.get("duck_release_delay_ms", 0)),
                    ducked_volume=float(raw.get("ducked_volume", 0.25)),
                    duck_sensitivity=float(raw.get("duck_sensitivity", 0.03)),
                    priority_order=priority_order,
                    focus_mode_enabled=bool(raw.get("focus_mode_enabled", False)),
                    focus_peek_duration_sec=float(raw.get("focus_peek_duration_sec", 3.5)),
                    focus_fade_ms=int(raw.get("focus_fade_ms", 250)),
                    focus_exempt_apps=focus_exempt,
                    monitor_switching_enabled=bool(raw.get("monitor_switching_enabled", False)),
                    monitor_audio_map=dict(raw.get("monitor_audio_map", {})),
                    show_inactive_apps=bool(raw.get("show_inactive_apps", False)),
                    ignored_audio_streams=list(raw.get("ignored_audio_streams", [])),
                )
            except (OSError, ValueError, TypeError):
                # Fall back to safe defaults if the config file is corrupted
                self.config = DuckifyConfig()
                self.save()

            return self.config

    def save(self) -> None:
        """Atomically writes the current configuration to disk."""
        with self._lock:
            os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
            tmp_path = f"{self.config_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(asdict(self.config), f, indent=2)
            os.replace(tmp_path, self.config_path)

    def ensure_app_registered(self, app_name: str) -> bool:
        """
        Adds a normalized executable to the bottom of priority_order if not already present.
        Returns True if the list was updated.
        """
        canonical = normalize_app_name(app_name)
        with self._lock:
            if canonical not in self.config.priority_order:
                self.config.priority_order.append(canonical)
                self.save()
                return True
            return False

    def move_app_priority(
        self,
        app_name: str,
        direction: int,
        visible_apps: Optional[List[str]] = None,
    ) -> None:
        """
        Moves `app_name` up (-1) or down (+1) in `priority_order`.

        If `visible_apps` is provided, swaps relative to the adjacent visible app
        so clicking Up/Down always moves the row immediately in the UI even when
        offline apps sit between visible entries.
        """
        canonical = normalize_app_name(app_name)
        normalized_visible = (
            [normalize_app_name(item) for item in visible_apps]
            if visible_apps is not None
            else None
        )

        with self._lock:
            order = self.config.priority_order
            if canonical not in order:
                return

            idx = order.index(canonical)

            if normalized_visible and canonical in normalized_visible:
                vis_idx = normalized_visible.index(canonical)
                target_vis_idx = vis_idx + direction
                if 0 <= target_vis_idx < len(normalized_visible):
                    neighbor_name = normalized_visible[target_vis_idx]
                    if neighbor_name in order:
                        neighbor_idx = order.index(neighbor_name)
                        order[idx], order[neighbor_idx] = order[neighbor_idx], order[idx]
                        self.save()
                return

            target_idx = idx + direction
            if 0 <= target_idx < len(order):
                order[idx], order[target_idx] = order[target_idx], order[idx]
                self.save()

    def set_focus_exempt(self, app_name: str, exempt: bool) -> None:
        """Adds or removes a normalized executable from the Focus Mode exemption list."""
        canonical = normalize_app_name(app_name)
        with self._lock:
            exempt_set = set(self.config.focus_exempt_apps)
            if exempt:
                exempt_set.add(canonical)
            else:
                exempt_set.discard(canonical)
            self.config.focus_exempt_apps = sorted(exempt_set)
            self.save()

    def set_monitor_audio_device(self, monitor_name: str, device_id: Optional[str]) -> None:
        """Assigns or clears an audio output device ID for a given display monitor."""
        with self._lock:
            if device_id:
                self.config.monitor_audio_map[monitor_name] = device_id
            else:
                self.config.monitor_audio_map.pop(monitor_name, None)
            self.save()

    def set_audio_stream_ignored(self, stream_id: str, ignored: bool) -> None:
        """Adds or removes a persistent audio stream exclusion."""
        with self._lock:
            ignored_streams = set(self.config.ignored_audio_streams)
            if ignored:
                ignored_streams.add(stream_id)
            else:
                ignored_streams.discard(stream_id)
            self.config.ignored_audio_streams = sorted(ignored_streams)
            self.save()