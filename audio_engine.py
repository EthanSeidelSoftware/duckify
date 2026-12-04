"""
audio_engine.py
---------------
Real-time Windows Core Audio (WASAPI) engine for Duckify.

Responsibilities:
- Discovers all active application audio streams, groups helper processes (e.g.
  `steamwebhelper.exe` under `steam.exe`), and registers new apps.
- Tracks each app's un-ducked baseline volume so user slider changes are respected.
- Evaluates top-down priority rules against live peak meter values.
- Smoothly ramps volume down (Duck Time) and back up (Release Time) to Ducked Volume.
- Implements Focus Mode: mutes unfocused non-exempt apps, and allows `System Sounds`
  notification chimes to peek on a clear rising spike.
- Coordinates per-app audio output routing when a window moves to a mapped monitor
  without modifying the system-wide default playback device.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional

import comtypes
from pycaw.pycaw import AudioUtilities, IAudioMeterInformation, ISimpleAudioVolume

from audio_router import AudioRouter
from config_manager import ConfigManager, normalize_app_name
from window_monitor import get_app_monitor_placements, get_foreground_app_name


SYSTEM_SOUNDS_NAME = "System Sounds"


@dataclass
class AppAudioState:
    """Live runtime state for a single application with one or more audio streams."""

    app_name: str
    is_active: bool = True
    baseline_volume: float = 1.0          # Un-ducked user volume ceiling (0.0 to 1.0)
    current_multiplier: float = 1.0       # Current gain multiplier applied to baseline
    target_multiplier: float = 1.0        # Desired gain multiplier
    is_muted: bool = False                # Whether Focus Mode currently mutes this app
    peak_level: float = 0.0               # Live audio peak meter (0.0 to 1.0)
    prev_peak_level: float = 0.0          # Previous tick peak meter for spike detection
    is_triggering_duck: bool = False      # True if exceeding sensitivity threshold
    is_being_ducked: bool = False         # True if lowered by a higher-priority app
    focus_peek_until: float = 0.0         # Timestamp until which notification audio fades in
    focus_peek_cooldown_until: float = 0.0
    status_label: str = "Active"          # Human-readable status for the UI


class DuckifyEngine:
    """Background real-time audio processor and session coordinator."""

    TICK_INTERVAL_SEC = 0.025        # 40 Hz envelope update rate (25 ms per tick)
    DISCOVERY_INTERVAL_SEC = 1.0     # Scan for new/closed audio sessions every 1.0 s
    MONITOR_POLL_INTERVAL_SEC = 0.5  # Check window-to-monitor placement every 0.5 s

    def __init__(self, config_manager: ConfigManager) -> None:
        self.config_manager = config_manager
        self.router = AudioRouter()

        self._lock = threading.RLock()
        self._apps: Dict[str, AppAudioState] = {}
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._own_pid = os.getpid()

    def start(self) -> None:
        """Starts the background audio processing thread."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, name="DuckifyAudioEngine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stops the engine and restores all active sessions to their baseline volumes."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def get_snapshot(self) -> List[AppAudioState]:
        """Returns a thread-safe ordered list of AppAudioState objects for the GUI."""
        with self._lock:
            cfg = self.config_manager.config
            ordered_states: List[AppAudioState] = []

            for raw_name in cfg.priority_order:
                app_name = normalize_app_name(raw_name)
                state = self._apps.get(app_name)
                if state:
                    if state.is_active or cfg.show_inactive_apps:
                        ordered_states.append(AppAudioState(**vars(state)))
                elif cfg.show_inactive_apps:
                    ordered_states.append(
                        AppAudioState(
                            app_name=app_name,
                            is_active=False,
                            status_label="Offline",
                        )
                    )

            return ordered_states

    def _run_loop(self) -> None:
        """Main worker loop running on a dedicated COM-initialized thread."""
        comtypes.CoInitialize()
        try:
            last_discovery = 0.0
            last_monitor_check = 0.0
            cached_sessions: Dict[str, list] = {}

            while self._running:
                now = time.monotonic()

                if (now - last_discovery) >= self.DISCOVERY_INTERVAL_SEC:
                    cached_sessions = self._discover_sessions()
                    last_discovery = now

                if (now - last_monitor_check) >= self.MONITOR_POLL_INTERVAL_SEC:
                    self._process_monitor_switching()
                    last_monitor_check = now

                self._tick_audio_envelope(cached_sessions, now)

                time.sleep(self.TICK_INTERVAL_SEC)
        finally:
            self._restore_all_sessions()
            comtypes.CoUninitialize()

    def _discover_sessions(self) -> Dict[str, list]:
        """
        Enumerates all active Windows audio sessions, groups them by normalized
        executable name (merging e.g. `steamwebhelper.exe` into `steam.exe`),
        and registers newly discovered apps at the bottom of the priority list.
        """
        grouped: Dict[str, list] = {}

        try:
            sessions = AudioUtilities.GetAllSessions()
        except Exception:
            return grouped

        for session in sessions:
            try:
                if session.Process is not None:
                    if session.Process.pid == self._own_pid:
                        continue
                    app_name = normalize_app_name(session.Process.name())
                else:
                    ctl2 = session._ctl.QueryInterface(
                        comtypes.GUID("{bfb7ff88-7239-4fc9-8fa2-07c950be9c6d}")
                    )
                    if ctl2.IsSystemSoundsSession() == 0:
                        app_name = SYSTEM_SOUNDS_NAME
                    else:
                        continue

                grouped.setdefault(app_name, []).append(session)
            except Exception:
                continue

        with self._lock:
            for state in self._apps.values():
                state.is_active = False

            for app_name, app_sessions in grouped.items():
                self.config_manager.ensure_app_registered(app_name)

                if app_name not in self._apps:
                    initial_vol = self._read_session_volume(app_sessions[0])
                    self._apps[app_name] = AppAudioState(
                        app_name=app_name,
                        is_active=True,
                        baseline_volume=initial_vol,
                    )
                else:
                    self._apps[app_name].is_active = True

        return grouped

    def _tick_audio_envelope(self, grouped_sessions: Dict[str, list], now: float) -> None:
        """Evaluates priority ducking + Focus Mode and updates session volumes smoothly."""
        cfg = self.config_manager.config
        raw_fg = get_foreground_app_name() if cfg.focus_mode_enabled else None
        foreground_app = normalize_app_name(raw_fg) if raw_fg else None

        with self._lock:
            for app_name, sessions in grouped_sessions.items():
                state = self._apps.get(app_name)
                if not state:
                    continue

                peak = 0.0
                for session in sessions:
                    try:
                        meter = session._ctl.QueryInterface(IAudioMeterInformation)
                        peak = max(peak, float(meter.GetPeakValue()))
                    except Exception:
                        pass
                state.peak_level = peak

            if cfg.focus_mode_enabled:
                self._evaluate_focus_mode(grouped_sessions, foreground_app, now)
            else:
                self._evaluate_priority_ducking(grouped_sessions)

            for app_name, sessions in grouped_sessions.items():
                state = self._apps.get(app_name)
                if not state:
                    continue

                if (
                    not state.is_muted
                    and abs(state.current_multiplier - 1.0) < 0.01
                    and abs(state.target_multiplier - 1.0) < 0.01
                ):
                    actual_vol = self._read_session_volume(sessions[0])
                    if abs(actual_vol - state.baseline_volume) > 0.02:
                        state.baseline_volume = actual_vol

                if cfg.focus_mode_enabled:
                    ramp_ms = max(1, cfg.focus_fade_ms)
                elif state.target_multiplier < state.current_multiplier:
                    ramp_ms = max(1, cfg.duck_time_ms)
                else:
                    ramp_ms = max(1, cfg.release_time_ms)

                max_step = (self.TICK_INTERVAL_SEC * 1000.0) / ramp_ms
                delta = state.target_multiplier - state.current_multiplier

                if abs(delta) <= max_step:
                    state.current_multiplier = state.target_multiplier
                elif delta > 0:
                    state.current_multiplier += max_step
                else:
                    state.current_multiplier -= max_step

                desired_volume = max(0.0, min(1.0, state.baseline_volume * state.current_multiplier))
                should_mute = state.is_muted and state.current_multiplier <= 0.01

                for session in sessions:
                    try:
                        vol_ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
                        if bool(vol_ctl.GetMute()) != should_mute:
                            vol_ctl.SetMute(should_mute, None)
                        if abs(float(vol_ctl.GetMasterVolume()) - desired_volume) > 0.005:
                            vol_ctl.SetMasterVolume(desired_volume, None)
                    except Exception:
                        pass

    def _evaluate_priority_ducking(self, grouped_sessions: Dict[str, list]) -> None:
        """
        Walks `priority_order` from top (index 0) to bottom.
        - Index 0 can never be ducked.
        - Whenever an app's peak exceeds `duck_sensitivity`, every app below it
          in the list ducks down to `ducked_volume`.
        """
        cfg = self.config_manager.config
        higher_app_active = False

        for index, raw_name in enumerate(cfg.priority_order):
            app_name = normalize_app_name(raw_name)
            state = self._apps.get(app_name)
            if not state or not state.is_active or app_name not in grouped_sessions:
                continue

            state.focus_peek_until = 0.0
            state.focus_peek_cooldown_until = 0.0
            state.is_muted = False
            state.prev_peak_level = state.peak_level

            if index == 0:
                state.target_multiplier = 1.0
                state.is_being_ducked = False
            elif higher_app_active:
                state.target_multiplier = cfg.ducked_volume
                state.is_being_ducked = True
            else:
                state.target_multiplier = 1.0
                state.is_being_ducked = False

            if state.peak_level >= cfg.duck_sensitivity:
                state.is_triggering_duck = True
                higher_app_active = True
            else:
                state.is_triggering_duck = False

            if index == 0:
                state.status_label = (
                    "Top Priority (Immune)"
                    if not state.is_triggering_duck
                    else "Top Priority (Triggering)"
                )
            elif state.is_being_ducked:
                state.status_label = f"Ducked ({int(cfg.ducked_volume * 100)}%)"
            elif state.is_triggering_duck:
                state.status_label = "Triggering Duck"
            else:
                state.status_label = "Normal"

    def _evaluate_focus_mode(
        self,
        grouped_sessions: Dict[str, list],
        foreground_app: Optional[str],
        now: float,
    ) -> None:
        """
        Implements Focus Mode:
        - Focused foreground app and Focus Exempt apps play at 100% baseline.
        - `System Sounds` (Windows notification chimes) can peek for `focus_peek_duration_sec`
          on a clear chime spike, then return to muted after a cooldown.
        - Other unfocused, non-exempt apps stay muted rather than unmuting themselves
          on background meter noise.
        """
        cfg = self.config_manager.config
        exempt_set = {normalize_app_name(name) for name in cfg.focus_exempt_apps}
        peek_threshold = max(0.05, cfg.duck_sensitivity)
        cooldown_sec = 2.5

        for app_name in grouped_sessions:
            state = self._apps.get(app_name)
            if not state or not state.is_active:
                continue

            state.is_triggering_duck = False
            state.is_being_ducked = False

            is_focused = foreground_app is not None and app_name.lower() == foreground_app.lower()
            is_exempt = app_name in exempt_set
            is_system_sounds = app_name == SYSTEM_SOUNDS_NAME

            if is_focused or is_exempt:
                state.is_muted = False
                state.target_multiplier = 1.0
                state.focus_peek_until = 0.0
                state.focus_peek_cooldown_until = 0.0
                state.prev_peak_level = state.peak_level
                state.status_label = "Focused" if is_focused else "Focus Exempt"
                continue

            if is_system_sounds:
                if state.focus_peek_until > 0.0 and now >= state.focus_peek_until:
                    state.focus_peek_until = 0.0
                    state.focus_peek_cooldown_until = now + cooldown_sec

                rising_chime = (
                    state.peak_level >= peek_threshold
                    and (state.peak_level - state.prev_peak_level) >= 0.02
                )
                if (
                    rising_chime
                    and state.focus_peek_until == 0.0
                    and now >= state.focus_peek_cooldown_until
                ):
                    state.focus_peek_until = now + cfg.focus_peek_duration_sec

                if now < state.focus_peek_until:
                    state.is_muted = False
                    state.target_multiplier = 1.0
                    remaining = max(0.0, state.focus_peek_until - now)
                    state.status_label = f"Windows Notification Peek ({remaining:.1f}s)"
                else:
                    state.is_muted = True
                    state.target_multiplier = 0.0
                    state.status_label = "Muted (System Sounds)"

                state.prev_peak_level = state.peak_level
                continue

            state.focus_peek_until = 0.0
            state.focus_peek_cooldown_until = 0.0
            state.is_muted = True
            state.target_multiplier = 0.0
            state.prev_peak_level = state.peak_level
            state.status_label = "Muted (Unfocused)"

    def _process_monitor_switching(self) -> None:
        """
        Routes only the active application on a mapped monitor without modifying
        the system-wide default playback device.
        """
        cfg = self.config_manager.config
        if not cfg.monitor_switching_enabled or not cfg.monitor_audio_map:
            return

        raw_placements = get_app_monitor_placements()
        placements = {
            normalize_app_name(exe): mon_dev for exe, mon_dev in raw_placements.items()
        }
        raw_fg = get_foreground_app_name()
        foreground_app = normalize_app_name(raw_fg) if raw_fg else None

        if foreground_app and foreground_app in placements:
            monitor_dev = placements[foreground_app]
            target_audio_id = cfg.monitor_audio_map.get(monitor_dev)
            if target_audio_id:
                self.router.switch_app_output(foreground_app, target_audio_id)

    def _restore_all_sessions(self) -> None:
        """Restores all active sessions to their original baseline volume on exit."""
        try:
            sessions = AudioUtilities.GetAllSessions()
            with self._lock:
                for session in sessions:
                    try:
                        app_name = (
                            normalize_app_name(session.Process.name())
                            if session.Process
                            else SYSTEM_SOUNDS_NAME
                        )
                        state = self._apps.get(app_name)
                        if state:
                            vol_ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
                            vol_ctl.SetMute(False, None)
                            vol_ctl.SetMasterVolume(state.baseline_volume, None)
                    except Exception:
                        continue
        except Exception:
            pass

    @staticmethod
    def _read_session_volume(session) -> float:
        """Safely reads the current master volume scalar (0.0 to 1.0) of a WASAPI session."""
        try:
            vol_ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
            return float(vol_ctl.GetMasterVolume())
        except Exception:
            return 1.0