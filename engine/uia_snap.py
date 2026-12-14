"""UI Automation tree reading and the actions that follow from it.

The accessibility tree is the cheapest possible "vision": it gives names, roles,
positions and enabled state without a single pixel or token spent on an image.
The live frame stream stays available for anything the tree cannot describe.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import uiautomation as auto

INTERACTIVE_TYPES = {
    "ButtonControl",
    "EditControl",
    "MenuItemControl",
    "ListItemControl",
    "TabItemControl",
    "HyperlinkControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ComboBoxControl",
    "SplitButtonControl",
    "TreeItemControl",
    "DocumentControl",
    "SliderControl",
    "SpinnerControl",
}


@dataclass
class Element:
    idx: int
    ctype: str
    name: str
    cls: str
    rect: tuple[int, int, int, int]
    enabled: bool
    keyboard_focusable: bool
    value: str = ""
    control: Any = None
    depth: int = 0
    automation_id: str = ""
    patterns: list[str] | None = None
    hwnd: int = 0

    @property
    def clickable(self) -> bool:
        return self.ctype in INTERACTIVE_TYPES and self.enabled

    @property
    def width(self) -> int:
        return self.rect[2]

    @property
    def height(self) -> int:
        return self.rect[3]

    def center(self) -> tuple[int, int]:
        x, y, w, h = self.rect
        return x + w // 2, y + h // 2

    def short(self) -> str:
        label = self.name or f"<{self.ctype.replace('Control', '')}>"
        return label if len(label) <= 60 else label[:57] + "..."

    def ref(self) -> str:
        """Stable human/agent-facing label: AutomationId when present."""
        return self.automation_id or f"idx{self.idx}"

    def pattern_list(self) -> list[str]:
        if self.patterns is None:
            self.patterns = patterns_of(self)
        return self.patterns


@dataclass
class Snapshot:
    at: float
    window_title: str
    window_class: str
    window_rect: tuple[int, int, int, int] | None
    elements: list[Element] = field(default_factory=list)
    truncated: bool = False
    window_hwnd: int = 0

    def by_idx(self, idx: int) -> Element | None:
        for e in self.elements:
            if e.idx == idx:
                return e
        return None

    def by_automation_id(self, automation_id: str) -> list[Element]:
        return [e for e in self.elements if e.automation_id and e.automation_id == automation_id]

    def render(self, max_lines: int = 120) -> str:
        lines = [f'窗口: "{self.window_title}" ({self.window_class}) hwnd={self.window_hwnd}']
        shown = 0
        for e in self.elements:
            if shown >= max_lines:
                lines.append(f"... 还有 {len(self.elements) - shown} 个元素未列出")
                break
            flags = "".join(
                [("可点" if e.clickable else ""), ("/可输入" if e.ctype == "EditControl" else "")]
            ).strip("/")
            extra = f" 值={e.value!r}" if e.value else ""
            aid = f" id={e.automation_id}" if e.automation_id else ""
            pats = e.patterns or []
            pat_txt = f" {{{','.join(pats[:4])}}}" if pats else ""
            lines.append(
                f'[{e.idx}] {e.ctype.replace("Control", "")} "{e.short()}"{aid}{pat_txt}{extra}'
                f" @({e.rect[0]},{e.rect[1]},{e.rect[2]}x{e.rect[3]}){' ' + flags if flags else ''}"
            )
            shown += 1
        return "\n".join(lines)


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _rect(control) -> tuple[int, int, int, int]:
    r = _safe(lambda: control.BoundingRectangle)
    if r is None:
        return (0, 0, 0, 0)
    return (int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top))


def _walk(control, depth: int, out: list[Element], ctx: dict) -> None:
    if len(out) >= ctx["max_nodes"] or depth > ctx["max_depth"]:
        ctx["truncated"] = True
        return
    children = _safe(lambda: control.GetChildren(), []) or []
    for child in children:
        if len(out) >= ctx["max_nodes"]:
            ctx["truncated"] = True
            return
        try:
            ctype = child.ControlTypeName
            name = (child.Name or "").strip()
            cls = child.ClassName or ""
            aid = _safe(lambda: (child.AutomationId or "").strip(), "") or ""
            rect = _rect(child)
            enabled = bool(_safe(lambda: child.IsEnabled, True))
            focusable = bool(_safe(lambda: child.IsKeyboardFocusable, False))
        except Exception:
            continue

        visible = rect[2] > 0 and rect[3] > 0
        interesting = bool(name) or ctype in INTERACTIVE_TYPES or bool(aid)
        if ctx.get("include_menus") and ctype in MENU_TYPES:
            interesting = True
        if visible and interesting:
            value = ""
            if ctype == "EditControl":
                v = _safe(lambda: child.GetValuePattern().Value, "")
                value = (v or "").strip()[:80]
            native_hwnd = _safe(lambda: int(child.NativeWindowHandle), 0) or ctx.get("hwnd", 0)
            out.append(
                Element(
                    idx=len(out),
                    ctype=ctype,
                    name=name,
                    cls=cls,
                    rect=rect,
                    enabled=enabled,
                    keyboard_focusable=focusable,
                    value=value,
                    control=child,
                    depth=depth,
                    automation_id=aid,
                    hwnd=native_hwnd,
                )
            )
        _walk(child, depth + 1, out, ctx)


def snapshot_foreground(
    max_nodes: int = 260,
    max_depth: int = 12,
    hwnd: int = 0,
    include_menus: bool = False,
) -> Snapshot:
    """Read one window's tree. `hwnd` targets a background window without
    activating it; the default reads whatever is in front."""
    if hwnd:
        win = _safe(lambda: auto.ControlFromHandle(hwnd))
        if win is None:
            raise RuntimeError(f"无法从 hwnd={hwnd} 取得控件")
        real_hwnd = int(hwnd)
    else:
        win = auto.GetForegroundControl()
        real_hwnd = _safe(lambda: int(win.NativeWindowHandle), 0) or 0
    title = _safe(lambda: win.Name, "") or ""
    cls = _safe(lambda: win.ClassName, "") or ""
    rect = _rect(win)
    elements: list[Element] = []
    ctx = {
        "max_nodes": max_nodes,
        "max_depth": max_depth,
        "truncated": False,
        "hwnd": real_hwnd,
        "include_menus": include_menus,
    }
    _walk(win, 0, elements, ctx)
    return Snapshot(
        at=time.perf_counter(),
        window_title=title,
        window_class=cls,
        window_rect=rect,
        elements=elements,
        truncated=ctx["truncated"],
        window_hwnd=real_hwnd,
    )


MENU_TYPES = {
    "MenuBarControl",
    "MenuControl",
    "MenuItemControl",
    "ToolBarControl",
    "PopupControl",
}


# --------------------------------------------------------------- capabilities
PATTERN_GETTERS = {
    "Invoke": "GetInvokePattern",
    "Toggle": "GetTogglePattern",
    "SelectionItem": "GetSelectionItemPattern",
    "ExpandCollapse": "GetExpandCollapsePattern",
    "Value": "GetValuePattern",
    "RangeValue": "GetRangeValuePattern",
    "ScrollItem": "GetScrollItemPattern",
    "Selection": "GetSelectionPattern",
    "Text": "GetTextPattern",
    "Transform": "GetTransformPattern",
    "Window": "GetWindowPattern",
    "LegacyIAccessible": "GetLegacyIAccessiblePattern",
}


def patterns_of(element: Element | None) -> list[str]:
    """Which UIA patterns this control actually supports, probed once.

    This is the desktop equivalent of cua's listActions: it tells the caller
    whether a click can be expressed as a pattern (safe, background) or needs a
    pointer. The probe costs a few COM calls, so it is cached on the element.
    """
    if element is None:
        return []
    if element.patterns is not None:
        return element.patterns
    ctrl = element.control
    found: list[str] = []
    if ctrl is not None:
        for name, getter in PATTERN_GETTERS.items():
            fn = getattr(ctrl, getter, None)
            if fn is None:
                continue
            try:
                if fn() is not None:
                    found.append(name)
            except Exception:
                continue
    element.patterns = found
    return found


ACTION_PATTERNS = {
    "invoke": "Invoke",
    "click": "Invoke",
    "press": "Invoke",
    "toggle": "Toggle",
    "select": "SelectionItem",
    "expand": "ExpandCollapse",
    "collapse": "ExpandCollapse",
    "set_value": "Value",
    "setvalue": "Value",
    "set": "Value",
    "read": "Value",
    "scroll_into_view": "ScrollItem",
}


def action_pattern(action: str) -> str | None:
    return ACTION_PATTERNS.get((action or "").lower())


def top_hwnd(element: Element | None) -> int | None:
    if element is None:
        return None
    if element.hwnd:
        return element.hwnd
    ctrl = element.control
    if ctrl is None:
        return None
    got = _safe(lambda: int(ctrl.NativeWindowHandle), 0) or 0
    return got or None


def diff_snapshots(old: Snapshot | None, new: Snapshot) -> dict:
    """What changed between two reads: added, removed and altered elements."""
    if old is None:
        return {"first": True, "added": len(new.elements)}

    def key(e: Element) -> str:
        return f"{e.ctype}|{e.name}|{e.automation_id}|{e.idx}"

    old_map = {key(e): e for e in old.elements}
    new_map = {key(e): e for e in new.elements}
    added = [e for k, e in new_map.items() if k not in old_map]
    removed = [e for k, e in old_map.items() if k not in new_map]
    changed = []
    for k, e in new_map.items():
        prev = old_map.get(k)
        if prev is None:
            continue
        if e.value != prev.value or e.rect != prev.rect:
            changed.append({
                "idx": e.idx,
                "name": e.short(),
                "value": e.value,
                "was": prev.value,
            })
    return {
        "window": new.window_title,
        "window_changed": old.window_title != new.window_title,
        "added": len(added),
        "removed": len(removed),
        "changed": len(changed),
        "added_elements": [{"idx": e.idx, "type": e.ctype.replace("Control", ""), "name": e.short()} for e in added[:20]],
        "removed_elements": [{"type": e.ctype.replace("Control", ""), "name": e.short()} for e in removed[:20]],
        "changed_elements": changed[:20],
    }


def resolve_target(
    snap: Snapshot, idx: int | None = None, automation_id: str | None = None
) -> tuple[Element | None, str | None]:
    """Pick exactly one element, preferring the stable AutomationId.

    Ambiguity is an error rather than a guess: acting on the wrong control in
    a real desktop is worse than refusing.
    """
    if automation_id:
        hits = snap.by_automation_id(automation_id)
        if not hits:
            return None, f"当前界面没有 AutomationId={automation_id!r} 的元素"
        if len(hits) > 1:
            return None, (
                f"AutomationId={automation_id!r} 匹配到 {len(hits)} 个元素 "
                f"(idx={[e.idx for e in hits]})，改用 idx 指定其中一个"
            )
        return hits[0], None
    if idx is None:
        return None, "需要 idx 或 automation_id"
    e = snap.by_idx(idx)
    if e is None:
        return None, f"当前界面没有 idx={idx} 的元素"
    return e, None


# --------------------------------------------------------------------- actions
auto.SetGlobalSearchTimeout(0.5)


def _activate_window(title: str) -> bool:
    """Bring the first top-level window whose title contains `title` forward."""
    root = auto.GetRootControl()
    for w in _safe(lambda: root.GetChildren(), []) or []:
        name = _safe(lambda: w.Name, "") or ""
        if title.lower() in name.lower():
            try:
                w.SetActive()
                w.SetFocus()
                return True
            except Exception:
                try:
                    w.Click(simulateMove=False)
                    return True
                except Exception:
                    return False
    return False


def click_element(element: Element, allow_mouse: bool = True) -> dict:
    """Click through a UIA pattern when the control has one.

    `allow_mouse=False` keeps the promise of the background channel: if no
    pattern fits, report it instead of silently falling back to a real click.
    """
    ctrl = element.control
    if ctrl is None:
        return {"ok": False, "error": "元素已失效，请重新读取界面"}
    if allow_mouse:
        try:
            ctrl.SetFocus()
        except Exception:
            pass
    for pattern_name in ("InvokePattern", "SelectionItemPattern", "TogglePattern"):
        try:
            pat = getattr(ctrl, f"Get{pattern_name}")()
            if pattern_name == "InvokePattern":
                pat.Invoke()
            elif pattern_name == "SelectionItemPattern":
                pat.Select()
            else:
                pat.Toggle()
            return {"ok": True, "via": pattern_name, "target": element.short()}
        except Exception:
            continue
    if not allow_mouse:
        return {
            "ok": False,
            "error": "该元素没有 Invoke/SelectionItem/Toggle 模式，后台模式不愿用真实点击",
            "target": element.short(),
            "patterns": patterns_of(element),
        }
    try:
        x, y = element.center()
        auto.Click(x, y)
        return {"ok": True, "via": "mouse", "target": element.short(), "at": [x, y]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def read_value(element: Element) -> dict:
    """Read the element's value/text through UIA patterns (no focus stealing)."""
    ctrl = element.control
    if ctrl is None:
        return {"ok": False, "error": "元素已失效，请重新读取界面"}
    for getter, reader in (
        ("GetValuePattern", lambda p: p.Value),
        ("GetTextPattern", lambda p: p.DocumentRange.GetText(4096)),
    ):
        try:
            pat = getattr(ctrl, getter)()
            value = reader(pat)
            if value is not None:
                return {"ok": True, "via": getter, "value": str(value)[:2000]}
        except Exception:
            continue
    return {"ok": False, "error": "该元素不支持 Value/Text 模式"}


