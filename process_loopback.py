"""Windows process-scoped WASAPI loopback metering."""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from typing import Optional

import comtypes
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown, POINTER
from pycaw.pycaw import IAudioClient, WAVEFORMATEX
import win32api
import win32event


_PROCESS_LOOPBACK_DEVICE = "VAD\\Process_Loopback"
_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
_PROCESS_LOOPBACK_INCLUDE_TREE = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
_AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002
_VT_BLOB = 0x0041


class _IActivateAudioInterfaceAsyncOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = (
        COMMETHOD(
            [],
            HRESULT,
            "GetActivateResult",
            (["out"], POINTER(HRESULT), "activateResult"),
            (["out"], POINTER(POINTER(IUnknown)), "activatedInterface"),
        ),
    )


class _IActivateAudioInterfaceCompletionHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = (
        COMMETHOD(
            [],
            HRESULT,
            "ActivateCompleted",
            (["in"], POINTER(_IActivateAudioInterfaceAsyncOperation), "operation"),
        ),
    )


class _IAgileObject(IUnknown):
    _iid_ = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
    _methods_ = ()


class _IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
    _methods_ = (
        COMMETHOD(
            [],
            HRESULT,
            "GetBuffer",
            (["out"], POINTER(POINTER(wintypes.BYTE)), "data"),
            (["out"], POINTER(wintypes.UINT), "numFrames"),
            (["out"], POINTER(wintypes.DWORD), "flags"),
            (["out"], POINTER(ctypes.c_ulonglong), "devicePosition"),
            (["out"], POINTER(ctypes.c_ulonglong), "qpcPosition"),
        ),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], wintypes.UINT, "numFrames")),
        COMMETHOD(
            [],
            HRESULT,
            "GetNextPacketSize",
            (["out"], POINTER(wintypes.UINT), "numFrames"),
        ),
    )


class _Blob(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("pBlobData", POINTER(wintypes.BYTE)),
    ]


class _PropVariantUnion(ctypes.Union):
    _fields_ = [
        ("blob", _Blob),
        ("raw", ctypes.c_ubyte * 16),
    ]


class _PropVariant(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.USHORT),
        ("reserved1", wintypes.USHORT),
        ("reserved2", wintypes.USHORT),
        ("reserved3", wintypes.USHORT),
        ("value", _PropVariantUnion),
    ]


class _ProcessLoopbackParams(ctypes.Structure):
    _fields_ = [
        ("targetProcessId", wintypes.DWORD),
        ("processLoopbackMode", wintypes.DWORD),
    ]


class _ActivationParams(ctypes.Structure):
    _fields_ = [
        ("activationType", wintypes.DWORD),
        ("processLoopbackParams", _ProcessLoopbackParams),
    ]


class _ActivationHandler(comtypes.COMObject):
    _com_interfaces_ = [_IActivateAudioInterfaceCompletionHandler, _IAgileObject]

    def __init__(self) -> None:
        super().__init__()
        self.completed = threading.Event()
        self.audio_client: Optional[IAudioClient] = None
        self.error: Optional[str] = None

    def ActivateCompleted(self, operation) -> int:
        try:
            activation_result, audio_interface = operation.GetActivateResult()
            if int(activation_result) < 0:
                self.error = f"Audio interface activation failed: 0x{int(activation_result) & 0xFFFFFFFF:08X}"
            else:
                self.audio_client = audio_interface.QueryInterface(IAudioClient)
        except Exception as exc:
            self.error = f"Could not complete audio interface activation: {exc}"
        finally:
            self.completed.set()
        return 0


