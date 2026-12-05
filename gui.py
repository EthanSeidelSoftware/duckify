# Duckify GUI and system tray - Everything the user interacts with
# The visual style was vibe-coded with GitHub Copilot, but the internal logic was...
# Largely written by a kind girl at 12 AM.

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import queue
import subprocess
import sys
import time
from tkinter import Canvas, messagebox
from typing import Dict, List, Optional, Tuple
import winreg

import customtkinter as ctk
import pystray
from PIL import Image
import psutil
import win32api
import win32con
import win32event
import win32gui
import win32ui

from audio_engine import AppAudioState, DuckifyEngine
from audio_router import AudioOutputDevice, AudioRouter
from config_manager import ConfigManager, normalize_app_name
from window_monitor import MonitorInfo, get_connected_monitors

is_legacy_windows = sys.platform == "win32" and sys.getwindowsversion()[:2] < (10, 0)

if is_legacy_windows:
    messagebox.showwarning(
        title="Woah, old timer!",
        message="The operating system (Windows 7 or 8/8.1) your computer is running may not be fully supported, or may stop working in the future.")

def _find_executable_path(app_name: str) -> Optional[str]:
    # Finds a full path on disk for `app_name` using running processes or PATH.
    canonical = normalize_app_name(app_name)
    if not canonical or canonical.lower() == "system sounds":
        return None

    target_lower = canonical.lower()
    try:
        for proc in psutil.process_iter(["name", "exe"]):
            proc_norm = normalize_app_name(proc.info.get("name") or "").lower()
            if proc_norm == target_lower:
                exe_path = proc.info.get("exe")
                if exe_path and os.path.isfile(exe_path):
                    return exe_path
    except Exception:
        pass

    for path_dir in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(path_dir.strip('"'), canonical)
        if os.path.isfile(candidate):
            return candidate

    return None


def _get_friendly_app_name(app_name: str, exe_path: Optional[str]) -> str:
    
    # Returns a user friendly name for the app name from windows version resources
    # (`FileDescription`), if the friendly name returns all lowercase,
    # it will capitalize the first letter of the friendly name.
    
    canonical = normalize_app_name(app_name)
    if canonical.lower() == "system sounds":
        return "System Sounds"

    friendly: Optional[str] = None

    if exe_path and os.path.isfile(exe_path):
        try:
            size = win32api.GetFileVersionInfoSize(exe_path)
            if size:
                translations = win32api.GetFileVersionInfo(exe_path, "\\VarFileInfo\\Translation")
                if translations:
                    lang, codepage = translations[0]
                    sub_block = f"\\StringFileInfo\\{lang:04x}{codepage:04x}\\FileDescription"
                    desc = win32api.GetFileVersionInfo(exe_path, sub_block)
                    if desc and str(desc).strip():
                        friendly = str(desc).strip()
        except Exception:
            pass

    if not friendly:
        stem = os.path.splitext(canonical)[0]
        friendly = stem if stem else canonical

    if friendly and friendly.islower():
        friendly = friendly[0].upper() + friendly[1:]

    return friendly


def _extract_app_icon_image(exe_path: Optional[str], size: int = 24) -> Optional[ctk.CTkImage]:
    # Extracts the primary icon from the executable path using Win32 APIs and converts it
    # into a customtkinter image of dimensions `(size, size)`. Returns None if unavailable.
    # This shit does not work, and I can't be bothered to fix it for first beta. 
    # So, fuck it, music icons. Be happy with that.

    if not exe_path or not os.path.isfile(exe_path):
        return None

    large_icons: List[int] = []
    small_icons: List[int] = []

    try:
        large_icons, small_icons = win32gui.ExtractIconEx(exe_path, 0, 1)
        hicon = large_icons[0] if large_icons else (small_icons[0] if small_icons else 0)
        if not hicon:
            return None

        hdc_screen = win32gui.GetDC(0)
        hdc_mem = win32ui.CreateDCFromHandle(hdc_screen)
        hbmp = win32ui.CreateBitmap()
        hbmp.CreateCompatibleBitmap(hdc_mem, size, size)
        hdc_compat = hdc_mem.CreateCompatibleDC()
        old_bmp = hdc_compat.SelectObject(hbmp)

        brush = win32gui.CreateSolidBrush(win32api.RGB(43, 43, 43))
        rect = (0, 0, size, size)
        win32gui.FillRect(hdc_compat.GetSafeHdc(), rect, brush)
        win32gui.DeleteObject(brush)

        user32 = ctypes.windll.user32
        user32.DrawIconEx.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HICON,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
            wintypes.HBRUSH,
            wintypes.UINT,
        ]
        user32.DrawIconEx.restype = wintypes.BOOL
        user32.DrawIconEx(
            hdc_compat.GetSafeHdc(),
            0,
            0,
            hicon,
            size,
            size,
            0,
            None,
            win32con.DI_NORMAL,
        )

        bmp_info = hbmp.GetInfo()
        bmp_bytes = hbmp.GetBitmapBits(True)
        pil_img = Image.frombuffer(
            "RGB",
            (bmp_info["bmWidth"], bmp_info["bmHeight"]),
            bmp_bytes,
            "raw",
            "BGRX",
            0,
            1,
        ).convert("RGBA")

        hdc_compat.SelectObject(old_bmp)
        hdc_compat.DeleteDC()
        hbmp.DeleteObject()
        hdc_mem.DeleteDC()
        win32gui.ReleaseDC(0, hdc_screen)

        return ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(size, size))
    except Exception:
        return None
    finally:
        for h in large_icons + small_icons:
            try:
                if h:
                    win32gui.DestroyIcon(h)
            except Exception:
                pass


