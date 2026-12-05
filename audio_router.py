
#audio_router.py

# Enumerates Windows Core Audio (WASAPI) output endpoints and manages
# per-application audio routing without modifying the system-wide default device.


from __future__ import annotations

import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Set, Tuple

import comtypes
from comtypes import CLSCTX_ALL
from pycaw.api.mmdeviceapi import PROPERTYKEY
from pycaw.pycaw import AudioUtilities, IMMDeviceEnumerator


MMDEVICE_ENUMERATOR_CLSID = comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
DEVICE_STATE_ACTIVE = 0x00000001
E_RENDER = 0

APP_POLICY_CLASS = "Windows.Media.Internal.AudioPolicyConfig"
APP_POLICY_IIDS = (
    comtypes.GUID("{AB3D4648-E242-459F-B02F-541C70306324}"),
    comtypes.GUID("{2A59116D-6C4F-45E0-A74F-707E3FEF9258}"),
)
RENDER_DEVICE_SUFFIX = "#{e6327cad-dcec-4949-ae8a-991e976a79d2}"
MMDEVAPI_PREFIX = "\\\\?\\SWD#MMDEVAPI#"
E_CONSOLE = 0
E_MULTIMEDIA = 1
APP_POLICY_SET_ROUTE_SLOT = 25
APP_POLICY_GET_ROUTE_SLOT = 26
HRESULT_INVALIDARG = 0x80070057


@dataclass
class AudioOutputDevice:
    # Represents a selectable Windows audio playback endpoint.
    # While writing this I lost my delete key, turns out, it was in thes ame spot it always was.

    device_id: str
    name: str
    is_default: bool = False


class AudioRoutingError(RuntimeError):
    """Raised when Windows cannot read or change an application's output route."""

    def __init__(self, message: str, hresult: Optional[int] = None) -> None:
        super().__init__(message)
        self.hresult = hresult


def _check_hresult(result: int, operation: str) -> None:
    if result < 0:
        raise AudioRoutingError(
            f"{operation} failed with HRESULT 0x{result & 0xFFFFFFFF:08X}",
            hresult=result & 0xFFFFFFFF,
        )


@contextmanager
def _app_policy_factory() -> Iterator[Tuple[ctypes.c_void_p, object]]:
    combase = ctypes.WinDLL("combase", use_last_error=True)
    hresult_type = ctypes.c_long
    combase.RoInitialize.argtypes = [ctypes.c_int]
    combase.RoInitialize.restype = hresult_type
    combase.RoUninitialize.argtypes = []
    combase.RoUninitialize.restype = None
    combase.WindowsCreateString.argtypes = [
        ctypes.c_wchar_p,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    combase.WindowsCreateString.restype = hresult_type
    combase.WindowsDeleteString.argtypes = [ctypes.c_void_p]
    combase.WindowsDeleteString.restype = hresult_type
    combase.RoGetActivationFactory.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(comtypes.GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    combase.RoGetActivationFactory.restype = hresult_type

    initialized = False
    class_name = ctypes.c_void_p()
    factory = ctypes.c_void_p()
    try:
        result = combase.RoInitialize(0)
        _check_hresult(result, "Initializing Windows Runtime")
        initialized = True

        result = combase.WindowsCreateString(
            APP_POLICY_CLASS, len(APP_POLICY_CLASS), ctypes.byref(class_name)
        )
        _check_hresult(result, "Creating the audio policy class name")

        last_result = 0
        for iid in APP_POLICY_IIDS:
            result = combase.RoGetActivationFactory(
                class_name, ctypes.byref(iid), ctypes.byref(factory)
            )
            if result >= 0 and factory.value:
                break
            last_result = result
            factory = ctypes.c_void_p()
        else:
            raise AudioRoutingError(
                "This Windows version does not expose per-application audio routing "
                f"(HRESULT 0x{last_result & 0xFFFFFFFF:08X})"
            )

        yield factory, combase
    finally:
        if factory.value:
            vtable = ctypes.cast(
                factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
            ).contents
            release = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])
            release(factory)
        if class_name.value:
            combase.WindowsDeleteString(class_name)
        if initialized:
            combase.RoUninitialize()


def _app_policy_method(factory: ctypes.c_void_p, slot: int) -> int:
    vtable = ctypes.cast(
        factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
    ).contents
    return vtable[slot]


def _read_app_route(
    factory: ctypes.c_void_p,
    combase: object,
    process_id: int,
    role: int,
) -> Optional[str]:
    getter_type = ctypes.WINFUNCTYPE(
        ctypes.c_long,
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
    )
    route = ctypes.c_void_p()
    getter = getter_type(_app_policy_method(factory, APP_POLICY_GET_ROUTE_SLOT))
    result = getter(factory, process_id, E_RENDER, role, ctypes.byref(route))
    try:
        _check_hresult(result, "Reading the application's audio route")
        if not route.value:
            return None

        combase.WindowsGetStringRawBuffer.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.UINT),
        ]
        combase.WindowsGetStringRawBuffer.restype = ctypes.c_void_p
        raw = combase.WindowsGetStringRawBuffer(route, None)
        value = ctypes.wstring_at(raw) if raw else ""
    finally:
        if route.value:
            combase.WindowsDeleteString(route)

    if not value:
        return None
    if (
        value.casefold().startswith(MMDEVAPI_PREFIX.casefold())
        and value.casefold().endswith(RENDER_DEVICE_SUFFIX.casefold())
    ):
        return value[len(MMDEVAPI_PREFIX):-len(RENDER_DEVICE_SUFFIX)]
    return value


