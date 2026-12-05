
#window_monitor.py

# Windows win32 inspection helpers for tracking foreground application focus
# and mapping application windows to connected display monitors.


from __future__ import annotations

import ctypes
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

import psutil
import win32api
import win32con
import win32gui
import win32process


@dataclass
class MonitorInfo:
    """Metadata describing an attached Windows display monitor."""

    device_name: str     # e.g., "\\\\.\\DISPLAY1"
    friendly_name: str   # e.g., "Display 1 (1920x1080) [Primary]"
    is_primary: bool
    bounds: tuple[int, int, int, int]


def get_connected_monitors() -> List[MonitorInfo]:
    """Enumerates all active display monitors attached to the desktop."""
    monitors: List[MonitorInfo] = []
    raw_monitors = win32api.EnumDisplayMonitors(None, None)

    for index, (hmon, _hdc, rect) in enumerate(raw_monitors, start=1):
        info = win32api.GetMonitorInfo(hmon)
        device_name = info.get("Device", f"\\\\.\\DISPLAY{index}")
        is_primary = bool(info.get("Flags", 0) & win32con.MONITORINFOF_PRIMARY)
        width = rect[2] - rect[0]
        height = rect[3] - rect[1]
        primary_tag = " [Primary]" if is_primary else ""
        friendly = f"Display {index} ({width}x{height}){primary_tag} — {device_name}"

        monitors.append(
            MonitorInfo(
                device_name=device_name,
                friendly_name=friendly,
                is_primary=is_primary,
                bounds=rect,
            )
        )

    return monitors


def resolve_process_name_from_hwnd(hwnd: int) -> Optional[str]:
    """
    Resolves the executable name (e.g. 'Discord.exe') owning `hwnd`.
    Handles UWP container windows (ApplicationFrameHost.exe) by inspecting
    child window PIDs so modern Windows apps resolve accurately.
    """
    if not hwnd or not win32gui.IsWindow(hwnd):
        return None

    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if not pid:
            return None

        proc_name = psutil.Process(pid).name()

        # UWP apps host their UI inside ApplicationFrameHost.exe; look for the inner process
        if proc_name.lower() == "applicationframehost.exe":
            inner_pids: List[int] = []

            def _enum_child(child_hwnd: int, _param: object) -> bool:
                _, child_pid = win32process.GetWindowThreadProcessId(child_hwnd)
                if child_pid and child_pid != pid:
                    inner_pids.append(child_pid)
                return True

            win32gui.EnumChildWindows(hwnd, _enum_child, None)
            for child_pid in inner_pids:
                try:
                    return psutil.Process(child_pid).name()
                except psutil.Error:
                    continue

        return proc_name
    except (psutil.Error, OSError):
        return None


def get_foreground_app_name() -> Optional[str]:
    """Returns the executable name of the currently focused foreground window."""
    hwnd = win32gui.GetForegroundWindow()
    return resolve_process_name_from_hwnd(hwnd)


def get_app_monitor_placements() -> Dict[str, str]:
    """Maps each app to its foreground window's monitor, or largest visible window."""
    foreground_hwnd = win32gui.GetForegroundWindow()
    candidates: Dict[str, Tuple[Tuple[bool, int], str]] = {}
    seen_hwnds: Set[int] = set()

    def _enum_window(hwnd: int, _param: object) -> bool:
        if hwnd in seen_hwnds or not win32gui.IsWindowVisible(hwnd):
            return True
        seen_hwnds.add(hwnd)

        # Skip tool windows or zero-size helper windows
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & win32con.WS_EX_TOOLWINDOW:
            return True

        try:
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if (right - left) < 120 or (bottom - top) < 80:
                return True

            app_name = resolve_process_name_from_hwnd(hwnd)
            if not app_name:
                return True

            hmon = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
            mon_info = win32api.GetMonitorInfo(hmon)
            device_name = mon_info.get("Device")
            if device_name:
                score = (hwnd == foreground_hwnd, (right - left) * (bottom - top))
                if app_name not in candidates or score > candidates[app_name][0]:
                    candidates[app_name] = (score, device_name)
        except Exception:
            pass

        return True

    win32gui.EnumWindows(_enum_window, None)
    return {app_name: monitor for app_name, (_score, monitor) in candidates.items()}