class DuckifyApp(ctk.CTk):
    # Actual like Window shit is here...

    UI_REFRESH_MS = 33          # ~30 FPS. Techincally, a clean 30 FPS is 33.33, so this is 30.3... Why am I talking about this?
    SLIDE_DURATION_SEC = 0.16   # Duration for swapped row highlight fade, yet another thing that doesn't quite work the way it's meant to.
    METER_ATTACK_SPEED = 22.0   # Fast rise when audio peaks
    METER_DECAY_SPEED = 9.0     # Smooth fall when audio drops
    SHOW_MONITOR_AUDIO_SWITCHING_UI = False
    STARTUP_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run" # Who are you, and what did you do with the registery?
    STARTUP_VALUE_NAME = "Duckify"
    # There are colors. Use gimp or some shit if you're changing.
    WINDOW_COLOR = "#120716"
    PANEL_COLOR = "#1D1024"
    CARD_COLOR = "#291435"
    INSET_COLOR = "#170A1E"
    BORDER_COLOR = "#4C2B59"
    GRADIENT_START = "#620071"
    GRADIENT_END = "#7B00D0"
    ACCENT_COLOR = GRADIENT_END
    ACCENT_HOVER_COLOR = "#9638E0"
    CONTROL_COLOR = "#3A2146"
    CONTROL_HOVER_COLOR = "#50305F"
    CONTROL_BORDER_COLOR = "#69457A"
    TRACK_COLOR = "#492D52"
    MUTED_TEXT_COLOR = "#C2AFCB"
    DEFAULT_ROW_COLOR = ("gray86", "#24132D")
    HIGHLIGHT_ROW_COLOR = ("#F1DFFF", "#52136A")

    def __init__(
        self,
        config_manager: ConfigManager,
        engine: DuckifyEngine,
        start_hidden: bool = False,
        activation_event=None,
    ) -> None:
        super().__init__()

        # I looked at all of this, I know what it is doing.
        # And why it's here, but commenting me, said "Nah, anyone can figure out what this does"
        # It's just boilerplate for the GUI, and I don't want to comment it. So, here we are.
        self.config_manager = config_manager
        self.engine = engine
        self._activation_event = activation_event
        self._tray_requests: queue.Queue[str] = queue.Queue()
        self._tray_icon: Optional[pystray.Icon] = None
        self._is_quitting = False

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("Duckify (Beta) - Options")
        self._icon_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "icons", "Duckifyico.ico"
        )
        self.iconbitmap(self._icon_path)
        self.configure(fg_color=self.WINDOW_COLOR)
        self.geometry("920x680")
        self.minsize(820, 580)
        self.update_idletasks()
        self._set_native_titlebar_colors()

        self._monitors: List[MonitorInfo] = get_connected_monitors()
        self._audio_devices: List[AudioOutputDevice] = AudioRouter.list_output_devices()
        self._device_name_to_id: Dict[str, str] = {d.name: d.device_id for d in self._audio_devices}
        self._device_id_to_name: Dict[str, str] = {d.device_id: d.name for d in self._audio_devices}

        self._app_meta_cache: Dict[str, Tuple[str, Optional[ctk.CTkImage]]] = {}

        self._row_widgets: Dict[str, dict] = {}
        self._stream_windows: Dict[str, ctk.CTkToplevel] = {}
        self._slide_anims: Dict[str, dict] = {}
        self._latest_peaks: Dict[str, float] = {}
        self._last_rendered_order: List[str] = []
        self._last_frame_time: float = time.perf_counter()

        self._build_layout()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._start_tray_icon()
        if start_hidden:
            self.withdraw()
        self.after(self.UI_REFRESH_MS, self._refresh_ui)

    def _set_native_titlebar_colors(self) -> None:
        """Matches the Windows title bar and its text to the app's dark palette."""
        # The above comment fails to state how it does that.
        # I will figure it out later, but for now, it just does it. I don't know how, but it does.
        dwm_set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        dwm_set_attribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwm_set_attribute.restype = ctypes.c_long
        hwnd = win32gui.GetParent(self.winfo_id())
        if not hwnd:
            raise OSError("Could not resolve Duckify's native window handle.")

        def set_attribute(attribute: int, value: wintypes.DWORD) -> None:
            result = dwm_set_attribute(
                wintypes.HWND(hwnd),
                attribute,
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
            if result != 0:
                raise OSError(
                    f"DwmSetWindowAttribute({attribute}) failed with "
                    f"HRESULT 0x{result & 0xFFFFFFFF:08X}"
                )

        background = self.WINDOW_COLOR.lstrip("#")
        red, green, blue = (int(background[i:i + 2], 16) for i in (0, 2, 4))
        caption_color = red | (green << 8) | (blue << 16)
        text = "#F4EAF7".lstrip("#")
        text_red, text_green, text_blue = (int(text[i:i + 2], 16) for i in (0, 2, 4))
        text_color = text_red | (text_green << 8) | (text_blue << 16)

        set_attribute(35, wintypes.DWORD(caption_color))
        set_attribute(36, wintypes.DWORD(text_color))

    def _get_app_metadata(self, app_name: str) -> Tuple[str, Optional[ctk.CTkImage]]:
        # Read the function name, it does that.
        canonical = normalize_app_name(app_name)
        # returns `(friendly_name, ctk_icon)` for `app_name`
        cached = self._app_meta_cache.get(canonical)
        # We just set it. I guess if the function returns None.
        # Don't ask me, I write these comments after the fact. I don't know what I'm doing.
        if cached is not None:
            return cached

        exe_path = _find_executable_path(canonical)
        friendly_name = _get_friendly_app_name(canonical, exe_path)
        icon = _extract_app_icon_image(exe_path, size=24)
        self._app_meta_cache[canonical] = (friendly_name, icon)
        return friendly_name, icon

    def _start_tray_icon(self) -> None:
        with Image.open(self._icon_path) as icon_image:
            tray_image = icon_image.convert("RGBA").resize(
                (64, 64), Image.Resampling.LANCZOS
                # You resample tray icons? Okay-dokie...
                # And I call myself a "devloper"...
            )

        self._tray_icon = pystray.Icon(
            "Duckify",
            tray_image,
            "Duckify",
            menu=pystray.Menu(
                pystray.MenuItem(
                    "Options",
                    lambda icon, item: self._tray_requests.put("show"),
                    default=True,
                ),
                pystray.MenuItem(
                    "Focus Mode",
                    lambda icon, item: self._tray_requests.put("toggle-focus"),
                    checked=lambda item: self.config_manager.config.focus_mode_enabled,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    "Quit",
                    lambda icon, item: self._tray_requests.put("quit"),
                ),
            ),
        )
        self._tray_icon.run_detached()

    def _show_ui(self) -> None:
        if self._is_quitting:
            return
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def _process_activation_event(self) -> None:
        if self._activation_event is None:
            return

        result = win32event.WaitForSingleObject(self._activation_event, 0)
        if result == win32event.WAIT_OBJECT_0:
            self._show_ui()
        elif result != win32event.WAIT_TIMEOUT:
            raise RuntimeError(f"Unexpected single-instance event result: {result}")

    def _process_tray_requests(self) -> bool:
        while True:
            try:
                request = self._tray_requests.get_nowait()
            except queue.Empty:
                return False

            if request == "show":
                self._show_ui()
            elif request == "toggle-focus":
                self.focus_mode_var.set(not self.focus_mode_var.get())
                self._on_focus_mode_toggled()
            elif request == "quit":
                self.shutdown()
                return True

    def _startup_command(self) -> str:
        if getattr(sys, "frozen", False):
            command_parts = [sys.executable, "-slient"]
        else:
            interpreter = sys.executable
            if os.path.basename(interpreter).lower() == "python.exe":
                pythonw = os.path.join(os.path.dirname(interpreter), "pythonw.exe")
                if os.path.isfile(pythonw):
                    interpreter = pythonw
            command_parts = [interpreter, os.path.abspath(sys.argv[0]), "-slient"]
        return subprocess.list2cmdline(command_parts)

    def _is_startup_enabled(self) -> bool:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                self.STARTUP_REGISTRY_KEY,
                0,
                winreg.KEY_QUERY_VALUE,
            ) as key:
                winreg.QueryValueEx(key, self.STARTUP_VALUE_NAME)
                return True
        except FileNotFoundError:
            return False

    def _set_startup_enabled(self, enabled: bool) -> None:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            self.STARTUP_REGISTRY_KEY,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key,
                    self.STARTUP_VALUE_NAME,
                    0,
                    winreg.REG_SZ,
                    self._startup_command(),
                )
            else:
                try:
                    winreg.DeleteValue(key, self.STARTUP_VALUE_NAME)
                except FileNotFoundError:
                    pass

    def _on_start_with_windows_toggled(self) -> None:
        # This is the function that make the apps start with Windows
        # Registery entries or some shit, I don't know, I just looked up
        # how to do autostartup and this is what I found. It works, so I'm not complaining.
        enabled = self.start_with_windows_var.get()
        try:
            self._set_startup_enabled(enabled)
        except OSError as exc:
            self.start_with_windows_var.set(not enabled)
            messagebox.showerror(
                "Startup setting failed", # Fun fact, I thought this was a comment, this is why I don't use strings for comments. Sorry if you use docstrings. but also, not sorry
                f"Could not update the Windows startup setting:\n{exc}",
                parent=self,
            )

    def _build_layout(self) -> None:
        # Constructs the main two-column layout.
        self.grid_columnconfigure(0, weight=3)
        self.grid_columnconfigure(1, weight=2)
        self.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(
            self,
            corner_radius=14,
            fg_color=self.PANEL_COLOR,
            border_width=1,
            border_color=self.BORDER_COLOR,
        )
        header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(14, 8))
        header.grid_columnconfigure(0, weight=1)

        title_lbl = ctk.CTkLabel(
            header,
            text="Duckify (Beta)",
            font=ctk.CTkFont(size=22, weight="bold"),
        )
        title_lbl.grid(row=0, column=0, sticky="w", padx=16, pady=10)

        self.show_inactive_var = ctk.BooleanVar(value=self.config_manager.config.show_inactive_apps)
        inactive_chk = ctk.CTkCheckBox(
            header,
            text="Show Inactive Apps",
            variable=self.show_inactive_var,
            command=self._on_toggle_inactive,
            fg_color=self.ACCENT_COLOR,
            hover_color=self.ACCENT_HOVER_COLOR,
            checkmark_color=self.WINDOW_COLOR,
            border_color=self.BORDER_COLOR,
        )
        inactive_chk.grid(row=0, column=1, sticky="e", padx=16, pady=10)

        self.start_with_windows_var = ctk.BooleanVar(value=self._is_startup_enabled())
        startup_chk = ctk.CTkCheckBox(
            header,
            text="Start with Windows",
            variable=self.start_with_windows_var,
            command=self._on_start_with_windows_toggled,
            fg_color=self.ACCENT_COLOR,
            hover_color=self.ACCENT_HOVER_COLOR,
            checkmark_color=self.WINDOW_COLOR,
            border_color=self.BORDER_COLOR,
        )
        startup_chk.grid(row=0, column=2, sticky="e", padx=(0, 16), pady=10)
        self._add_header_gradient(header)

        left_panel = ctk.CTkFrame(
            self,
            corner_radius=14,
            fg_color=self.PANEL_COLOR,
            border_width=1,
            border_color=self.BORDER_COLOR,
        )
        left_panel.grid(row=1, column=0, sticky="nsew", padx=(14, 7), pady=(0, 14))
        left_panel.grid_rowconfigure(2, weight=1)
        left_panel.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            left_panel,
            text="Application Priority Order",
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(12, 2))

        ctk.CTkLabel(
            left_panel,
            text="Top app is never ducked. Higher apps duck lower apps when active.",
            font=ctk.CTkFont(size=12),
            text_color=self.MUTED_TEXT_COLOR,
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(0, 8))

        self.app_list_scroll = ctk.CTkScrollableFrame(
            left_panel,
            corner_radius=11,
            fg_color=self.INSET_COLOR,
            border_width=1,
            border_color=self.BORDER_COLOR,
            scrollbar_fg_color=self.INSET_COLOR,
            scrollbar_button_color=self.CONTROL_COLOR,
            scrollbar_button_hover_color=self.CONTROL_HOVER_COLOR,
        )
        self.app_list_scroll.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.app_list_scroll.grid_columnconfigure(0, weight=1)

        right_panel = ctk.CTkScrollableFrame(
            self,
            corner_radius=14,
            fg_color=self.PANEL_COLOR,
            border_width=1,
            border_color=self.BORDER_COLOR,
            scrollbar_fg_color=self.PANEL_COLOR,
            scrollbar_button_color=self.CONTROL_COLOR,
            scrollbar_button_hover_color=self.CONTROL_HOVER_COLOR,
        )
        right_panel.grid(row=1, column=1, sticky="nsew", padx=(7, 14), pady=(0, 14))
        right_panel.grid_columnconfigure(0, weight=1)

        self._build_ducking_controls(right_panel)
        self._build_focus_mode_controls(right_panel)
        if self.SHOW_MONITOR_AUDIO_SWITCHING_UI:
            self._build_monitor_controls(right_panel)

    def _create_glass_card(self, parent: ctk.CTkScrollableFrame) -> ctk.CTkFrame:
        """Creates a softly outlined raised surface for a settings section."""
        return ctk.CTkFrame(
            parent,
            corner_radius=12,
            fg_color=self.CARD_COLOR,
            border_width=1,
            border_color=self.BORDER_COLOR,
        )

    def _add_header_gradient(self, parent: ctk.CTkFrame) -> None:
        # Adds a narrow purple gradient accent that redraws with the header width.
        canvas = Canvas(parent, height=2, bd=0, highlightthickness=0, bg=self.PANEL_COLOR)
        canvas.place(relx=0.5, rely=1.0, anchor="s", relwidth=1, width=-28, height=2)

        start = tuple(int(self.GRADIENT_START[i:i + 2], 16) for i in (1, 3, 5))
        end = tuple(int(self.GRADIENT_END[i:i + 2], 16) for i in (1, 3, 5))

        def draw_gradient(event) -> None:
            canvas.delete("gradient")
            segments = max(1, min(event.width, 180))
            for index in range(segments):
                amount = index / max(1, segments - 1)
                color = "#" + "".join(
                    f"{round(a + (b - a) * amount):02x}" for a, b in zip(start, end)
                )
                x0 = index * event.width / segments
                x1 = (index + 1) * event.width / segments + 1
                canvas.create_rectangle(
                    x0, 0, x1, event.height, fill=color, outline="", tags="gradient"
                )

        canvas.bind("<Configure>", draw_gradient)

    def _build_ducking_controls(self, parent: ctk.CTkScrollableFrame) -> None:
        """Builds sliders for Duck Time, Ducked Volume, and Duck Sensitivity."""
        card = self._create_glass_card(parent)
        card.grid(row=0, column=0, sticky="ew", padx=6, pady=(6, 10))
        card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            card,
            text="Ducking Envelope & Sensitivity",
            font=ctk.CTkFont(size=15, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 6))

        cfg = self.config_manager.config

        self.duck_time_lbl = ctk.CTkLabel(card, text=f"Duck Time (Attack): {cfg.duck_time_ms} ms")
        self.duck_time_lbl.grid(row=1, column=0, sticky="w", padx=12)

        self.duck_time_slider = ctk.CTkSlider(
            card,
            from_=20,
            to=1500,
            number_of_steps=148,
            command=self._on_duck_time_changed,
            progress_color=self.ACCENT_COLOR,
            button_color=self.ACCENT_COLOR,
            button_hover_color=self.ACCENT_HOVER_COLOR,
            fg_color=self.TRACK_COLOR,
        )
        self.duck_time_slider.set(cfg.duck_time_ms)
        self.duck_time_slider.grid(row=2, column=0, sticky="ew", padx=12, pady=(2, 10))

        self.ducked_vol_lbl = ctk.CTkLabel(card, text=f"Ducked Volume Floor: {int(cfg.ducked_volume * 100)}%")
        self.ducked_vol_lbl.grid(row=3, column=0, sticky="w", padx=12)

        self.ducked_vol_slider = ctk.CTkSlider(
            card,
            from_=0.0,
            to=0.90,
            number_of_steps=90,
            command=self._on_ducked_vol_changed,
            progress_color=self.ACCENT_COLOR,
            button_color=self.ACCENT_COLOR,
            button_hover_color=self.ACCENT_HOVER_COLOR,
            fg_color=self.TRACK_COLOR,
        )
        self.ducked_vol_slider.set(cfg.ducked_volume)
        self.ducked_vol_slider.grid(row=4, column=0, sticky="ew", padx=12, pady=(2, 10))

        self.sensitivity_lbl = ctk.CTkLabel(
            card, text=f"Duck Sensitivity Threshold: {int(cfg.duck_sensitivity * 100)}%"
        )
        self.sensitivity_lbl.grid(row=5, column=0, sticky="w", padx=12)

        self.sensitivity_slider = ctk.CTkSlider(
            card,
            from_=0.005,
            to=0.50,
            number_of_steps=99,
            command=self._on_sensitivity_changed,
            progress_color=self.ACCENT_COLOR,
            button_color=self.ACCENT_COLOR,
            button_hover_color=self.ACCENT_HOVER_COLOR,
            fg_color=self.TRACK_COLOR,
        )
        self.sensitivity_slider.set(cfg.duck_sensitivity)
        self.sensitivity_slider.grid(row=6, column=0, sticky="ew", padx=12, pady=(2, 12))

    def _build_focus_mode_controls(self, parent: ctk.CTkScrollableFrame) -> None:
        """Builds Focus Mode toggle and notification peek controls."""
        card = self._create_glass_card(parent)
        card.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 10))
        card.grid_columnconfigure(0, weight=1)

        cfg = self.config_manager.config

        ctk.CTkLabel(
            card,
            text="Focus Mode",
            font=ctk.CTkFont(size=15, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))

        self.focus_mode_var = ctk.BooleanVar(value=cfg.focus_mode_enabled)
        focus_switch = ctk.CTkSwitch(
            card,
            text="Mute unfocused apps (fade in notifications)",
            variable=self.focus_mode_var,
            command=self._on_focus_mode_toggled,
            progress_color=self.ACCENT_COLOR,
            fg_color=self.TRACK_COLOR,
            button_color="#D8C1E1",
            button_hover_color=self.ACCENT_HOVER_COLOR,
        )
        focus_switch.grid(row=1, column=0, sticky="w", padx=12, pady=(4, 8))

        self.peek_dur_lbl = ctk.CTkLabel(
            card, text=f"Notification Peek Duration: {cfg.focus_peek_duration_sec:.1f} s"
        )
        self.peek_dur_lbl.grid(row=2, column=0, sticky="w", padx=12)

        self.peek_dur_slider = ctk.CTkSlider(
            card,
            from_=1.0,
            to=10.0,
            number_of_steps=18,
            command=self._on_peek_duration_changed,
            progress_color=self.ACCENT_COLOR,
            button_color=self.ACCENT_COLOR,
            button_hover_color=self.ACCENT_HOVER_COLOR,
            fg_color=self.TRACK_COLOR,
        )
        self.peek_dur_slider.set(cfg.focus_peek_duration_sec)
        self.peek_dur_slider.grid(row=3, column=0, sticky="ew", padx=12, pady=(2, 12))

    def _build_monitor_controls(self, parent: ctk.CTkScrollableFrame) -> None:
        """Builds Automatic Audio Switching controls per attached display monitor."""
        card = self._create_glass_card(parent)
        card.grid(row=2, column=0, sticky="ew", padx=6, pady=(0, 6))
        card.grid_columnconfigure(0, weight=1)

        cfg = self.config_manager.config

        ctk.CTkLabel(
            card,
            text="Monitor Audio Switching",
            font=ctk.CTkFont(size=15, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))

        self.monitor_switch_var = ctk.BooleanVar(value=cfg.monitor_switching_enabled)
        mon_switch = ctk.CTkSwitch(
            card,
            text="Switch audio when window moves to screen",
            variable=self.monitor_switch_var,
            command=self._on_monitor_switching_toggled,
            progress_color=self.ACCENT_COLOR,
            fg_color=self.TRACK_COLOR,
            button_color="#D8C1E1",
            button_hover_color=self.ACCENT_HOVER_COLOR,
        )
        mon_switch.grid(row=1, column=0, sticky="w", padx=12, pady=(4, 8))

        device_options = ["Default (No Change)"] + [d.name for d in self._audio_devices]

        for idx, mon in enumerate(self._monitors, start=2):
            row_frame = ctk.CTkFrame(
                card,
                fg_color=self.INSET_COLOR,
                corner_radius=8,
            )
            row_frame.grid(row=idx, column=0, sticky="ew", padx=12, pady=4)
            row_frame.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                row_frame,
                text=mon.friendly_name,
                font=ctk.CTkFont(size=12),
            ).grid(row=0, column=0, sticky="w", padx=10, pady=(7, 0))

            saved_dev_id = cfg.monitor_audio_map.get(mon.device_name)
            initial_choice = self._device_id_to_name.get(saved_dev_id or "", "Default (No Change)")

            dropdown = ctk.CTkOptionMenu(
                row_frame,
                values=device_options,
                command=lambda choice, m_name=mon.device_name: self._on_monitor_device_selected(m_name, choice),
                fg_color=self.CONTROL_COLOR,
                button_color=self.ACCENT_COLOR,
                button_hover_color=self.ACCENT_HOVER_COLOR,
                dropdown_fg_color=self.CARD_COLOR,
                dropdown_hover_color=self.CONTROL_HOVER_COLOR,
                dropdown_text_color="#F4EAF7",
                text_color="#F4EAF7",
                corner_radius=8,
            )
            dropdown.set(initial_choice)
            dropdown.grid(row=1, column=0, sticky="ew", padx=8, pady=(2, 8))

    def _refresh_ui(self) -> None:
        # Periodic loop updating smoothed audio meters, status text, and row animations.
        if self._process_tray_requests():
            return
        self._process_activation_event()

        now = time.perf_counter()
        dt = min(0.05, max(0.001, now - self._last_frame_time))
        self._last_frame_time = now

        snapshot = self.engine.get_snapshot()
        current_names = [normalize_app_name(s.app_name) for s in snapshot]

        for state in snapshot:
            canonical = normalize_app_name(state.app_name)
            self._latest_peaks[canonical] = min(1.0, state.peak_level * 2.5)

        if set(current_names) != set(self._last_rendered_order):
            self._sync_app_rows(snapshot)
            self._last_rendered_order = current_names

        self._update_slide_animations(now)

        for index, state in enumerate(snapshot):
            canonical = normalize_app_name(state.app_name)
            widgets = self._row_widgets.get(canonical)
            if not widgets:
                continue

            widgets["streams_btn"].configure(text=f"Streams ({len(state.streams)})")
            target_val = self._latest_peaks.get(canonical, 0.0)
            current_val = widgets["smoothed_meter"]
            speed = self.METER_ATTACK_SPEED if target_val > current_val else self.METER_DECAY_SPEED
            alpha = 1.0 - pow(2.718281828, -speed * dt)
            next_val = current_val + (target_val - current_val) * alpha
            if abs(target_val - next_val) < 0.005:
                next_val = target_val

            if abs(next_val - current_val) >= 0.004 or next_val == 0.0:
                widgets["smoothed_meter"] = next_val
                widgets["meter"].set(next_val)

            if widgets["last_status"] != state.status_label:
                widgets["last_status"] = state.status_label
                widgets["status"].configure(text=state.status_label)

            up_state = "normal" if index > 0 else "disabled"
            down_state = "normal" if index < len(snapshot) - 1 else "disabled"
            if widgets["last_up_state"] != up_state:
                widgets["last_up_state"] = up_state
                widgets["up_btn"].configure(state=up_state)
            if widgets["last_down_state"] != down_state:
                widgets["last_down_state"] = down_state
                widgets["down_btn"].configure(state=down_state)

        self.after(self.UI_REFRESH_MS, self._refresh_ui)

    def _create_app_row(self, app_name: str, is_exempt: bool) -> dict:
        """Creates a single reusable row frame with app icon, friendly name, meter, and controls."""
        canonical = normalize_app_name(app_name)
        friendly_name, icon_img = self._get_app_metadata(canonical)

        row = ctk.CTkFrame(
            self.app_list_scroll,
            corner_radius=10,
            fg_color=self.DEFAULT_ROW_COLOR,
            border_width=1,
            border_color=self.BORDER_COLOR,
        )
        row.grid_columnconfigure(1, weight=1)

        arrow_box = ctk.CTkFrame(row, fg_color="transparent")
        arrow_box.grid(row=0, column=0, padx=(8, 6), pady=6)

        up_btn = ctk.CTkButton(
            arrow_box,
            text="▲",
            width=28,
            height=24,
            command=lambda name=canonical: self._move_priority(name, -1),
            fg_color=self.CONTROL_COLOR,
            hover_color=self.CONTROL_HOVER_COLOR,
            border_width=1,
            border_color=self.CONTROL_BORDER_COLOR,
            corner_radius=8,
        )
        up_btn.grid(row=0, column=0, padx=(0, 3))

        down_btn = ctk.CTkButton(
            arrow_box,
            text="▼",
            width=28,
            height=24,
            command=lambda name=canonical: self._move_priority(name, 1),
            fg_color=self.CONTROL_COLOR,
            hover_color=self.CONTROL_HOVER_COLOR,
            border_width=1,
            border_color=self.CONTROL_BORDER_COLOR,
            corner_radius=8,
        )
        down_btn.grid(row=0, column=1)

        info_box = ctk.CTkFrame(row, fg_color="transparent")
        info_box.grid(row=0, column=1, sticky="ew", padx=6, pady=6)
        info_box.grid_columnconfigure(0, weight=1)

        title_row = ctk.CTkFrame(info_box, fg_color="transparent")
        title_row.grid(row=0, column=0, sticky="ew")
        title_row.grid_columnconfigure(1, weight=1)

        icon_lbl = ctk.CTkLabel(
            title_row,
            text="" if icon_img else "♪",
            image=icon_img,
            width=24,
            height=24,
            font=ctk.CTkFont(size=13),
        )
        icon_lbl.grid(row=0, column=0, padx=(0, 6))

        display_text = (
            friendly_name
            if friendly_name.lower() == canonical.lower()
            else f"{friendly_name}  ({canonical})"
        )
        name_lbl = ctk.CTkLabel(
            title_row,
            text=display_text,
            font=ctk.CTkFont(size=13, weight="bold"),
            anchor="w",
        )
        name_lbl.grid(row=0, column=1, sticky="w")

        streams_btn = ctk.CTkButton(
            title_row,
            text="Streams (0)",
            width=88,
            height=22,
            command=lambda name=canonical: self._open_streams_window(name),
            fg_color=self.CONTROL_COLOR,
            hover_color=self.CONTROL_HOVER_COLOR,
            border_width=1,
            border_color=self.CONTROL_BORDER_COLOR,
            corner_radius=7,
            font=ctk.CTkFont(size=10),
        )
        streams_btn.grid(row=0, column=2, padx=(6, 0))

        status_lbl = ctk.CTkLabel(
            info_box,
            text="",
            font=ctk.CTkFont(size=11),
            text_color=self.MUTED_TEXT_COLOR,
            anchor="e",
        )
        status_lbl.grid(row=0, column=1, sticky="e", padx=(6, 0))

        meter = ctk.CTkProgressBar(
            info_box,
            height=6,
            fg_color=self.TRACK_COLOR,
            progress_color=self.ACCENT_COLOR,
            corner_radius=4,
        )
        meter.set(0.0)
        meter.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))

        exempt_var = ctk.BooleanVar(value=is_exempt)
        exempt_chk = ctk.CTkCheckBox(
            row,
            text="Focus Exempt",
            width=20,
            font=ctk.CTkFont(size=11),
            variable=exempt_var,
            command=lambda name=canonical, var=exempt_var: self.config_manager.set_focus_exempt(
                name, var.get()
            ),
            fg_color=self.ACCENT_COLOR,
            hover_color=self.ACCENT_HOVER_COLOR,
            checkmark_color=self.WINDOW_COLOR,
            border_color=self.BORDER_COLOR,
        )
        exempt_chk.grid(row=0, column=2, padx=(6, 10), pady=6)

        return {
            "row": row,
            "icon": icon_lbl,
            "up_btn": up_btn,
            "down_btn": down_btn,
            "status": status_lbl,
            "meter": meter,
            "streams_btn": streams_btn,
            "smoothed_meter": 0.0,
            "last_status": "",
            "last_up_state": "",
            "last_down_state": "",
            "exempt_var": exempt_var,
        }

    def _open_streams_window(self, app_name: str) -> None:
        """Displays live Windows sessions for an app and lets users exclude streams."""
        canonical = normalize_app_name(app_name)
        existing = self._stream_windows.get(canonical)
        if existing and existing.winfo_exists():
            existing.lift()
            existing.focus_force()
            return

        window = ctk.CTkToplevel(self)
        self._stream_windows[canonical] = window
        window.title(f"{canonical} audio streams")
        window.geometry("520x360")
        window.minsize(420, 260)
        window.transient(self)
        window.grid_columnconfigure(0, weight=1)
        window.grid_rowconfigure(1, weight=1)

        heading = ctk.CTkLabel(
            window,
            text="Ignore a stream to exclude it from metering, ducking, and volume control.",
            anchor="w",
            wraplength=480,
        )
        heading.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 8))

        stream_list = ctk.CTkScrollableFrame(window, fg_color="transparent")
        stream_list.grid(row=1, column=0, sticky="nsew", padx=8, pady=4)
        stream_list.grid_columnconfigure(0, weight=1)

        def refresh_streams() -> None:
            for child in stream_list.winfo_children():
                child.destroy()

            state = next(
                (
                    item
                    for item in self.engine.get_snapshot()
                    if normalize_app_name(item.app_name) == canonical
                ),
                None,
            )
            if not state or not state.streams:
                ctk.CTkLabel(
                    stream_list,
                    text="No active audio streams. Try refreshing after audio starts.",
                    anchor="w",
                ).grid(row=0, column=0, sticky="ew", padx=8, pady=8)
                return

            ignored_ids = set(self.config_manager.config.ignored_audio_streams)
            for row, stream in enumerate(state.streams):
                row_frame = ctk.CTkFrame(stream_list, fg_color=self.PANEL_COLOR, corner_radius=8)
                row_frame.grid(row=row, column=0, sticky="ew", padx=4, pady=4)
                row_frame.grid_columnconfigure(0, weight=1)

                id_hint = stream.stream_id[-18:] if len(stream.stream_id) > 18 else stream.stream_id
                peak_label = f"{stream.label}  |  peak {stream.peak_level:.3f}  |  ID …{id_hint}"
                ctk.CTkLabel(
                    row_frame,
                    text=peak_label,
                    anchor="w",
                    font=ctk.CTkFont(size=11),
                ).grid(row=0, column=0, sticky="ew", padx=8, pady=7)

                ignored_var = ctk.BooleanVar(value=stream.stream_id in ignored_ids)
                ctk.CTkCheckBox(
                    row_frame,
                    text="Ignore completely",
                    variable=ignored_var,
                    command=lambda stream_id=stream.stream_id, var=ignored_var: (
                        self.config_manager.set_audio_stream_ignored(stream_id, var.get())
                    ),
                    fg_color=self.ACCENT_COLOR,
                    hover_color=self.ACCENT_HOVER_COLOR,
                    checkmark_color=self.WINDOW_COLOR,
                    border_color=self.BORDER_COLOR,
                    font=ctk.CTkFont(size=11),
                ).grid(row=1, column=0, sticky="w", padx=8, pady=(0, 7))

        refresh_btn = ctk.CTkButton(
            window,
            text="Refresh streams",
            command=refresh_streams,
            fg_color=self.CONTROL_COLOR,
            hover_color=self.CONTROL_HOVER_COLOR,
        )
        refresh_btn.grid(row=2, column=0, sticky="e", padx=14, pady=(6, 12))

        def close_window() -> None:
            self._stream_windows.pop(canonical, None)
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", close_window)
        refresh_streams()

    def _sync_app_rows(self, snapshot: List[AppAudioState]) -> None:
        """Creates missing rows, hides removed ones, and grids active rows."""
        exempt_set = {normalize_app_name(name) for name in self.config_manager.config.focus_exempt_apps}
        active_names = {normalize_app_name(s.app_name) for s in snapshot}

        for name, widgets in self._row_widgets.items():
            if name not in active_names:
                widgets["row"].grid_remove()

        for row_idx, state in enumerate(snapshot):
            canonical = normalize_app_name(state.app_name)
            widgets = self._row_widgets.get(canonical)
            if not widgets:
                widgets = self._create_app_row(canonical, canonical in exempt_set)
                self._row_widgets[canonical] = widgets
            else:
                widgets["exempt_var"].set(canonical in exempt_set)

            widgets["row"].grid(row=row_idx, column=0, sticky="ew", padx=4, pady=4)

    def _start_swap_animation(self, moved_app: str, displaced_app: str) -> None:
        """
        Re-grids rows to their new priority order and triggers a smooth highlight
        fade on the swapped rows without unmapping/re-mapping widgets.
        """
        moved_canon = normalize_app_name(moved_app)
        displaced_canon = normalize_app_name(displaced_app)

        snapshot = self.engine.get_snapshot()
        new_order = [normalize_app_name(s.app_name) for s in snapshot]
        self._last_rendered_order = new_order

        for idx, state in enumerate(snapshot):
            canonical = normalize_app_name(state.app_name)
            widgets = self._row_widgets.get(canonical)
            if widgets:
                widgets["row"].grid(row=idx, column=0, sticky="ew", padx=4, pady=4)

        now = time.perf_counter()
        for app_name, is_moved in ((moved_canon, True), (displaced_canon, False)):
            if app_name in self._row_widgets:
                self._slide_anims[app_name] = {
                    "start_time": now,
                    "highlight": is_moved,
                }

    def _update_slide_animations(self, now: float) -> None:
        """Advances the smooth color/highlight transition on swapped rows."""
        if not self._slide_anims:
            return

        finished: List[str] = []

        for app_name, anim in self._slide_anims.items():
            widgets = self._row_widgets.get(app_name)
            if not widgets:
                finished.append(app_name)
                continue

            elapsed = now - anim["start_time"]
            raw_t = min(1.0, max(0.0, elapsed / self.SLIDE_DURATION_SEC))
            eased_t = 1.0 - pow(1.0 - raw_t, 3.0)

            if anim["highlight"]:
                start = tuple(int(self.HIGHLIGHT_ROW_COLOR[1][i:i + 2], 16) for i in (1, 3, 5))
                end = tuple(int(self.DEFAULT_ROW_COLOR[1][i:i + 2], 16) for i in (1, 3, 5))
                channels = [round(a + (b - a) * eased_t) for a, b in zip(start, end)]
                color = "#" + "".join(f"{channel:02x}" for channel in channels)
                widgets["row"].configure(fg_color=(self.DEFAULT_ROW_COLOR[0], color))

            if raw_t >= 1.0:
                widgets["row"].configure(fg_color=self.DEFAULT_ROW_COLOR)
                finished.append(app_name)

        for app_name in finished:
            self._slide_anims.pop(app_name, None)

    def _move_priority(self, app_name: str, direction: int) -> None:
        canonical = normalize_app_name(app_name)
        visible_names = [normalize_app_name(name) for name in self._last_rendered_order]
        if canonical not in visible_names:
            return

        old_idx = visible_names.index(canonical)
        new_idx = old_idx + direction
        if not (0 <= new_idx < len(visible_names)):
            return

        displaced_app = visible_names[new_idx]
        self.config_manager.move_app_priority(canonical, direction, visible_names)
        self._start_swap_animation(canonical, displaced_app)

    def _on_duck_time_changed(self, val: float) -> None:
        ms = int(round(val))
        self.config_manager.config.duck_time_ms = ms
        self.config_manager.save()
        self.duck_time_lbl.configure(text=f"Duck Time (Attack): {ms} ms")

    def _on_ducked_vol_changed(self, val: float) -> None:
        ratio = round(float(val), 2)
        self.config_manager.config.ducked_volume = ratio
        self.config_manager.save()
        self.ducked_vol_lbl.configure(text=f"Ducked Volume Floor: {int(ratio * 100)}%")

    def _on_sensitivity_changed(self, val: float) -> None:
        sens = round(float(val), 3)
        self.config_manager.config.duck_sensitivity = sens
        self.config_manager.save()
        self.sensitivity_lbl.configure(text=f"Duck Sensitivity Threshold: {int(sens * 100)}%")

    def _on_focus_mode_toggled(self) -> None:
        self.config_manager.config.focus_mode_enabled = self.focus_mode_var.get()
        self.config_manager.save()

    def _on_peek_duration_changed(self, val: float) -> None:
        sec = round(float(val), 1)
        self.config_manager.config.focus_peek_duration_sec = sec
        self.config_manager.save()
        self.peek_dur_lbl.configure(text=f"Notification Peek Duration: {sec:.1f} s")


    # This is unused code, it's will be used. But now, it's kinda broken.
    # You can enable it by setting `SHOW_MONITOR_AUDIO_SWITCHING_UI` to True, but it doesn't work properly.
    # it doesn't show the audio devices.
    def _on_monitor_switching_toggled(self) -> None:
        enabled = self.monitor_switch_var.get()
        self.config_manager.config.monitor_switching_enabled = enabled
        self.config_manager.save()

        if not enabled:
            self.engine.router.clear_cache()
        else:
            messagebox.showinfo(
                title="Notice about Monitor Audio Switching",
                message=(
                    "Duckify will now switch audio outputs when windows move between monitors.\n\n"
                    "Make sure to select the audio devices for BOTH monitors, otherwise it won't switch back automatically.\n"
                    "Applications with multiple windows or streams will switch for the entire app, not just one window, "
                    "due to how Windows handles per-app audio routing."
                ),
            )

    def _on_monitor_device_selected(self, monitor_name: str, device_choice: str) -> None:
        dev_id = self._device_name_to_id.get(device_choice)
        self.config_manager.set_monitor_audio_device(monitor_name, dev_id)
        self.engine.router.clear_cache()

    def _on_toggle_inactive(self) -> None:
        self.config_manager.config.show_inactive_apps = self.show_inactive_var.get()
        self.config_manager.save()
        self._last_rendered_order.clear()

    def _on_close(self) -> None:
        # Don't worry, it will get off this stuff eventually.
        self.withdraw()
        # Also, this is a background service, that's why with withdraw, instead of killing it.

    def shutdown(self) -> None:
        # The user requested to quit, so we fuck off.
        if self._is_quitting:
            return # in case we forgot we were quitting.
            # in all seriousness, this is a safety check to prevent double shutdowns.
            # Also, story time, one time I did a early return in code, except it was 2 AM, and I wrote "pass"
            # that does not stop code from running, it just prevents syntax errors, for empty functions.

        # You've quit a GUI app before, right?
        # If not, learn how to code, and come back.
        self._is_quitting = True
        if self._tray_icon is not None:
            self._tray_icon.stop()
        self.destroy()