def _set_app_route(
    factory: ctypes.c_void_p,
    combase: object,
    process_id: int,
    role: int,
    device_id: Optional[str],
) -> None:
    policy_id = (
        f"{MMDEVAPI_PREFIX}{device_id}{RENDER_DEVICE_SUFFIX}"
        if device_id
        else ""
    )
    route = ctypes.c_void_p()
    result = combase.WindowsCreateString(
        policy_id, len(policy_id), ctypes.byref(route)
    )
    try:
        _check_hresult(result, "Creating the application audio route")
    except AudioRoutingError:
        if route.value:
            combase.WindowsDeleteString(route)
        raise
    try:
        setter_type = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
        )
        setter = setter_type(_app_policy_method(factory, APP_POLICY_SET_ROUTE_SLOT))
        result = setter(factory, process_id, E_RENDER, role, route)
        _check_hresult(result, "Setting the application's audio route")
    finally:
        combase.WindowsDeleteString(route)


def _set_and_verify_app_routes(
    factory: ctypes.c_void_p,
    combase: object,
    process_id: int,
    routes: Tuple[Optional[str], Optional[str]],
) -> None:
    for role, device_id in (
        (E_CONSOLE, routes[0]),
        (E_MULTIMEDIA, routes[1]),
    ):
        _set_app_route(factory, combase, process_id, role, device_id)

    for role, expected_device_id in (
        (E_CONSOLE, routes[0]),
        (E_MULTIMEDIA, routes[1]),
    ):
        actual_device_id = _read_app_route(factory, combase, process_id, role)
        if actual_device_id != expected_device_id:
            raise AudioRoutingError(
                f"Windows did not keep the requested audio route for process {process_id}"
            )


class AudioRouter:
    #Tracks per-application target output devices and applies routing changes
    # strictly to matching application sessions rather than global system roles.
    

    def __init__(self) -> None:
        self._last_routed_device: Dict[Tuple[str, int], Optional[str]] = {}
        self._original_routes: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
        self._routed_process_ids: Dict[str, Set[int]] = {}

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
                pkey = PROPERTYKEY()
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
        except Exception as e:
            print("FAILED TO GET AUDIO DEVICES: ", e)
            pass

        return devices

    def switch_app_output(
        self, process_name: str, process_id: int, target_device_id: Optional[str]
    ) -> bool:
        """Routes an application process without changing the system default."""
        if process_id <= 0:
            raise ValueError("process_id must be a positive process ID")
        route_key = process_name.casefold()
        if not route_key:
            raise ValueError("process_name must not be empty")
        if target_device_id is None and route_key not in self._original_routes:
            return False
        if route_key not in self._original_routes:
            try:
                with _app_policy_factory() as (factory, combase):
                    self._original_routes[route_key] = (
                        _read_app_route(factory, combase, process_id, E_CONSOLE),
                        _read_app_route(factory, combase, process_id, E_MULTIMEDIA),
                    )
            except AudioRoutingError as exc:
                if exc.hresult == HRESULT_INVALIDARG:
                    return False
                raise

        process_key = (route_key, process_id)
        if (
            process_key in self._last_routed_device
            and self._last_routed_device[process_key] == target_device_id
        ):
            return False

        if target_device_id is None:
            desired_routes = self._original_routes[route_key]
        else:
            desired_routes = (target_device_id, target_device_id)

        self._routed_process_ids.setdefault(route_key, set()).add(process_id)
        with _app_policy_factory() as (factory, combase):
            _set_and_verify_app_routes(factory, combase, process_id, desired_routes)

        self._last_routed_device[process_key] = target_device_id
        return True

    def restore_app_outputs(
        self, active_processes: Optional[Dict[str, Set[int]]] = None
    ) -> None:
        """Restores each process's original Windows audio route."""
        for process_name, process_ids in (active_processes or {}).items():
            route_key = process_name.casefold()
            if route_key in self._original_routes:
                self._routed_process_ids.setdefault(route_key, set()).update(process_ids)

        failures: List[AudioRoutingError] = []
        for route_key, routes in list(self._original_routes.items()):
            process_ids = self._routed_process_ids.get(route_key, set())
            if not process_ids:
                self._original_routes.pop(route_key, None)
                continue

            restored = False
            for process_id in process_ids:
                try:
                    with _app_policy_factory() as (factory, combase):
                        _set_and_verify_app_routes(factory, combase, process_id, routes)
                except AudioRoutingError as exc:
                    if exc.hresult != HRESULT_INVALIDARG:
                        failures.append(exc)
                else:
                    restored = True

            if restored:
                self._original_routes.pop(route_key, None)
                self._routed_process_ids.pop(route_key, None)
                for process_key in list(self._last_routed_device):
                    if process_key[0] == route_key:
                        self._last_routed_device.pop(process_key, None)
            elif route_key in self._routed_process_ids:
                failures.append(
                    AudioRoutingError(
                        f"Cannot restore {route_key}: it has no active audio process"
                    )
                )

        if failures:
            raise AudioRoutingError(
                f"Could not restore {len(failures)} application's original audio route(s)"
            ) from failures[0]

    def clear_cache(self) -> None:
        # Clears cached per-app routing state so changes take effect immediately.
        self._last_routed_device.clear()