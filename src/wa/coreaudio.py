"""macOS default input/output devices through CoreAudio (ctypes, no sudo, no extra packages).

WhatsApp Desktop (a Mac Catalyst app) lists only some devices in Call > Microphone and
Call > Speaker: it skips devices whose transport type it does not accept, and virtual
cables such as BlackHole report `virt`. Its "Use system setting" item follows the macOS
default device, so the voice agent points that default at BlackHole during the call and
puts the previous device back afterwards.
"""

from __future__ import annotations

import ctypes
import struct
from dataclasses import dataclass

_CA_PATH = "/System/Library/Frameworks/CoreAudio.framework/CoreAudio"
_CF_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
SYSTEM_OBJECT = 1
_UTF8 = 0x08000100


def _fcc(code: str) -> int:
    return struct.unpack(">I", code.encode("ascii"))[0]


SCOPE_GLOBAL = _fcc("glob")
SCOPE_INPUT = _fcc("inpt")
SCOPE_OUTPUT = _fcc("outp")
_DEFAULT_SELECTOR = {"input": _fcc("dIn "), "output": _fcc("dOut")}


class CoreAudioError(RuntimeError):
    pass


class _Address(ctypes.Structure):
    _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32), ("element", ctypes.c_uint32)]


@dataclass(frozen=True)
class Device:
    id: int
    uid: str
    name: str
    transport: str
    inputs: bool
    outputs: bool


class CoreAudio:
    """The few CoreAudio calls the voice agent needs."""

    def __init__(self):
        self.ca = ctypes.CDLL(_CA_PATH)
        self.cf = ctypes.CDLL(_CF_PATH)
        p_addr = ctypes.POINTER(_Address)
        u32p = ctypes.POINTER(ctypes.c_uint32)
        self.ca.AudioObjectGetPropertyDataSize.argtypes = [ctypes.c_uint32, p_addr, ctypes.c_uint32, ctypes.c_void_p, u32p]
        self.ca.AudioObjectGetPropertyData.argtypes = [ctypes.c_uint32, p_addr, ctypes.c_uint32, ctypes.c_void_p, u32p,
                                                       ctypes.c_void_p]
        self.ca.AudioObjectSetPropertyData.argtypes = [ctypes.c_uint32, p_addr, ctypes.c_uint32, ctypes.c_void_p,
                                                       ctypes.c_uint32, ctypes.c_void_p]
        self.cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        self.cf.CFStringGetCString.restype = ctypes.c_bool
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]

    # -------------------------------------------------------- low level

    def _size(self, obj: int, selector: int, scope: int = SCOPE_GLOBAL) -> int:
        addr = _Address(selector, scope, 0)
        size = ctypes.c_uint32(0)
        st = self.ca.AudioObjectGetPropertyDataSize(obj, ctypes.byref(addr), 0, None, ctypes.byref(size))
        return size.value if st == 0 else 0

    def _get(self, obj: int, selector: int, ctype, scope: int = SCOPE_GLOBAL):
        addr = _Address(selector, scope, 0)
        value = ctype()
        size = ctypes.c_uint32(ctypes.sizeof(value))
        st = self.ca.AudioObjectGetPropertyData(obj, ctypes.byref(addr), 0, None, ctypes.byref(size), ctypes.byref(value))
        if st != 0:
            raise CoreAudioError(f"AudioObjectGetPropertyData({obj}, {struct.pack('>I', selector)!r}) = {st}")
        return value.value

    def _string(self, obj: int, code: str) -> str:
        try:
            ref = self._get(obj, _fcc(code), ctypes.c_void_p)
        except CoreAudioError:
            return ""
        if not ref:
            return ""
        buf = ctypes.create_string_buffer(1024)
        ok = self.cf.CFStringGetCString(ref, buf, len(buf), _UTF8)
        self.cf.CFRelease(ref)
        return buf.value.decode("utf-8", "replace") if ok else ""

    # -------------------------------------------------------- devices

    def device_ids(self) -> list[int]:
        sel = _fcc("dev#")
        size = self._size(SYSTEM_OBJECT, sel)
        if not size:
            return []
        ids = (ctypes.c_uint32 * (size // 4))()
        addr = _Address(sel, SCOPE_GLOBAL, 0)
        n = ctypes.c_uint32(size)
        st = self.ca.AudioObjectGetPropertyData(SYSTEM_OBJECT, ctypes.byref(addr), 0, None, ctypes.byref(n), ids)
        if st != 0:
            raise CoreAudioError(f"could not list audio devices ({st})")
        return list(ids)[: n.value // 4]

    def device(self, dev_id: int) -> Device:
        try:
            transport = struct.pack(">I", self._get(dev_id, _fcc("tran"), ctypes.c_uint32)).decode("ascii", "replace")
        except CoreAudioError:
            transport = ""
        streams = _fcc("stm#")
        return Device(
            id=dev_id,
            uid=self._string(dev_id, "uid "),
            name=self._string(dev_id, "lnam"),
            transport=transport.strip(),
            inputs=self._size(dev_id, streams, SCOPE_INPUT) > 0,
            outputs=self._size(dev_id, streams, SCOPE_OUTPUT) > 0,
        )

    def devices(self) -> list[Device]:
        return [self.device(i) for i in self.device_ids()]

    def get_default(self, kind: str) -> int:
        return self._get(SYSTEM_OBJECT, _DEFAULT_SELECTOR[kind], ctypes.c_uint32)

    def set_default(self, kind: str, dev_id: int) -> None:
        addr = _Address(_DEFAULT_SELECTOR[kind], SCOPE_GLOBAL, 0)
        value = ctypes.c_uint32(dev_id)
        st = self.ca.AudioObjectSetPropertyData(SYSTEM_OBJECT, ctypes.byref(addr), 0, None, ctypes.sizeof(value),
                                                ctypes.byref(value))
        if st != 0:
            raise CoreAudioError(f"could not set the default {kind} device to {dev_id} ({st})")
