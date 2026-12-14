"""Background input: PostMessage to a specific window.

Nothing here touches the real pointer, the real cursor position or the
foreground window — that is the whole point. It is the channel cua-style tools
use so an agent can work while the human keeps using the machine.

Limits that are real and must not be papered over:
  * UWP / WinUI windows ignore posted mouse and key messages.
  * Programs that read the physical keyboard state (GetKeyboardState) may ignore
    posted key messages; posted WM_CHAR still lands in most edit controls.
  * A posted click is dispatched, not confirmed. Always re-read the UI after it.

So this channel is a fast, polite first attempt with a `dispatched` verdict, and
`engine.dispatch` falls back to real input when the target cannot take it.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ---------------------------------------------------------------- message ids
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010

BUTTONS = {
    "left": (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON),
    "right": (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON),
    "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON),
}

VK = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
}
for _i in range(1, 25):
    VK[f"f{_i}"] = 0x6F + _i

MODIFIERS = {"ctrl", "control", "shift", "alt", "win", "lwin", "rwin"}

class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.PostMessageW.restype = wintypes.BOOL
user32.ScreenToClient.argtypes = (wintypes.HWND, ctypes.POINTER(POINT))
user32.ScreenToClient.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(POINT))
user32.ClientToScreen.restype = wintypes.BOOL
user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(RECT))
user32.GetClientRect.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(RECT))
user32.GetWindowRect.restype = wintypes.BOOL
user32.WindowFromPoint.argtypes = (POINT,)
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetAncestor.restype = wintypes.HWND
user32.GetForegroundWindow.restype = wintypes.HWND
user32.IsWindow.argtypes = (wintypes.HWND,)
user32.IsWindow.restype = wintypes.BOOL

GA_ROOT = 2


def post(hwnd: int, msg: int, wparam: int = 0, lparam: int = 0) -> bool:
    return bool(user32.PostMessageW(wintypes.HWND(hwnd), msg, wintypes.WPARAM(wparam), wintypes.LPARAM(lparam)))


def _pack(x: int, y: int) -> int:
    return (int(y) << 16) | (int(x) & 0xFFFF)


def screen_to_client(hwnd: int, x: int, y: int) -> tuple[int, int]:
    pt = POINT(int(x), int(y))
    user32.ScreenToClient(wintypes.HWND(hwnd), ctypes.byref(pt))
    return pt.x, pt.y


def client_to_screen(hwnd: int, x: int, y: int) -> tuple[int, int]:
    pt = POINT(int(x), int(y))
    user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(pt))
    return pt.x, pt.y


def client_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = RECT()
    user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = RECT()
    user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def root_window(hwnd: int) -> int:
    root = user32.GetAncestor(wintypes.HWND(hwnd), GA_ROOT)
    return int(root or hwnd)


CWP_SKIPINVISIBLE = 0x0001


def target_at(hwnd: int, x: int, y: int) -> int:
    """真实的鼠标消息发给光标下最深的子控件，不是顶层窗口。投递时照此对齐。"""
    user32.ChildWindowFromPointEx.restype = wintypes.HWND
    user32.ChildWindowFromPointEx.argtypes = [wintypes.HWND, POINT, wintypes.UINT]
    current = root_window(hwnd)
    for _ in range(8):
        cx, cy = screen_to_client(current, x, y)
        child = user32.ChildWindowFromPointEx(
            wintypes.HWND(current), POINT(cx, cy), CWP_SKIPINVISIBLE
        )
        if not child or int(child) == current:
            break
        current = int(child)
    return current


def is_foreground(hwnd: int) -> bool:
    fg = user32.GetForegroundWindow()
    return bool(fg) and root_window(int(fg)) == root_window(int(hwnd))


def is_alive(hwnd: int) -> bool:
    return bool(user32.IsWindow(wintypes.HWND(int(hwnd))))


user32.IsIconic.argtypes = (wintypes.HWND,)


def is_iconic(hwnd: int | None) -> bool:
    """A minimized window can neither take a posted click nor receive the real pointer."""
    return bool(hwnd and user32.IsIconic(wintypes.HWND(int(hwnd))))


# ------------------------------------------------------------------- mouse
def move(hwnd: int, x: int, y: int, buttons: int = 0) -> dict:
    """Move the pointer *inside the target window's client area* without moving
    the real pointer. Coordinates are screen coordinates on input."""
    target = target_at(hwnd, x, y)
    cx, cy = screen_to_client(target, x, y)
    ok = post(target, WM_MOUSEMOVE, buttons, _pack(cx, cy))
    return {"ok": ok, "dispatched": ok, "client": [cx, cy]}


def click(hwnd: int, x: int, y: int, button: str = "left", double: bool = False,
          hold_ms: int = 0) -> dict:
    down_msg, up_msg, mk = BUTTONS.get(button, BUTTONS["left"])
    target = target_at(hwnd, x, y)
    cx, cy = screen_to_client(target, x, y)
    lp = _pack(cx, cy)
    ok_move = post(target, WM_MOUSEMOVE, 0, lp)
    ok_down = post(target, down_msg, mk, lp)
    if hold_ms:
        time.sleep(max(0, hold_ms) / 1000.0)
    if double:
        post(target, up_msg, 0, lp)
        post(target, WM_LBUTTONDBLCLK, mk, lp)
    ok_up = post(target, up_msg, 0, lp)
    return {
        "ok": bool(ok_down and ok_up),
        "dispatched": bool(ok_down and ok_up),
        "via": "postmessage",
        "client": [cx, cy],
        "target_hwnd": target,
        "moved_real_pointer": False,
        "note": "投递成功≠生效，操作后请重新读界面确认" + ("" if ok_move else "（WM_MOUSEMOVE 投递失败）"),
    }


def wheel(hwnd: int, x: int, y: int, clicks: int, axis: str = "vertical") -> dict:
    """Vertical: positive scrolls down. Horizontal: positive scrolls right.
    One notch is 120 units either way."""
    target = target_at(hwnd, x, y)
    sx, sy = x, y  # WM_MOUSEWHEEL carries screen coordinates
    delta = int(clicks) * 120
    horizontal = str(axis or "vertical").strip().lower() in ("h", "horizontal", "x")
    msg = WM_MOUSEHWHEEL if horizontal else WM_MOUSEWHEEL
    ok = post(target, msg, (delta & 0xFFFF) << 16, _pack(sx, sy))
    return {"ok": ok, "dispatched": ok, "via": "postmessage", "clicks": clicks,
            "axis": "horizontal" if horizontal else "vertical",
            "target_hwnd": target, "moved_real_pointer": False}


def drag(hwnd: int, x0: int, y0: int, x1: int, y1: int, button: str = "left",
         steps: int = 12) -> dict:
    """Posted press → straight-line moves with the button flag set → release.

    All messages go to the child window under the start point, which is the one
    that owns the drag in a Win32 control tree.
    """
    down_msg, up_msg, mk = BUTTONS.get(button, BUTTONS["left"])
    target = target_at(hwnd, x0, y0)
    cx0, cy0 = screen_to_client(target, x0, y0)
    cx1, cy1 = screen_to_client(target, x1, y1)
    post(target, WM_MOUSEMOVE, 0, _pack(cx0, cy0))
    ok_down = post(target, down_msg, mk, _pack(cx0, cy0))
    n = max(1, min(60, int(steps or 12)))
    moved = 0
    for i in range(1, n + 1):
        t = i / n
        px = round(cx0 + (cx1 - cx0) * t)
        py = round(cy0 + (cy1 - cy0) * t)
        if post(target, WM_MOUSEMOVE, mk, _pack(px, py)):
            moved += 1
        time.sleep(0.012)
    ok_up = post(target, up_msg, 0, _pack(cx1, cy1))
    return {
        "ok": bool(ok_down and ok_up),
        "dispatched": bool(ok_down and ok_up),
        "via": "postmessage",
        "button": button,
        "from": [x0, y0],
        "to": [x1, y1],
        "steps": n,
        "moves_posted": moved,
        "target_hwnd": target,
        "moved_real_pointer": False,
        "note": "投递成功≠生效，自绘界面常忽略后台拖拽，操作后请重新读界面确认",
    }


# ------------------------------------------------------------------ keyboard
def _key_lparam(vk: int, up: bool = False) -> int:
    scan = user32.MapVirtualKeyW(vk, 0) & 0xFF
    lp = 1 | (scan << 16)
    if up:
        lp |= (1 << 30) | (1 << 31)
    return lp


def _char_lparam() -> int:
    return 1


def key(hwnd: int, spec: str) -> dict:
    """Send one key chord, e.g. "enter", "ctrl+a", "shift+Tab", "f5"."""
    return keys(hwnd, spec)


def keys(hwnd: int, spec: str) -> dict:
    spec = (spec or "").strip()
    if not spec:
        return {"ok": False, "error": "keys 为空"}
    tokens = [t for t in spec.replace(" ", "").split("+") if t]
    if not tokens:
        return {"ok": False, "error": f"无法解析按键 {spec!r}"}

    mods = [t.lower() for t in tokens[:-1] if t.lower() in MODIFIERS]
    last = tokens[-1]
    low = last.lower()

    if low in VK:
        vk = VK[low]
    elif len(last) == 1:
        vk = user32.VkKeyScanW(ord(last)) & 0xFF
        if vk == 0xFF:
            vk = ord(last.upper())
    else:
        return {"ok": False, "error": f"未知按键名 {last!r}"}

    sent = 0
    for m in mods:
        if post(hwnd, WM_KEYDOWN, VK[m], _key_lparam(VK[m])):
            sent += 1
    ok_down = post(hwnd, WM_KEYDOWN, vk, _key_lparam(vk))
    # a printable character also needs WM_CHAR for edit controls to take it
    if len(last) == 1 and not mods:
        post(hwnd, WM_CHAR, ord(last), _char_lparam())
    ok_up = post(hwnd, WM_KEYUP, vk, _key_lparam(vk, up=True))
    for m in reversed(mods):
        post(hwnd, WM_KEYUP, VK[m], _key_lparam(VK[m], up=True))
    return {
        "ok": bool(ok_down and ok_up),
        "dispatched": bool(ok_down and ok_up),
        "via": "postmessage",
        "keys": spec,
        "modifiers": mods,
        "moved_real_pointer": False,
        "note": "后台按键：读取物理键盘状态的程序可能忽略；必要时改用 mode=foreground",
    }


ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = (wintypes.HWND,)
user32.IsIconic.restype = wintypes.BOOL
user32.EnumWindows.argtypes = (ENUM_PROC, wintypes.LPARAM)
user32.EnumWindows.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetWindowLongW.restype = ctypes.c_long

GWL_STYLE = -16
WS_CHILD = 0x40000000

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)


def title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(wintypes.HWND(int(hwnd)), buf, 512)
    return buf.value


def class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(wintypes.HWND(int(hwnd)), buf, 256)
    return buf.value


def pid_of(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
    return int(pid.value)


def process_name(hwnd: int) -> str:
    pid = pid_of(hwnd)
    if not pid:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1]
    finally:
        kernel32.CloseHandle(handle)
    return ""


def style(hwnd: int) -> int:
    return int(user32.GetWindowLongW(wintypes.HWND(int(hwnd)), GWL_STYLE))


def is_child(hwnd: int) -> bool:
    return bool(style(hwnd) & WS_CHILD)


# Windows that ignore posted input no matter what we send.
UWP_CLASSES = {
    "ApplicationFrameWindow",
    "Windows.UI.Core.CoreWindow",
    "Windows.UI.Input.InputSite.WindowClass",
    "WinUIDesktopWin32WindowClass",
    "Microsoft.UI.Content.DesktopChildSiteBridge",
}
UWP_PROCS = {"ApplicationFrameHost.exe", "WWAHost.exe", "SystemSettings.exe"}


def is_uwp(hwnd: int) -> tuple[bool, str]:
    """UWP/WinUI windows drop posted mouse and key messages."""
    cls = class_name(hwnd)
    if cls in UWP_CLASSES:
        return True, f"窗口类 {cls} 属于 UWP/WinUI"
    proc = process_name(hwnd)
    if proc in UWP_PROCS:
        return True, f"进程 {proc} 属于 UWP"
    return False, ""


TOKEN_QUERY = 0x0008
TokenElevation = 20

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
advapi32.OpenProcessToken.argtypes = (
    wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = (
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD))
advapi32.GetTokenInformation.restype = wintypes.BOOL
kernel32.GetCurrentProcess.restype = wintypes.HANDLE


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


def _token_is_elevated(process: int) -> tuple[bool | None, int]:
    """(elevated, winerror). elevated is None when the token could not be read."""
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        wintypes.HANDLE(int(process)), TOKEN_QUERY, ctypes.byref(token)
    ):
        return None, int(ctypes.get_last_error())
    try:
        info = TOKEN_ELEVATION()
        got = wintypes.DWORD(0)
        if not advapi32.GetTokenInformation(
            token, TokenElevation, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(got)
        ):
            return None, int(ctypes.get_last_error())
        return bool(info.TokenIsElevated), 0
    finally:
        kernel32.CloseHandle(token)


def process_is_elevated(pid: int) -> tuple[bool | None, int]:
    if not pid:
        return None, 0
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None, int(ctypes.get_last_error())
    try:
        return _token_is_elevated(int(handle))
    finally:
        kernel32.CloseHandle(handle)


SELF_ELEVATED = bool(_token_is_elevated(-1)[0])


def is_elevated_block(hwnd: int) -> str:
    """Why nothing this process sends will reach that window; '' when it will.

    Windows drops messages and injected input from a normal-privilege process
    to an administrator-privilege one, on every channel, so this is reported
    instead of retried with the real mouse.
    """
    if SELF_ELEVATED or not hwnd:
        return ""
    elevated, err = process_is_elevated(pid_of(hwnd))
    if elevated:
        return "目标窗口属于管理员权限的进程，本插件是普通权限，操作会被系统丢弃"
    if elevated is None and err == 5:
        return f"目标进程拒绝访问（错误 {err}），通常是系统或管理员权限进程，操作不会生效"
    return ""


def list_top_windows() -> list[dict]:
    out: list[dict] = []

    def _cb(hwnd, _lparam):
        try:
            h = int(hwnd)
            if not user32.IsWindowVisible(wintypes.HWND(h)):
                return True
            if is_child(h):
                return True
            name = title(h)
            if not name:
                return True
            x, y, w, hh = window_rect(h)
            if w <= 0 or hh <= 0:
                return True
            uwp, why = is_uwp(h)
            elevated, _err = process_is_elevated(pid_of(h))
            out.append({
                "hwnd": h,
                "title": name,
                "class": class_name(h),
                "process": process_name(h),
                "rect": [x, y, w, hh],
                "minimized": bool(user32.IsIconic(wintypes.HWND(h))),
                "foreground": is_foreground(h),
                "uwp": uwp,
                "uwp_reason": why or None,
                "elevated": elevated,
            })
        except Exception:
            pass
        return True

    user32.EnumWindows(ENUM_PROC(_cb), 0)
    out.sort(key=lambda w: (not w["foreground"], w["title"].lower()))
    return out


def text(hwnd: int, value: str) -> dict:
    """Post the text as WM_CHAR to the window (no focus change, no real typing)."""
    hwnd = editable_child(hwnd)
    ok = 0
    for ch in value:
        if ch == "\n":
            post(hwnd, WM_KEYDOWN, VK["enter"], _key_lparam(VK["enter"]))
            post(hwnd, WM_CHAR, 0x0D, _char_lparam())
            post(hwnd, WM_KEYUP, VK["enter"], _key_lparam(VK["enter"], up=True))
            ok += 1
            continue
        if ch == "\t":
            post(hwnd, WM_KEYDOWN, VK["tab"], _key_lparam(VK["tab"]))
            post(hwnd, WM_KEYUP, VK["tab"], _key_lparam(VK["tab"], up=True))
            ok += 1
            continue
        if post(hwnd, WM_CHAR, ord(ch), _char_lparam()):
            ok += 1
    return {
        "ok": ok > 0,
        "dispatched": ok > 0,
        "via": "postmessage",
        "chars": ok,
        "target_hwnd": hwnd,
        "moved_real_pointer": False,
        "note": "后台文本：只投递 WM_CHAR，输入法/快捷键类程序可能不认",
    }


EDIT_CLASS_HINTS = ("edit", "richedit", "textbox", "text area")

ENUM_CHILD_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def editable_child(hwnd: int) -> int:
    """往哪个子窗口投递 WM_CHAR：文本输入控件不一定就是顶层窗口。"""
    found: list[int] = []

    def _cb(h, _l):
        try:
            cls = class_name(h).lower()
            if any(k in cls for k in EDIT_CLASS_HINTS) and user32.IsWindowVisible(wintypes.HWND(h)):
                found.append(int(h))
        except Exception:
            pass
        return True

    user32.EnumChildWindows.argtypes = (wintypes.HWND, ENUM_CHILD_PROC, wintypes.LPARAM)
    user32.EnumChildWindows.restype = wintypes.BOOL
    user32.EnumChildWindows(wintypes.HWND(int(hwnd)), ENUM_CHILD_PROC(_cb), 0)
    return found[0] if found else hwnd