def act_element(element: Element, action: str, value: str | None = None) -> dict:
    """Drive a control through its UIA pattern instead of simulated input."""
    ctrl = element.control
    if ctrl is None:
        return {"ok": False, "error": "元素已失效，请重新读取界面"}
    target = {"target": element.short(), "ref": element.ref()}
    action = action.lower()

    if action in ("invoke", "click", "press"):
        return {**click_element(element), **target}

    if action == "read":
        return {**read_value(element), **target}

    if action in ("set_value", "setvalue", "set"):
        if value is None:
            return {"ok": False, "error": "set_value 需要 value 参数", **target}
        try:
            ctrl.GetValuePattern().SetValue(value)
            return {"ok": True, "via": "ValuePattern", "value": value, **target}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", **target}

    if action == "toggle":
        try:
            ctrl.GetTogglePattern().Toggle()
            return {"ok": True, "via": "TogglePattern", **target}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", **target}

    if action in ("expand", "collapse"):
        try:
            pat = ctrl.GetExpandCollapsePattern()
            if action == "expand":
                pat.Expand()
            else:
                pat.Collapse()
            return {"ok": True, "via": "ExpandCollapsePattern", **target}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", **target}

    if action == "select":
        try:
            ctrl.GetSelectionItemPattern().Select()
            return {"ok": True, "via": "SelectionItemPattern", **target}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", **target}

    return {
        "ok": False,
        "error": f"未知 action={action!r}，可用: invoke/read/set_value/toggle/expand/collapse/select",
        **target,
    }


