"""Raw SendInput primitives that uiautomation cannot express.

uiautomation offers absolute clicks and instantaneous keystrokes. Games read raw
relative deltas and need a button held down for hundreds of milliseconds, so those
primitives live here instead of on top of uiautomation.
"""

from __future__ import annotations

import ctypes
import math
import time
from ctypes import wintypes

_ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x0400
KEYEVENTF_KEYUP = 0x0002

MAX_HOLD_MS = 10000
MAX_DRAG_STEPS = 80


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
_user32.SendInput.restype = wintypes.UINT
_user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
_user32.SetCursorPos.restype = wintypes.BOOL
_user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
_user32.GetCursorPos.restype = wintypes.BOOL
_user32.VkKeyScanW.argtypes = (wintypes.WCHAR,)
_user32.VkKeyScanW.restype = ctypes.c_short

_BUTTONS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}

_NAMED = {
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "win": 0x5B,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "capslock": 0x14,
    "numlock": 0x90,
}
_NAMED.update({f"f{i}": 0x6F + i for i in range(1, 13)})


def _send_mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> bool:
    inp = INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(dx, dy, data, flags, 0, 0)))
    return _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1


def _send_key(vk: int, flags: int) -> bool:
    inp = INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=KEYBDINPUT(vk, 0, flags, 0, 0)))
    return _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1


def resolve_vk(key: str) -> int:
    """Map a key name ('w', 'space', 'F5', '0x41') to a virtual-key code."""
    name = str(key).strip()
    if not name:
        raise ValueError("按键名不能为空")
    low = name.lower()
    if low in _NAMED:
        return _NAMED[low]
    if low.startswith("0x"):
        return int(low, 16)
    if name.isdigit() and len(name) <= 3:
        return int(name)
    if len(name) == 1:
        code = int(_user32.VkKeyScanW(name)) & 0xFF
        if code != 0xFF:
            return code
    raise ValueError(f"无法识别按键 {key!r}")


def cursor_pos() -> list[int]:
    point = wintypes.POINT()
    _user32.GetCursorPos(ctypes.byref(point))
    return [point.x, point.y]


def move_relative(dx: int, dy: int) -> dict:
    dx, dy = int(dx), int(dy)
    ok = _send_mouse(MOUSEEVENTF_MOVE, dx, dy)
    return {"ok": ok, "moved": [dx, dy], "relative": True, "cursor": cursor_pos()}


def move_to(x: int, y: int) -> dict:
    x, y = int(x), int(y)
    ok = bool(_user32.SetCursorPos(x, y))
    return {"ok": ok, "moved": [x, y], "relative": False, "cursor": cursor_pos()}


def mouse_click(
    button: str = "left",
    hold_ms: int = 0,
    x: int | None = None,
    y: int | None = None,
) -> dict:
    """Press a mouse button, optionally keeping it down, then release it."""
    name = str(button).strip().lower()
    flags = _BUTTONS.get(name)
    if flags is None:
        return {"ok": False, "error": f"不支持的鼠标键 {button!r}，可用 left/right/middle"}
    down, up = flags
    if x is not None and y is not None:
        _user32.SetCursorPos(int(x), int(y))
    held = max(0, min(int(hold_ms or 0), MAX_HOLD_MS))
    at = cursor_pos()
    pressed = _send_mouse(down)
    if held:
        time.sleep(held / 1000.0)
    released = _send_mouse(up)
    return {
        "ok": pressed and released,
        "button": name,
        "hold_ms": held,
        "at": at,
    }


def key_hold(key: str, hold_ms: int = 60) -> dict:
    """Press a key, keep it down for hold_ms, then release it."""
    try:
        vk = resolve_vk(key)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    held = max(0, min(int(hold_ms or 0), MAX_HOLD_MS))
    pressed = _send_key(vk, 0)
    if held:
        time.sleep(held / 1000.0)
    released = _send_key(vk, KEYEVENTF_KEYUP)
    return {"ok": pressed and released, "key": str(key), "vk": vk, "hold_ms": held}


def wheel(clicks: int, x: int | None = None, y: int | None = None) -> dict:
    if x is not None and y is not None:
        _user32.SetCursorPos(int(x), int(y))
    amount = (int(clicks) * 120) & 0xFFFFFFFF
    ok = _send_mouse(MOUSEEVENTF_WHEEL, 0, 0, amount)
    return {"ok": ok, "clicks": int(clicks), "at": cursor_pos()}


def wheel_axis(
    clicks: int,
    x: int | None = None,
    y: int | None = None,
    axis: str = "vertical",
) -> dict:
    """One notch is 120 units. Vertical: positive scrolls down. Horizontal: positive scrolls right."""
    horizontal = str(axis or "vertical").strip().lower() in ("h", "horizontal", "x")
    if x is not None and y is not None:
        _user32.SetCursorPos(int(x), int(y))
    amount = (int(clicks) * 120) & 0xFFFFFFFF
    ok = _send_mouse(MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL, 0, 0, amount)
    return {
        "ok": ok,
        "clicks": int(clicks),
        "axis": "horizontal" if horizontal else "vertical",
        "at": cursor_pos(),
    }


def button_down(button: str = "left") -> bool:
    """Press a mouse button and leave it down; pair with button_up."""
    flags = _BUTTONS.get(str(button).strip().lower())
    if flags is None:
        return False
    return _send_mouse(flags[0])


def button_up(button: str = "left") -> bool:
    """Release a button that button_down pressed."""
    flags = _BUTTONS.get(str(button).strip().lower())
    if flags is None:
        return False
    return _send_mouse(flags[1])


def drag(
    x0: int, y0: int, x1: int, y1: int, button: str = "left", steps: int = 0
) -> dict:
    """Press at the start point, move in a straight line, release at the end point.

    Every step is an absolute SetCursorPos: relative SendInput goes through the
    system pointer acceleration and the drop would not land where asked.
    """
    name = str(button).strip().lower()
    flags = _BUTTONS.get(name)
    if flags is None:
        return {"ok": False, "error": f"不支持的鼠标键 {button!r}，可用 left/right/middle"}
    down, up = flags
    x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
    distance = math.hypot(x1 - x0, y1 - y0)
    n = int(steps) if steps else max(6, min(MAX_DRAG_STEPS, int(distance // 12)))
    n = max(1, n)
    _user32.SetCursorPos(x0, y0)
    time.sleep(0.06)  # the control has to see the pointer arrive before the press
    pressed = _send_mouse(down)
    if not pressed:
        return {"ok": False, "error": "鼠标按下失败", "button": name}
    time.sleep(0.08)  # and register the press before anything starts moving
    moved = 0
    try:
        for i in range(1, n + 1):
            t = i / n
            if _user32.SetCursorPos(
                round(x0 + (x1 - x0) * t), round(y0 + (y1 - y0) * t)
            ):
                moved += 1
            time.sleep(0.012)
        time.sleep(0.06)  # settle on the drop target before letting go
    finally:
        released = _send_mouse(up)
    end = cursor_pos()
    return {
        "ok": pressed and released and moved > 0,
        "button": name,
        "from": [x0, y0],
        "to": [x1, y1],
        "steps": n,
        "cursor": end,
        "landed": abs(end[0] - x1) <= 2 and abs(end[1] - y1) <= 2,
    }