class ProcessLoopbackMeter:
    """Captures peak levels from one process tree without recording audio to disk."""

    def __init__(self, process_id: int) -> None:
        self.process_id = process_id
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._peak_lock = threading.Lock()
        self._peak_level = 0.0
        self._error: Optional[str] = None
        self._thread = threading.Thread(
            target=self._capture_loop,
            name=f"ProcessLoopback-{process_id}",
            daemon=True,
        )

    @property
    def peak_level(self) -> float:
        with self._peak_lock:
            return self._peak_level

    @property
    def ready(self) -> bool:
        return self._ready_event.is_set() and self._error is None

    @property
    def error(self) -> Optional[str]:
        return self._error

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _capture_loop(self) -> None:
        com_initialized = False
        event_handle = None
        audio_client = None
        audio_started = False
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            com_initialized = True
            audio_client = self._activate_audio_client()

            capture_format = WAVEFORMATEX()
            capture_format.wFormatTag = 1
            capture_format.nChannels = 1
            capture_format.nSamplesPerSec = 16000
            capture_format.wBitsPerSample = 16
            capture_format.nBlockAlign = 2
            capture_format.nAvgBytesPerSec = 32000
            capture_format.cbSize = 0

            stream_flags = (
                _AUDCLNT_STREAMFLAGS_LOOPBACK
                | _AUDCLNT_STREAMFLAGS_EVENTCALLBACK
                | _AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            )
            audio_client.Initialize(0, stream_flags, 0, 0, ctypes.byref(capture_format), None)
            capture_client = audio_client.GetService(
                ctypes.byref(_IAudioCaptureClient._iid_)
            ).QueryInterface(_IAudioCaptureClient)

            event_handle = win32event.CreateEvent(None, False, False, None)
            audio_client.SetEventHandle(int(event_handle))
            audio_client.Start()
            audio_started = True
            self._ready_event.set()

            while not self._stop_event.is_set():
                wait_result = win32event.WaitForSingleObject(event_handle, 50)
                if wait_result not in (win32event.WAIT_OBJECT_0, win32event.WAIT_TIMEOUT):
                    raise RuntimeError(f"Audio capture event wait failed: {wait_result}")

                packet_peak = 0.0
                while True:
                    frames_available = capture_client.GetNextPacketSize()
                    if not frames_available:
                        break

                    data, frame_count, buffer_flags, _device_position, _qpc_position = (
                        capture_client.GetBuffer()
                    )
                    try:
                        if not buffer_flags & _AUDCLNT_BUFFERFLAGS_SILENT and data:
                            samples = ctypes.cast(
                                data,
                                POINTER(ctypes.c_int16 * frame_count),
                            ).contents
                            if frame_count:
                                packet_peak = max(
                                    packet_peak,
                                    max(abs(sample) for sample in samples) / 32768.0,
                                )
                    finally:
                        capture_client.ReleaseBuffer(frame_count)

                with self._peak_lock:
                    self._peak_level = packet_peak
        except Exception as exc:
            self._error = str(exc)
        finally:
            self._ready_event.set()
            if audio_started:
                try:
                    audio_client.Stop()
                except Exception:
                    pass
            if event_handle is not None:
                try:
                    win32api.CloseHandle(event_handle)
                except Exception as exc:
                    if self._error is None:
                        self._error = f"Could not close audio capture event: {exc}"
            if com_initialized:
                comtypes.CoUninitialize()

    def _activate_audio_client(self) -> IAudioClient:
        params = _ActivationParams(
            _ACTIVATION_TYPE_PROCESS_LOOPBACK,
            _ProcessLoopbackParams(
                self.process_id,
                _PROCESS_LOOPBACK_INCLUDE_TREE,
            ),
        )
        activation_params = _PropVariant()
        activation_params.vt = _VT_BLOB
        activation_params.value.blob.cbSize = ctypes.sizeof(params)
        activation_params.value.blob.pBlobData = ctypes.cast(
            ctypes.pointer(params),
            POINTER(wintypes.BYTE),
        )

        handler = _ActivationHandler()
        operation = POINTER(_IActivateAudioInterfaceAsyncOperation)()
        activate = ctypes.WinDLL("mmdevapi").ActivateAudioInterfaceAsync
        activate.argtypes = [
            wintypes.LPCWSTR,
            POINTER(GUID),
            POINTER(_PropVariant),
            POINTER(_IActivateAudioInterfaceCompletionHandler),
            POINTER(POINTER(_IActivateAudioInterfaceAsyncOperation)),
        ]
        activate.restype = ctypes.c_long

        result = activate(
            _PROCESS_LOOPBACK_DEVICE,
            ctypes.byref(IAudioClient._iid_),
            ctypes.byref(activation_params),
            handler.QueryInterface(_IActivateAudioInterfaceCompletionHandler),
            ctypes.byref(operation),
        )
        if result < 0:
            raise OSError(
                f"Process loopback activation failed: 0x{ctypes.c_uint32(result).value:08X}"
            )
        if not handler.completed.wait(timeout=5.0):
            raise TimeoutError("Process loopback activation timed out")
        if handler.error:
            raise RuntimeError(handler.error)
        if handler.audio_client is None:
            raise RuntimeError("Process loopback activation returned no audio client")
        return handler.audio_client