def type_text(text: str, element: Element | None = None) -> dict:
    try:
        if element is not None and element.control is not None:
            try:
                element.control.SetFocus()
            except Exception:
                try:
                    x, y = element.center()
                    auto.Click(x, y)
                except Exception:
                    pass
        auto.SendKeys("{Ctrl}a", waitTime=0.05)
        auto.SendKeys("{Delete}", waitTime=0.05)
        auto.SendKeys(text, waitTime=0.01)
        return {"ok": True, "typed": len(text)}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def press_keys(keys: str) -> dict:
    try:
        auto.SendKeys(keys, waitTime=0.05)
        return {"ok": True, "keys": keys}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def click_xy(x: int, y: int) -> dict:
    try:
        auto.Click(x, y)
        return {"ok": True, "at": [x, y]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def scroll(x: int, y: int, clicks: int) -> dict:
    try:
        auto.MoveTo(x, y)
        auto.WheelDown(abs(clicks)) if clicks > 0 else auto.WheelUp(abs(clicks))
        return {"ok": True, "at": [x, y], "clicks": clicks}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def toggle_state(element: Element | None):
    """Toggle/selection state of a control, or None when it has neither.

    This is what confirms a click that changes nothing visible but the state.
    """
    ctrl = element.control if element is not None else None
    if ctrl is None:
        return None
    state = _safe(lambda: int(ctrl.GetTogglePattern().ToggleState))
    if state is not None:
        return f"toggle:{state}"
    selected = _safe(lambda: bool(ctrl.GetSelectionItemPattern().IsSelected))
    if selected is not None:
        return f"selected:{selected}"
    return None


def name_at(x: int, y: int) -> str:
    """Name of the control under a screen point; '' when there is none."""
    return _safe(lambda: (auto.ControlFromPoint(int(x), int(y)).Name or "").strip(), "") or ""
