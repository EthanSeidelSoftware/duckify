"""
main.py
-------
Application entry point for Duckify.
"""

from __future__ import annotations

import argparse
import sys

from audio_engine import DuckifyEngine
from config_manager import ConfigManager
from gui import DuckifyApp
import win32api
import win32event
import winerror


SINGLE_INSTANCE_EVENT = r"Local\Duckify-8E1C5D8A-0C23-4A2A-936C-6F6C5B42E862"


def main() -> int:
    # Initializes configuration, audio engine, and desktop UI.
    if sys.platform != "win32":
        print("Duckify requires Windows (WASAPI Core Audio).")
        return 1

    parser = argparse.ArgumentParser(description="Duckify audio and window sound manager")
    parser.add_argument(
        "-slient",
        "-silent",
        "--silent",
        action="store_true",
        dest="start_in_tray",
        help="start minimized to the system tray",
    )
    args = parser.parse_args()

    activation_event = win32event.CreateEvent(None, False, False, SINGLE_INSTANCE_EVENT)
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        try:
            win32event.SetEvent(activation_event)
        finally:
            win32api.CloseHandle(activation_event)
        return 0

    config_manager = ConfigManager()
    engine = DuckifyEngine(config_manager)
    app = None
    try:
        engine.start()
        app = DuckifyApp(
            config_manager,
            engine,
            start_hidden=args.start_in_tray,
            activation_event=activation_event,
        )
        app.mainloop()
    finally:
        try:
            if app is not None:
                app.shutdown()
        finally:
            try:
                engine.stop()
            finally:
                win32api.CloseHandle(activation_event)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())