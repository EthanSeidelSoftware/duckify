"""
audio_engine.py
---------------
Real-time Windows Core Audio (WASAPI) engine for Duckify.

Responsibilities:
- Discovers all active application audio streams, groups helper processes (e.g.
  `steamwebhelper.exe` under `steam.exe`), and registers new apps across active
  render endpoints.
- Tracks each app's un-ducked baseline volume so user slider changes are respected.
- Evaluates top-down priority rules against live peak meter values.
- Smoothly ramps volume down (Duck Time), holds for the configured fade-back delay,
  then ramps back up (Release Time).
- Implements Focus Mode: mutes unfocused non-exempt apps, and allows `System Sounds`
  notification chimes to peek on a clear rising spike.
- Coordinates per-app audio output routing when a window moves to a mapped monitor
  without modifying the system-wide default playback device.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import comtypes
from pycaw.pycaw import (
    AudioSession,
    AudioUtilities,
    EDataFlow,
    IAudioMeterInformation,
    IAudioSessionControl2,
    ISimpleAudioVolume,
)

from audio_router import AudioRouter, AudioRoutingError
from config_manager import ConfigManager, normalize_app_name
from process_loopback import ProcessLoopbackMeter
from window_monitor import get_app_monitor_placements, get_foreground_app_name


SYSTEM_SOUNDS_NAME = "System Sounds"
DEVICE_STATE_ACTIVE = 0x00000001
AUDIO_SESSION_STATE_ACTIVE = 1
logger = logging.getLogger(__name__)


@dataclass
class EndpointAudioSession:
    """A Windows audio session associated with its render endpoint."""

    session: object
    endpoint_id: str
    endpoint_name: str
    is_default_endpoint: bool = False

    def __getattr__(self, name: str):
        return getattr(self.session, name)


@dataclass
class AudioStreamState:
    """Meter and ignore state for one Windows audio session."""

    stream_id: str
    label: str
    peak_level: float = 0.0
    is_ignored: bool = False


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
    duck_release_until: float = 0.0        # Time when a delayed release may begin
    focus_peek_until: float = 0.0         # Timestamp until which notification audio fades in
    focus_peek_cooldown_until: float = 0.0
    status_label: str = "Active"          # Human-readable status for the UI
    streams: List[AudioStreamState] = field(default_factory=list)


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
        self._session_original_volumes: Dict[str, float] = {}
        self._session_last_applied_volumes: Dict[str, float] = {}
        self._session_original_mutes: Dict[str, bool] = {}
        self._managed_session_ids: set[str] = set()
        self._pending_app_volumes: Dict[str, float] = {}
        self._process_loopback_meters: Dict[int, ProcessLoopbackMeter] = {}
        self._monitor_switching_was_enabled = False
        self._monitor_switching_error: Optional[str] = None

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
                        state_copy = AppAudioState(**vars(state))
                        state_copy.streams = [
                            AudioStreamState(**vars(stream)) for stream in state.streams
                        ]
                        ordered_states.append(state_copy)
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
        cached_sessions: Dict[str, list] = {}
        try:
            last_discovery = 0.0
            last_monitor_check = 0.0

            while self._running:
                now = time.monotonic()

                if (now - last_discovery) >= self.DISCOVERY_INTERVAL_SEC:
                    cached_sessions = self._discover_sessions()
                    last_discovery = now

                if (now - last_monitor_check) >= self.MONITOR_POLL_INTERVAL_SEC:
                    self._process_monitor_switching(cached_sessions)
                    last_monitor_check = now

                self._tick_audio_envelope(cached_sessions, now)

                time.sleep(self.TICK_INTERVAL_SEC)
        finally:
            try:
                self.router.restore_app_outputs(
                    self._active_audio_processes(cached_sessions)
                )
            except AudioRoutingError:
                logger.exception("Could not restore original per-app audio routes")
            self._restore_all_sessions()
            self._stop_process_loopback_meters()
            comtypes.CoUninitialize()

    def _discover_sessions(self) -> Dict[str, list]:
        """
        Enumerates all active Windows audio sessions, groups them by normalized
        executable name (merging e.g. `steamwebhelper.exe` into `steam.exe`),
        and registers newly discovered apps at the bottom of the priority list.
        """
        grouped: Dict[str, list] = {}

        try:
            sessions = self._get_all_device_sessions()
        except Exception:
            return grouped

        for session in sessions:
            try:
                if session.State != AUDIO_SESSION_STATE_ACTIVE:
                    continue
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

        self._sync_discord_loopback_meters(grouped)

        with self._lock:
            for state in self._apps.values():
                state.is_active = False

            for app_name, app_sessions in grouped.items():
                self.config_manager.ensure_app_registered(app_name)
                first_runtime_id = self._runtime_session_id(app_sessions[0])
                is_new_app_session = first_runtime_id not in self._session_original_volumes

                for session, _stream_id, runtime_id, _label, _legacy_id in self._stream_identities(app_sessions):
                    if runtime_id not in self._session_original_volumes:
                        initial_volume = self._read_session_volume(session)
                        self._session_original_volumes[runtime_id] = initial_volume
                        self._session_last_applied_volumes[runtime_id] = initial_volume
                        self._session_original_mutes[runtime_id] = self._read_session_mute(session)

                if app_name not in self._apps:
                    initial_vol = self._read_session_volume(app_sessions[0])
                    self._apps[app_name] = AppAudioState(
                        app_name=app_name,
                        is_active=True,
                        baseline_volume=initial_vol,
                    )
                else:
                    state = self._apps[app_name]
                    if is_new_app_session:
                        state.baseline_volume = self._read_session_volume(app_sessions[0])
                    state.is_active = True

        return grouped

    def set_app_volume(self, app_name: str, volume: float) -> None:
        """Sets the app's un-ducked volume baseline from the UI."""
        canonical = normalize_app_name(app_name)
        ratio = max(0.0, min(1.0, float(volume)))
        with self._lock:
            state = self._apps.get(canonical)
            if state:
                state.baseline_volume = ratio
                self._pending_app_volumes[canonical] = ratio

    def _sync_discord_loopback_meters(self, grouped_sessions: Dict[str, list]) -> None:
        discord_sessions = next(
            (
                sessions
                for app_name, sessions in grouped_sessions.items()
                if app_name.lower() == "discord.exe"
            ),
            [],
        )
        desired_process_ids = set()
        for session in discord_sessions:
            try:
                process_id = int(session.ProcessId)
                if process_id > 0:
                    desired_process_ids.add(process_id)
            except Exception:
                continue

        for process_id in desired_process_ids:
            if process_id not in self._process_loopback_meters:
                meter = ProcessLoopbackMeter(process_id)
                self._process_loopback_meters[process_id] = meter
                meter.start()

        for process_id in list(self._process_loopback_meters):
            if process_id not in desired_process_ids:
                self._process_loopback_meters.pop(process_id).stop()

    def _stop_process_loopback_meters(self) -> None:
        meters = list(self._process_loopback_meters.values())
        self._process_loopback_meters.clear()
        for meter in meters:
            meter.stop()

    @staticmethod
    def _get_all_device_sessions() -> List[EndpointAudioSession]:
        """Enumerates sessions from every active Windows render endpoint."""
        device_enumerator = AudioUtilities.GetDeviceEnumerator()
        endpoints = device_enumerator.EnumAudioEndpoints(
            EDataFlow.eRender.value,
            DEVICE_STATE_ACTIVE,
        )
        sessions: List[EndpointAudioSession] = []
        try:
            default_endpoint_id = str(AudioUtilities.GetSpeakers().id)
        except Exception:
            default_endpoint_id = ""

        for index in range(endpoints.GetCount()):
            try:
                endpoint = AudioUtilities.CreateDevice(endpoints.Item(index))
                endpoint_id = str(endpoint.id)
                endpoint_name = str(endpoint.FriendlyName or endpoint_id)
                session_enumerator = endpoint.AudioSessionManager.GetSessionEnumerator()

                for session_index in range(session_enumerator.GetCount()):
                    try:
                        control = session_enumerator.GetSession(session_index)
                        if control is None:
                            continue
                        control2 = control.QueryInterface(IAudioSessionControl2)
                        sessions.append(
                            EndpointAudioSession(
                                session=AudioSession(control2),
                                endpoint_id=endpoint_id,
                                endpoint_name=endpoint_name,
                                is_default_endpoint=endpoint_id == default_endpoint_id,
                            )
                        )
                    except Exception:
                        continue
            except Exception:
                continue

        return sessions

    def _tick_audio_envelope(self, grouped_sessions: Dict[str, list], now: float) -> None:
        """Evaluates priority ducking + Focus Mode and updates session volumes smoothly."""
        cfg = self.config_manager.config
        raw_fg = get_foreground_app_name() if cfg.focus_mode_enabled else None
        foreground_app = normalize_app_name(raw_fg) if raw_fg else None
        ignored_streams = set(cfg.ignored_audio_streams)

        with self._lock:
            managed_sessions: Dict[str, list] = {}
            discord_meter_status: Dict[str, str] = {}
            for app_name, sessions in grouped_sessions.items():
                state = self._apps.get(app_name)
                if not state:
                    continue

                peak = 0.0
                state.streams = []
                included_sessions = []
                for session, stream_id, runtime_id, label, legacy_id in self._stream_identities(sessions):
                    is_ignored = stream_id in ignored_streams or legacy_id in ignored_streams
                    if is_ignored:
                        self._restore_ignored_session(session, runtime_id)
                        state.streams.append(
                            AudioStreamState(stream_id, label, is_ignored=True)
                        )
                        continue

                    included_sessions.append(session)
                    stream_peak = 0.0
                    if app_name.lower() == "discord.exe":
                        try:
                            process_id = int(session.ProcessId)
                        except Exception:
                            discord_meter_status[app_name] = "Process Meter Unavailable"
                        else:
                            process_meter = self._process_loopback_meters.get(process_id)
                            if process_meter and process_meter.ready:
                                stream_peak = process_meter.peak_level
                            elif process_meter and process_meter.error:
                                discord_meter_status[app_name] = "Process Meter Unavailable"
                            else:
                                discord_meter_status[app_name] = "Process Meter Starting"
                    else:
                        try:
                            meter = session._ctl.QueryInterface(IAudioMeterInformation)
                            stream_peak = max(0.0, float(meter.GetPeakValue()))
                        except Exception:
                            pass
                    peak = max(peak, stream_peak)
                    state.streams.append(
                        AudioStreamState(stream_id, label, stream_peak)
                    )

                if included_sessions:
                    managed_sessions[app_name] = included_sessions
                else:
                    state.target_multiplier = 1.0
                    state.current_multiplier = 1.0
                    state.is_muted = False
                    state.is_triggering_duck = False
                    state.is_being_ducked = False
                    state.duck_release_until = 0.0
                    state.status_label = "All Streams Ignored"
                state.peak_level = peak

            if cfg.focus_mode_enabled:
                for state in self._apps.values():
                    state.duck_release_until = 0.0
                self._evaluate_focus_mode(managed_sessions, foreground_app, now)
            else:
                self._evaluate_priority_ducking(managed_sessions, now)

            for app_name, status in discord_meter_status.items():
                state = self._apps.get(app_name)
                if state:
                    state.status_label = status

            for app_name, sessions in managed_sessions.items():
                state = self._apps.get(app_name)
                if not state:
                    continue

                pending_volume = self._pending_app_volumes.pop(app_name, None)
                session_controls = {}
                external_volume = pending_volume
                for session in sessions:
                    try:
                        runtime_id = self._runtime_session_id(session)
                        vol_ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
                        actual_volume = float(vol_ctl.GetMasterVolume())
                        session_controls[runtime_id] = vol_ctl
                        last_applied = self._session_last_applied_volumes.get(runtime_id)
                        if (
                            external_volume is None
                            and last_applied is not None
                            and abs(actual_volume - last_applied) > 0.02
                        ):
                            external_volume = actual_volume
                    except Exception:
                        continue

                if external_volume is not None:
                    state.baseline_volume = external_volume
                    for session in sessions:
                        runtime_id = self._runtime_session_id(session)
                        self._session_original_volumes[runtime_id] = external_volume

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

                should_mute = state.is_muted and state.current_multiplier <= 0.01

                for session in sessions:
                    try:
                        runtime_id = self._runtime_session_id(session)
                        vol_ctl = session_controls.get(runtime_id)
                        if vol_ctl is None:
                            continue
                        session_baseline = self._session_original_volumes.get(
                            runtime_id,
                            state.baseline_volume,
                        )
                        desired_volume = max(
                            0.0,
                            min(1.0, session_baseline * state.current_multiplier),
                        )
                        self._managed_session_ids.add(runtime_id)
                        if bool(vol_ctl.GetMute()) != should_mute:
                            vol_ctl.SetMute(should_mute, None)
                        if abs(float(vol_ctl.GetMasterVolume()) - desired_volume) > 0.005:
                            vol_ctl.SetMasterVolume(desired_volume, None)
                        self._session_last_applied_volumes[runtime_id] = desired_volume
                    except Exception:
                        pass

    def _evaluate_priority_ducking(
        self, grouped_sessions: Dict[str, list], now: float
    ) -> None:
        """
        Walks `priority_order` from top (index 0) to bottom.
        - Index 0 can never be ducked.
        - Whenever an app's peak exceeds `duck_sensitivity`, every app below it
          in the list ducks down to `ducked_volume`.
        """
        cfg = self.config_manager.config
        higher_app_active = False

        for app_name, state in self._apps.items():
            if not state.is_active or app_name not in grouped_sessions:
                state.is_being_ducked = False
                state.duck_release_until = 0.0

        for index, raw_name in enumerate(cfg.priority_order):
            app_name = normalize_app_name(raw_name)
            state = self._apps.get(app_name)
            if not state or not state.is_active or app_name not in grouped_sessions:
                continue

            state.focus_peek_until = 0.0
            state.focus_peek_cooldown_until = 0.0
            state.is_muted = False
            state.prev_peak_level = state.peak_level
            was_being_ducked = state.is_being_ducked
            release_delayed = False

            if index == 0:
                state.target_multiplier = 1.0
                state.is_being_ducked = False
                state.duck_release_until = 0.0
            elif higher_app_active:
                state.target_multiplier = cfg.ducked_volume
                state.is_being_ducked = True
                state.duck_release_until = 0.0
            else:
                state.is_being_ducked = False
                if was_being_ducked:
                    state.duck_release_until = (
                        now + max(0, cfg.duck_release_delay_ms) / 1000.0
                    )

                release_delayed = now < state.duck_release_until
                if release_delayed:
                    state.target_multiplier = cfg.ducked_volume
                else:
                    state.target_multiplier = 1.0
                    state.duck_release_until = 0.0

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
            elif release_delayed:
                state.status_label = f"Release Delay ({int(cfg.ducked_volume * 100)}%)"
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

    def _process_monitor_switching(self, grouped_sessions: Dict[str, list]) -> None:
        """Routes active app processes according to their representative window monitor."""
        cfg = self.config_manager.config
        if not cfg.monitor_switching_enabled or not cfg.monitor_audio_map:
            if self._monitor_switching_was_enabled:
                try:
                    self.router.restore_app_outputs(
                        self._active_audio_processes(grouped_sessions)
                    )
                    self._monitor_switching_was_enabled = False
                    self._monitor_switching_error = None
                except AudioRoutingError as exc:
                    if self._monitor_switching_error != str(exc):
                        logger.exception("Could not restore original per-app audio routes")
                    self._monitor_switching_error = str(exc)
            return

        raw_placements = get_app_monitor_placements()
        placements = {
            normalize_app_name(app_name).lower(): monitor
            for app_name, monitor in raw_placements.items()
        }

        for raw_app_name, sessions in grouped_sessions.items():
            app_name = normalize_app_name(raw_app_name).lower()
            monitor_device = placements.get(app_name)
            if not monitor_device:
                continue

            target_device_id = cfg.monitor_audio_map.get(monitor_device)
            for process_name, process_ids in self._active_audio_processes(
                {app_name: sessions}
            ).items():
                for process_id in process_ids:
                    try:
                        self._monitor_switching_was_enabled = True
                        self.router.switch_app_output(
                            process_name, process_id, target_device_id
                        )
                        self._monitor_switching_error = None
                    except AudioRoutingError as exc:
                        if self._monitor_switching_error != str(exc):
                            logger.exception(
                                "Could not route %s (PID %s) to the audio device for %s",
                                process_name,
                                process_id,
                                monitor_device,
                            )
                        self._monitor_switching_error = str(exc)

    @staticmethod
    def _active_audio_processes(grouped_sessions: Dict[str, list]) -> Dict[str, set[int]]:
        """Returns active process IDs grouped by executable name."""
        active_processes: Dict[str, set[int]] = {}
        for sessions in grouped_sessions.values():
            for session in sessions:
                try:
                    process = session.Process
                    if process is None:
                        continue
                    process_id = int(session.ProcessId)
                    process_name = str(process.name()).casefold()
                    if process_id > 0 and process_name:
                        active_processes.setdefault(process_name, set()).add(process_id)
                except Exception:
                    continue
        return active_processes

    def _restore_all_sessions(self) -> None:
        """Restores all active sessions to their original baseline volume on exit."""
        try:
            sessions = self._get_all_device_sessions()
            with self._lock:
                for session in sessions:
                    try:
                        runtime_id = self._runtime_session_id(session)
                        if runtime_id not in self._managed_session_ids:
                            continue
                        app_name = (
                            normalize_app_name(session.Process.name())
                            if session.Process
                            else SYSTEM_SOUNDS_NAME
                        )
                        state = self._apps.get(app_name)
                        vol_ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
                        vol_ctl.SetMute(self._session_original_mutes.get(runtime_id, False), None)
                        baseline = self._session_original_volumes.get(
                            runtime_id,
                            state.baseline_volume if state else 1.0,
                        )
                        vol_ctl.SetMasterVolume(baseline, None)
                    except Exception:
                        continue
        except Exception:
            pass

    @staticmethod
    def _runtime_session_id(session) -> str:
        """Returns an identifier unique to the current Windows session instance."""
        endpoint_id = getattr(session, "endpoint_id", "")
        try:
            session_id = str(session.InstanceIdentifier or session.Identifier)
        except Exception:
            session_id = str(session.Identifier)
        return f"{endpoint_id}|{session_id}"

    @staticmethod
    def _stream_identities(sessions: list) -> list:
        """Builds persistent stream IDs, falling back to instance IDs when ambiguous."""
        records = []
        counts: Dict[str, int] = {}
        legacy_counts: Dict[str, int] = {}
        for session in sessions:
            try:
                identifier = str(session.Identifier or "")
            except Exception:
                identifier = ""
            try:
                instance_id = str(session.InstanceIdentifier or "")
            except Exception:
                instance_id = ""
            endpoint_id = getattr(session, "endpoint_id", "")
            is_default_endpoint = getattr(session, "is_default_endpoint", False)
            session_identity = identifier or instance_id
            base_id = f"{endpoint_id}|{session_identity}" if session_identity else ""
            counts[base_id] = counts.get(base_id, 0) + 1
            legacy_base_id = identifier or instance_id
            if is_default_endpoint:
                legacy_counts[legacy_base_id] = legacy_counts.get(legacy_base_id, 0) + 1
            records.append(
                (session, identifier, instance_id, base_id, endpoint_id, legacy_base_id, is_default_endpoint)
            )

        identities = []
        for index, (
            session,
            _identifier,
            instance_id,
            base_id,
            endpoint_id,
            legacy_base_id,
            is_default_endpoint,
        ) in enumerate(records, start=1):
            stream_id = base_id
            if counts[base_id] > 1:
                stream_id = f"{endpoint_id}|{instance_id}" if instance_id else f"{base_id}#{index}"
            if not stream_id:
                stream_id = f"{endpoint_id}|session#{index}" if endpoint_id else f"session#{index}"
            try:
                session_name = str(session.DisplayName or "").strip()
            except Exception:
                session_name = ""
            if not session_name:
                try:
                    pid = session.ProcessId
                except Exception:
                    pid = "?"
                session_name = f"Stream {index} (PID {pid})"
            endpoint_name = getattr(session, "endpoint_name", "")
            label = f"{endpoint_name} - {session_name}" if endpoint_name else session_name
            runtime_id = f"{endpoint_id}|{instance_id or stream_id}"
            legacy_id = ""
            if is_default_endpoint:
                legacy_id = legacy_base_id
                if legacy_counts[legacy_base_id] > 1:
                    legacy_id = instance_id or f"{legacy_base_id}#{index}"
            identities.append((session, stream_id, runtime_id, label, legacy_id))
        return identities

    def _restore_ignored_session(self, session, runtime_id: str) -> None:
        """Restores a stream once when it changes from managed to ignored."""
        if runtime_id not in self._managed_session_ids:
            return
        try:
            vol_ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
            vol_ctl.SetMute(self._session_original_mutes.get(runtime_id, False), None)
            vol_ctl.SetMasterVolume(self._session_original_volumes.get(runtime_id, 1.0), None)
            self._managed_session_ids.discard(runtime_id)
        except Exception:
            pass

    @staticmethod
    def _read_session_mute(session) -> bool:
        """Safely reads the original mute state of a WASAPI session."""
        try:
            vol_ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
            return bool(vol_ctl.GetMute())
        except Exception:
            return False

    @staticmethod
    def _read_session_volume(session) -> float:
        """Safely reads the current master volume scalar (0.0 to 1.0) of a WASAPI session."""
        try:
            vol_ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
            return float(vol_ctl.GetMasterVolume())
        except Exception:
            return 1.0