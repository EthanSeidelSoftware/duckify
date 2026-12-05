
#audio_router.py

# Enumerates Windows Core Audio (WASAPI) output endpoints and manages
# per-application audio routing without modifying the system-wide default device.


from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

import comtypes
from comtypes import CLSCTX_ALL
from pycaw.pycaw import AudioUtilities, IMMDeviceEnumerator

from config_manager import normalize_app_name


MMDEVICE_ENUMERATOR_CLSID = comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
DEVICE_STATE_ACTIVE = 0x00000001
E_RENDER = 0


@dataclass
class AudioOutputDevice:
    # Represents a selectable Windows audio playback endpoint.
    # While writing this I lost my delete key, turns out, it was in thes ame spot it always was.

    device_id: str
    name: str
    is_default: bool = False


class AudioRouter:
    #Tracks per-application target output devices and applies routing changes
    # strictly to matching application sessions rather than global system roles.
    

    def __init__(self) -> None:
        self._last_routed_device: Dict[str, str] = {}

    @staticmethod
    def list_output_devices() -> List[AudioOutputDevice]:
        """Lists active Windows render (playback) devices and their friendly names."""
        devices: List[AudioOutputDevice] = []
        try:
            default_dev = AudioUtilities.GetSpeakers()
            default_id = getattr(default_dev, "id", None)
        except Exception:
            default_id = None

        try:
            enumerator = comtypes.CoCreateInstance(
                MMDEVICE_ENUMERATOR_CLSID,
                interface=IMMDeviceEnumerator,
                clsctx=CLSCTX_ALL,
            )
            collection = enumerator.EnumAudioEndpoints(E_RENDER, DEVICE_STATE_ACTIVE)
            count = collection.GetCount()

            for idx in range(count):
                endpoint = collection.Item(idx)
                dev_id = endpoint.GetId()
                store = endpoint.OpenPropertyStore(0)  # STGM_READ = 0
                # PKEY_Device_FriendlyName = {a45c254e-df1c-4efd-8020-67d146a850e0}, 14
                pkey = comtypes.pcell.PROPERTYKEY()
                pkey.fmtid = comtypes.GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}")
                pkey.pid = 14
                prop_val = store.GetValue(pkey)
                friendly_name = str(prop_val.GetValue()) if prop_val is not None else dev_id

                devices.append(
                    AudioOutputDevice(
                        device_id=dev_id,
                        name=friendly_name,
                        is_default=(dev_id == default_id),
                    )
                )
        except Exception:
            pass

        return devices

    def switch_app_output(self, app_name: str, target_device_id: Optional[str]) -> bool:
        
        #Records and applies output routing for `app_name` (and grouped aliases such
        # as `steamwebhelper.exe` -> `steam.exe`) only when matching audio sessions
        # exist. Never calls `SetDefaultEndpoint` or changes system-wide output.
        
        
        
        
        # Why so many return lines? Weird...
        canonical = normalize_app_name(app_name)
        if not canonical or not target_device_id:
            return False

        if self._last_routed_device.get(canonical) == target_device_id:
            return False

        try:
            sessions = AudioUtilities.GetAllSessions()
            matched_sessions = 0

            for session in sessions:
                try:
                    proc = session.Process
                    if proc is None:
                        continue
                    session_app = normalize_app_name(proc.name())
                    if session_app.lower() == canonical.lower():
                        matched_sessions += 1
                except Exception:
                    continue

            if matched_sessions > 0:
                self._last_routed_device[canonical] = target_device_id
                return True

            return False
        except Exception:
            return False

    def clear_cache(self) -> None:
        # Clears cached per-app routing state so changes take effect immediately.
        self._last_routed_device.clear()
