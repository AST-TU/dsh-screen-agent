"""Which channel drives this action?

Three channels exist, ordered from least to most intrusive:

  uia          — UI Automation patterns. No pointer, no focus change (except the
                 control's own internal focus), works on background windows.
  postmessage  — posted mouse/key messages to one window. No pointer, no focus
                 change. Silently ignored by UWP/WinUI and by programs that read
                 the physical keyboard state.
  sendinput    — the real mouse and keyboard. Moves the system pointer, needs the
                 target to be foreground, and fights anything else driving the
                 desktop (a human, or a second tool).

The policy is: try the least intrusive channel that can actually work, and say
which one was used so the caller can reason about side effects instead of
guessing. `mode` pins the choice when the caller knows better:

  auto        (default) semantic UIA → posted messages → real input
  background  never touch the real pointer or steal focus; report what it cannot
              do instead of silently falling back
  foreground  always real input (games, canvas apps, anything reading raw input)

A posted click that the program ignored used to look exactly like a successful
one, so every click now reports `verified`: whether anything was seen to happen
(a UIA event, pixels changing inside the target window, or the control's own
toggle state). "Nothing seen" is not proof of failure, so auto mode repeats the
click with the real mouse only when that is safe — never for a target whose
name says a second click would hurt (send, submit, delete, pay…), and never
when the control under the point has changed in the meantime.

Windows started as administrator are off limits to a normal-privilege plugin:
the system drops the input before it arrives, so those are refused up front
with the reason instead of being reported as done.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass

from . import postmsg, rawinput, uia_snap

MODE_AUTO = "auto"
MODE_BACKGROUND = "background"
MODE_FOREGROUND = "foreground"
MODES = (MODE_AUTO, MODE_BACKGROUND, MODE_FOREGROUND)

# UIA patterns that make a click expressible without any mouse at all.
CLICK_PATTERNS = ("Invoke", "Toggle", "SelectionItem", "ExpandCollapse")

# A second click on one of these is worse than stopping to look, so a posted
# click that seemed to do nothing is reported instead of retried.
RISKY_WORDS = (
    "发送", "提交", "删除", "支付", "付款", "购买", "下单", "确认", "确定", "关闭", "退出",
    "卸载", "清空", "移除",
    "send", "submit", "delete", "remove", "pay", "purchase", "buy", "order",
    "confirm", "checkout", "uninstall",
)

# how long to watch for a reaction before calling a click "nothing seen"
VERIFY_TIMEOUT = 0.8

_verifier = None


def set_verifier(fn) -> None:
    """fn(mark, timeout, ctx) -> {"changed": bool|None, "by": str|None, ...}.

    The server installs this once the frame stream and the event queue exist.
    """
    global _verifier
    _verifier = fn


@dataclass
class Plan:
    channel: str          # uia | postmessage | sendinput | blocked
    op: str
    why: str
    need_foreground: bool = False
    moves_pointer: bool = False
    warn: str | None = None
    hwnd: int | None = None

    def as_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


def _mode(mode: str | None) -> str:
    m = (mode or MODE_AUTO).lower()
    return m if m in MODES else MODE_AUTO


def _hwnd(element=None, hwnd: int | None = None, x: int | None = None, y: int | None = None) -> int | None:
    if hwnd:
        return int(hwnd)
    if element is not None:
        got = uia_snap.top_hwnd(element)
        if got:
            return postmsg.root_window(int(got))
    if x is not None and y is not None:
        return postmsg.root_window(int(postmsg.user32.WindowFromPoint(postmsg.POINT(int(x), int(y)))))
    return None


def _background_ok(hwnd: int | None) -> tuple[bool, str]:
    """Can this window take posted input at all?"""
    if not hwnd:
        return False, "拿不到目标窗口句柄，无法后台投递"
    if not postmsg.is_alive(hwnd):
        return False, f"窗口 {hwnd} 已失效"
    block = _elevated_block(hwnd)
    if block:
        return False, block
    uwp, why = postmsg.is_uwp(hwnd)
    if uwp:
        return False, f"{why}，投递的消息会被忽略"
    return True, ""


def _elevated_block(hwnd: int | None) -> str:
    """Why input to this window will be dropped by the system; '' when it will not."""
    if not hwnd:
        return ""
    try:
        return postmsg.is_elevated_block(hwnd)
    except Exception:
        return ""


def _blocked(op: str, why: str, hwnd: int | None) -> Plan:
    return Plan("blocked", op, why,
                warn="这是管理员权限的窗口，以管理员身份重新启动 DSH 后才能操作它", hwnd=hwnd)


# ------------------------------------------------------------------ verify
def _now() -> float:
    return time.perf_counter()


def _confirm(mark: float, ctx: dict, timeout: float = VERIFY_TIMEOUT) -> dict:
    if _verifier is None:
        return {"checked": False, "changed": None}
    try:
        return {"checked": True, **_verifier(mark, timeout, ctx)}
    except Exception as exc:
        return {"checked": False, "changed": None, "error": f"{type(exc).__name__}: {exc}"}


def _label_at(element, x: int, y: int) -> str:
    """What sits at the click point right now; a change here means the UI moved."""
    if element is not None:
        return f"{element.ctype}|{element.name}"
    try:
        return uia_snap.name_at(x, y)
    except Exception:
        return ""


def _ctx(hwnd: int | None, element, x: int, y: int) -> dict:
    rect = None
    if hwnd:
        try:
            rect = postmsg.window_rect(int(hwnd))
        except Exception:
            rect = None
    if not rect and element is not None:
        rect = tuple(element.rect)
    return {
        "rect": rect,
        "hwnd": int(hwnd) if hwnd else None,
        "element": element,
        "state_before": uia_snap.toggle_state(element) if element is not None else None,
        "label": _label_at(element, x, y),
    }


def _risky(label: str) -> bool:
    low = (label or "").lower()
    return any(w in low for w in RISKY_WORDS)


def _retry_reason(verdict: dict, mode: str, hwnd: int | None) -> str:
    """Why the real mouse should try instead of the posted click; '' when it should not."""
    if verdict.get("changed") is not False:
        return ""
    if mode == MODE_BACKGROUND:
        return ""
    if hwnd and postmsg.is_iconic(hwnd):
        return ""
    return "后台点击后界面没有任何变化，改用真实鼠标再点一次"


def _retried(first: dict, verdict: dict, reason: str, hwnd: int | None, done: dict) -> dict:
    """Merge the outcome of the real-mouse retry with what the first attempt saw."""
    out = dict(done)
    out["retried_with"] = "sendinput"
    out["why"] = reason
    out["need_foreground"] = True
    out["moved_pointer"] = True
    out["first_attempt"] = {"via": first.get("via"), "verified": verdict}
    if not out.get("ok") and "error" not in out:
        out["error"] = "真实鼠标重试未送达"
    return out


# --------------------------------------------------------------------- plans
def plan_click(element=None, hwnd: int | None = None, x: int | None = None,
               y: int | None = None, button: str = "left", hold_ms: int = 0,
               mode: str | None = None) -> Plan:
    mode = _mode(mode)
    target_hwnd = _hwnd(element, hwnd, x, y)
    block = _elevated_block(target_hwnd)
    if block:
        return _blocked("click", block, target_hwnd)
    patterns = uia_snap.patterns_of(element) if element is not None else []
    if mode == MODE_FOREGROUND:
        return Plan("sendinput", "click", "mode=foreground：要求真实鼠标输入",
                    need_foreground=True, moves_pointer=True, hwnd=target_hwnd)

    # A held button or a right/middle click is a pointer gesture first: UIA has no
    # pattern for "press and hold", so only posted messages or real input qualify.
    gesture = bool(hold_ms) or button != "left"

    if not gesture and element is not None and any(p in patterns for p in CLICK_PATTERNS):
        used = next(p for p in CLICK_PATTERNS if p in patterns)
        return Plan("uia", "click", f"元素支持 {used} 模式，直接驱动控件，不碰鼠标",
                    hwnd=target_hwnd)

    ok, why = _background_ok(target_hwnd)
    if ok:
        return Plan("postmessage", "click",
                    "目标窗口可接收投递消息，后台点击，不移动真实指针", hwnd=target_hwnd)
    if mode == MODE_BACKGROUND:
        return Plan("blocked", "click", why,
                    warn="后台模式做不到，改用 mode=auto 或 foreground", hwnd=target_hwnd)
    return Plan("sendinput", "click", f"只能真实输入（{why or '需要指针手势'}）",
                need_foreground=True, moves_pointer=True, hwnd=target_hwnd)


def plan_move(relative: bool, mode: str | None = None) -> Plan:
    mode = _mode(mode)
    if relative:
        if mode == MODE_BACKGROUND:
            return Plan("blocked", "move", "相对移动只能靠真实指针，后台模式无法表达")
        return Plan("sendinput", "move", "相对位移（转视角/拖拽）必须驱动真实指针",
                    need_foreground=True, moves_pointer=True)
    if mode == MODE_FOREGROUND:
        return Plan("sendinput", "move", "mode=foreground：真实指针定位",
                    need_foreground=True, moves_pointer=True)
    return Plan("sendinput", "move", "绝对定位走真实指针", need_foreground=False, moves_pointer=True)


def plan_type(element=None, hwnd: int | None = None, mode: str | None = None,
              replace: bool = True) -> Plan:
    mode = _mode(mode)
    target_hwnd = _hwnd(element, hwnd)
    block = _elevated_block(target_hwnd)
    if block:
        return _blocked("type", block, target_hwnd)
    patterns = uia_snap.patterns_of(element) if element is not None else []
    if mode == MODE_FOREGROUND:
        return Plan("sendinput", "type", "mode=foreground：真实键盘输入",
                    need_foreground=True, moves_pointer=False, hwnd=target_hwnd)
    if element is not None and "Value" in patterns and replace:
        return Plan("uia", "type", "元素支持 Value 模式，直接写值，不抢焦点", hwnd=target_hwnd)
    ok, why = _background_ok(target_hwnd)
    if ok:
        return Plan("postmessage", "type", "后台投递 WM_CHAR，不抢焦点", hwnd=target_hwnd)
    if mode == MODE_BACKGROUND:
        return Plan("blocked", "type", why, warn="后台模式做不到，改用 mode=foreground",
                    hwnd=target_hwnd)
    return Plan("sendinput", "type", f"只能真实键盘输入（{why or '目标不支持后台键入'}）",
                need_foreground=True, moves_pointer=False, hwnd=target_hwnd)


def plan_keys(hwnd: int | None = None, mode: str | None = None, hold_ms: int = 0) -> Plan:
    mode = _mode(mode)
    block = _elevated_block(hwnd)
    if block:
        return _blocked("keys", block, hwnd)
    if hold_ms or mode == MODE_FOREGROUND:
        return Plan("sendinput", "keys", "按住或前台要求：真实键盘", need_foreground=True)
    ok, why = _background_ok(hwnd)
    if ok:
        return Plan("postmessage", "keys", "后台投递按键，不抢焦点", hwnd=hwnd)
    if mode == MODE_BACKGROUND:
        return Plan("blocked", "keys", why, warn="后台模式做不到，改用 mode=foreground")
    return Plan("sendinput", "keys", f"真实键盘（{why or '无后台窗口'}）", need_foreground=True)


def plan_scroll(hwnd: int | None = None, mode: str | None = None) -> Plan:
    mode = _mode(mode)
    block = _elevated_block(hwnd)
    if block:
        return _blocked("scroll", block, hwnd)
    if mode == MODE_FOREGROUND:
        return Plan("sendinput", "scroll", "mode=foreground：真实指针滚轮",
                    need_foreground=True, moves_pointer=True)
    ok, why = _background_ok(hwnd)
    if ok:
        return Plan("postmessage", "scroll", "后台投递滚轮消息，不移动真实指针", hwnd=hwnd)
    if mode == MODE_BACKGROUND:
        return Plan("blocked", "scroll", why, warn="后台模式做不到，改用 mode=foreground")
    return Plan("sendinput", "scroll", f"真实滚轮（{why or '无目标窗口'}）",
                need_foreground=True, moves_pointer=True)


def plan_drag(x0: int, y0: int, x1: int, y1: int, hwnd: int | None = None,
              mode: str | None = None) -> Plan:
    mode = _mode(mode)
    target_hwnd = _hwnd(None, hwnd, x0, y0)
    block = _elevated_block(target_hwnd)
    if block:
        return _blocked("drag", block, target_hwnd)
    if mode == MODE_FOREGROUND:
        return Plan("sendinput", "drag", "mode=foreground：真实鼠标拖拽",
                    need_foreground=True, moves_pointer=True, hwnd=target_hwnd)
    ok, why = _background_ok(target_hwnd)
    if ok:
        return Plan("postmessage", "drag",
                    "先向目标窗口投递拖拽消息（不移动真实指针）；程序不认时结果里会提示改 foreground",
                    hwnd=target_hwnd)
    if mode == MODE_BACKGROUND:
        return Plan("blocked", "drag", why, warn="后台模式做不到，改用 mode=auto 或 foreground",
                    hwnd=target_hwnd)
    return Plan("sendinput", "drag", f"只能真实鼠标拖拽（{why}）",
                need_foreground=True, moves_pointer=True, hwnd=target_hwnd)


def plan_act(action: str, element=None, mode: str | None = None) -> Plan:
    target_hwnd = _hwnd(element)
    block = _elevated_block(target_hwnd)
    if block:
        return _blocked(action, block, target_hwnd)
    patterns = uia_snap.patterns_of(element) if element is not None else []
    need = uia_snap.action_pattern(action)
    if need and need in patterns:
        return Plan("uia", action, f"元素支持 {need} 模式", hwnd=target_hwnd)
    if mode == MODE_BACKGROUND:
        return Plan("blocked", action, f"元素没有 {need or action} 模式", warn="改用 mode=auto")
    return Plan("uia", action, "尝试 UIA 模式；不支持时回落真实点击", hwnd=target_hwnd)


# ------------------------------------------------------------------ executors
def _finish(plan: Plan, payload: dict) -> dict:
    out = {"ok": bool(payload.get("ok")), "via": plan.channel, "why": plan.why}
    out.update({k: v for k, v in payload.items() if k != "ok"})
    out["need_foreground"] = plan.need_foreground
    out["moved_pointer"] = plan.moves_pointer
    if plan.warn:
        out["warn"] = plan.warn
    if plan.hwnd:
        out["hwnd"] = plan.hwnd
    if not out["ok"] and "error" not in out:
        out["error"] = "操作未送达"
    return out


def click(element=None, hwnd: int | None = None, x: int | None = None, y: int | None = None,
          button: str = "left", hold_ms: int = 0, mode: str | None = None,
          verify: bool = True) -> dict:
    plan = plan_click(element, hwnd, x, y, button, hold_ms, mode)
    if plan.channel == "blocked":
        return _finish(plan, {"ok": False, "error": plan.why})
    if element is not None:
        cx, cy = element.center()
        x = cx if x is None else x
        y = cy if y is None else y
    x, y = int(x), int(y)
    if plan.channel == "uia":
        ctx = _ctx(plan.hwnd, element, x, y)
        mark = _now()
        out = _finish(plan, uia_snap.click_element(element, allow_mouse=False))
        if verify and out.get("ok"):
            out["verified"] = _confirm(mark, ctx, 0.5)
        return out
    if plan.channel == "postmessage":
        ctx = _ctx(plan.hwnd, element, x, y)
        mark = _now()
        out = _finish(plan, postmsg.click(plan.hwnd or 0, x, y, button, hold_ms=hold_ms))
        # a press-and-hold shows its effect late (menus, drag); take it at face value
        if not (verify and out.get("ok")) or hold_ms:
            return out
        verdict = _confirm(mark, ctx)
        out["verified"] = verdict
        reason = _retry_reason(verdict, _mode(mode), plan.hwnd)
        if not reason:
            return out
        if _risky(ctx["label"]):
            out["hint"] = ("没有观察到任何界面变化。这个目标重复点击有风险，所以没有自动重试；"
                           "请重新读界面确认后再决定")
            return out
        # the UI may have moved on because the click did land (dialog closed…):
        # then a second click would hit something else, so stop here
        again = _label_at(element, x, y)
        if again != ctx["label"]:
            out["verified"] = {"checked": True, "changed": True, "by": "recheck",
                               "before": ctx["label"], "after": again}
            return out
        retry = Plan("sendinput", "click", reason, need_foreground=True, moves_pointer=True,
                     hwnd=plan.hwnd)
        mark2 = _now()
        done = _finish(retry, rawinput.mouse_click(button, 0, x, y))
        out = _retried(out, verdict, reason, plan.hwnd, done)
        if done.get("ok"):
            out["verified"] = _confirm(mark2, ctx, 0.5)
        return out
    return _finish(plan, rawinput.mouse_click(button, hold_ms, x, y))


def move(dx: int = 0, dy: int = 0, x: int | None = None, y: int | None = None,
         mode: str | None = None) -> dict:
    relative = x is None or y is None
    plan = plan_move(relative, mode)
    if plan.channel == "blocked":
        return _finish(plan, {"ok": False, "error": plan.why})
    if relative:
        return _finish(plan, rawinput.move_relative(dx, dy))
    return _finish(plan, rawinput.move_to(int(x), int(y)))


def type_text(value: str, element=None, hwnd: int | None = None,
              mode: str | None = None, replace: bool = True) -> dict:
    plan = plan_type(element, hwnd, mode, replace)
    if plan.channel == "blocked":
        return _finish(plan, {"ok": False, "error": plan.why})
    if plan.channel == "uia":
        pat = uia_snap.act_element(element, "set_value", value)
        if pat.get("ok"):
            return _finish(plan, pat)
        # Value pattern refused at call time: fall through to posted text.
        plan = Plan("postmessage", "type", "Value 模式写入被拒，改投递 WM_CHAR",
                    hwnd=plan.hwnd)
    if plan.channel == "postmessage":
        target = element.hwnd if (element is not None and getattr(element, "hwnd", 0)) else (plan.hwnd or 0)
        return _finish(plan, postmsg.text(target, value))
    return _finish(plan, uia_snap.type_text(value, element))


def keys(spec: str, hold_ms: int = 0, hwnd: int | None = None,
         mode: str | None = None) -> dict:
    plan = plan_keys(hwnd, mode, hold_ms)
    if plan.channel == "blocked":
        return _finish(plan, {"ok": False, "error": plan.why})
    if plan.channel == "postmessage":
        return _finish(plan, postmsg.keys(plan.hwnd or 0, spec))
    if hold_ms:
        key = spec.strip()
        if key.startswith("{") and key.endswith("}"):
            key = key[1:-1].strip()
        return _finish(plan, rawinput.key_hold(key, hold_ms))
    return _finish(plan, uia_snap.press_keys(spec))


def scroll(x: int, y: int, clicks: int, mode: str | None = None, axis: str = "vertical") -> dict:
    axis = "horizontal" if str(axis or "").lower().startswith("h") else "vertical"
    hwnd = _hwnd(None, None, x, y)
    plan = plan_scroll(hwnd, mode)
    if plan.channel == "blocked":
        return _finish(plan, {"ok": False, "error": plan.why})
    if plan.channel == "postmessage":
        return _finish(plan, postmsg.wheel(plan.hwnd or 0, int(x), int(y), int(clicks), axis=axis))
    return _finish(plan, rawinput.wheel_axis(int(clicks), int(x), int(y), axis=axis))


def drag(x0: int, y0: int, x1: int, y1: int, button: str = "left", steps: int = 0,
         hwnd: int | None = None, mode: str | None = None, verify: bool = True) -> dict:
    """Press at (x0,y0), move to (x1,y1), release. Real-mouse drags need the
    target in front; posted drags are tried first and reported when ignored."""
    x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
    plan = plan_drag(x0, y0, x1, y1, hwnd, mode)
    if plan.channel == "blocked":
        return _finish(plan, {"ok": False, "error": plan.why})
    if plan.channel == "postmessage":
        ctx = _ctx(plan.hwnd, None, x0, y0)
        mark = _now()
        out = _finish(plan, postmsg.drag(plan.hwnd or 0, x0, y0, x1, y1, button, steps or 12))
        if verify and out.get("ok"):
            out["verified"] = verdict = _confirm(mark, ctx)
            if verdict.get("changed") is False:
                out["hint"] = "目标窗口没有任何变化：这个程序多半不认后台拖拽，改用 mode=foreground 用真实鼠标拖"
        return out
    return _finish(plan, rawinput.drag(x0, y0, x1, y1, button, steps))


def act(element, action: str, value: str | None = None, mode: str | None = None) -> dict:
    plan = plan_act(action, element, mode)
    if plan.channel == "blocked":
        return _finish(plan, {"ok": False, "error": plan.why})
    return _finish(plan, uia_snap.act_element(element, action, value))


def policy() -> str:
    return (
        "通道优先级 uia > postmessage > sendinput："
        "能用控件模式就绝不动鼠标；"
        "动鼠标或抢焦点只在需要指针手势（按住/右键/相对移动/滚轮/拖拽）、"
        "目标程序忽略投递消息（UWP/WinUI）、或显式 mode=foreground 时才发生。"
        "后台点击后会核对界面是否真的变了（UIA 事件、窗口内像素、控件开关状态三者任一）；"
        "没有任何变化且目标可以安全重复时才自动用真实鼠标再点一次，"
        "发送/提交/删除/支付这类目标不自动重试，只报告。"
        "管理员权限的窗口在插件是普通权限时会被系统丢弃输入，直接报原因。"
    )
