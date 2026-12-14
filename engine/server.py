"""MCP stdio server: the plugin's entry point.

Protocol: newline-delimited JSON-RPC 2.0 on stdin/stdout. Diagnostics go to
stderr only, so stdout stays a clean channel.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import dispatch, postmsg, rawinput, uia_snap
from engine.macro import MacroStore, RECORDABLE
from engine.state import ScreenState

SERVER_NAME = "screen-agent"
SERVER_VERSION = "0.5.0"
PROTOCOL_VERSION = "2024-11-05"

STATE = ScreenState(monitor_index=int(os.environ.get("SCREEN_AGENT_MONITOR", "1")))
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
dispatch.set_verifier(STATE.confirm_action)
MACROS = MacroStore(lambda tool, tool_args: _run_tool(tool, tool_args), os.path.join(_ROOT, "macros"))

MODE_SCHEMA = {
    "type": "string",
    "enum": ["auto", "background", "foreground"],
    "description": (
        "auto=能后台就后台，实在不行才动真鼠标（默认）；"
        "background=绝不移动真实指针、绝不抢焦点，做不到就报错；"
        "foreground=强制真实鼠标键盘（游戏/画布/读原始输入的程序）"
    ),
}


def log(msg: str) -> None:
    sys.stderr.write(f"[screen-agent] {msg}\n")
    sys.stderr.flush()


TOOLS = [
    {
        "name": "screen_look",
        "description": (
            "读取一个窗口的可访问性树（控件名称/类型/位置/值/AutomationId/支持的 UIA 模式）"
            "和实时画面状态。这是『看屏幕』的主工具：不花图片开销，返回可寻址的元素列表。"
            "默认读当前前台窗口；给 hwnd 可以在不切前台的情况下读后台窗口。"
            "diff=true 时附带与上次读取的差异（新增/消失/值变化）。"
            "带 id= 的元素优先用 automationId 定位（跨快照稳定）；没有 id 的用 idx，"
            "idx 只对本次快照有效。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_lines": {"type": "integer", "description": "最多返回多少个元素，默认 120"},
                "hwnd": {"type": "integer", "description": "目标窗口句柄，省略则读前台窗口"},
                "depth": {"type": "integer", "description": "树最大深度，默认 12"},
                "max_elements": {"type": "integer", "description": "扫描元素上限，默认 260"},
                "menus": {"type": "boolean", "description": "是否把菜单/工具栏也纳入，默认 false"},
                "diff": {"type": "boolean", "description": "是否附带与上次快照的差异"},
            },
        },
    },
    {
        "name": "screen_windows",
        "description": (
            "列出所有可见的顶层窗口：hwnd、标题、类名、进程、位置、是否前台、是否最小化、"
            "是否 UWP（UWP 窗口会忽略后台投递的输入）。"
            "要在后台操作某个窗口时，先用它拿 hwnd，再传给 screen_look / screen_click。"
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "screen_wait",
        "description": (
            "等待界面变化。双通道：visual=画面像素变化，uia=焦点/结构事件（语义级，能区分"
            "『跳出新元素』和『只是画面闪了一下』），any=任一先到（默认）。"
            "会返回是哪条通道、以及 uia 通道下具体是什么变化。"
            "更可靠的做法是等条件而不是等像素：给 until_name / until_id / until_type"
            "（任一，可叠加 until_value / until_value_contains），它会反复读界面直到该元素出现；"
            "until_gone=true 则等到它消失。弹窗慢慢加载、加载中闪屏都不会误判。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout": {"type": "number", "description": "最长等待秒数，默认 10"},
                "min_ratio": {"type": "number", "description": "画面变化面积占比阈值，默认 0.004"},
                "source": {
                    "type": "string",
                    "enum": ["any", "uia", "visual"],
                    "description": "等哪条通道，默认 any",
                },
                "until_name": {"type": "string", "description": "等到名称包含这段文字的元素出现（until_gone 时消失）"},
                "until_id": {"type": "string", "description": "等到这个 automationId 的元素出现/消失"},
                "until_type": {"type": "string", "description": "等到这个类型的元素出现/消失，如 Button、Edit、Window"},
                "until_value": {"type": "string", "description": "还要等到它的值正好等于这个"},
                "until_value_contains": {"type": "string", "description": "还要等到它的值包含这段文字"},
                "until_gone": {"type": "boolean", "description": "true=等它消失；默认等它出现"},
                "hwnd": {"type": "integer", "description": "在哪个窗口里等，省略则前台窗口"},
            },
        },
    },
    {
        "name": "screen_frame",
        "description": (
            "取当前这一帧画面（JPEG）。只在可访问性树说不清时用，例如看图表、图片、画布、游戏画面。"
            "给 hwnd 则只截那个窗口（按窗口裁剪，不动前台）。"
            "给 rect=[x,y,w,h]（屏幕坐标，和 screen_look 里的位置一致）只截那一块："
            "小字看不清时用它，区域截图默认不缩小、质量更高。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_width": {"type": "integer", "description": "图片最大宽度；整屏默认 1440，给 hwnd/rect 时默认原尺寸"},
                "quality": {"type": "integer", "description": "JPEG 质量 30-90；整屏默认 80，给 hwnd/rect 时默认 88"},
                "hwnd": {"type": "integer", "description": "只截这个窗口，省略则整屏"},
                "rect": {"type": "array", "items": {"type": "integer"}, "description": "只截这一块 [x,y,w,h]（屏幕坐标）"},
            },
        },
    },
    {
        "name": "screen_click",
        "description": (
            "点击元素。优先 automationId（稳定），其次 screen_look 的 idx，最后才用坐标。"
            "通道自动选择：元素有 Invoke/Toggle/SelectionItem 模式就直接驱动控件；"
            "否则向目标窗口投递鼠标消息（后台，不动真指针）；只有目标是 UWP、"
            "或要按住(hold_ms)、或明确 mode=foreground 时才真的移动鼠标。"
            "返回里的 via / moved_pointer / need_foreground 就是实际用了哪条通道。"
            "后台点击后会核对界面是否真的变了，结果里 verified.changed 是结论；"
            "没观察到变化时，可以安全重复的目标会自动用真实鼠标再点一次（retried_with），"
            "发送/提交/删除/支付这类目标不自动重试，只给 hint。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "automationId": {"type": "string", "description": "元素的稳定 id，优先于 idx"},
                "idx": {"type": "integer", "description": "screen_look 返回的元素编号"},
                "x": {"type": "integer", "description": "屏幕坐标 X（没有 idx 时用）"},
                "y": {"type": "integer", "description": "屏幕坐标 Y（没有 idx 时用）"},
                "hwnd": {"type": "integer", "description": "后台操作的窗口句柄，省略则自动推断"},
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "description": "鼠标键，默认 left",
                },
                "hold_ms": {"type": "integer", "description": "按下后保持多少毫秒再松开，默认 0"},
                "mode": MODE_SCHEMA,
            },
        },
    },
    {
        "name": "screen_act",
        "description": (
            "用 UIA 模式精确操作控件，不模拟鼠标、不抢焦点，后台窗口也能操作。"
            "action: list(列出元素支持哪些模式和动作)/read(读值)/set_value(写值)/"
            "invoke(触发)/toggle(勾选)/expand/collapse/select/scroll_into_view。"
            "不确定该用哪个动作时先 list。set_value 必须给 value。定位用 automationId 或 idx。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list", "read", "set_value", "invoke", "toggle",
                        "expand", "collapse", "select", "scroll_into_view",
                    ],
                },
                "automationId": {"type": "string", "description": "元素的稳定 id，优先于 idx"},
                "idx": {"type": "integer", "description": "screen_look 返回的元素编号"},
                "value": {"type": "string", "description": "set_value 要写入的内容"},
                "mode": MODE_SCHEMA,
            },
            "required": ["action"],
        },
    },
    {
        "name": "screen_type",
        "description": (
            "输入文本。默认先清空再输入（replace=false 则追加）。"
            "通道自动选择：元素有 Value 模式就直接写值（不抢焦点）→ 向窗口投递 WM_CHAR"
            "（后台）→ 只有前两条都不行才真的敲键盘。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要输入的文本"},
                "automationId": {"type": "string", "description": "先聚焦这个元素，优先于 idx"},
                "idx": {"type": "integer", "description": "先聚焦这个元素编号，可省略"},
                "hwnd": {"type": "integer", "description": "后台操作的窗口句柄"},
                "replace": {"type": "boolean", "description": "是否先清空，默认 true"},
                "mode": MODE_SCHEMA,
            },
            "required": ["text"],
        },
    },
    {
        "name": "screen_move",
        "description": (
            "移动鼠标。给 dx/dy 走相对移动（游戏转视角用它，要转多少像素就写多少）；"
            "给 x/y 走绝对定位。相对移动本质上只能驱动真实指针，background 模式下会被拒绝。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dx": {"type": "integer", "description": "相对水平位移，正数向右"},
                "dy": {"type": "integer", "description": "相对垂直位移，正数向下"},
                "x": {"type": "integer", "description": "绝对坐标 X"},
                "y": {"type": "integer", "description": "绝对坐标 Y"},
                "mode": MODE_SCHEMA,
            },
        },
    },
    {
        "name": "screen_keys",
        "description": (
            "发送按键，语法同 uiautomation SendKeys，例如 {Ctrl}s、{Enter}、{Tab}；后台模式支持 ctrl+s 这种写法。"
            "有 hwnd 且不是前台窗口时优先投递按键（后台，不抢焦点）；"
            "需要按住一段时间（游戏里走路、挖方块）时给 hold_ms，这会强制真实输入。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {"type": "string"},
                "hold_ms": {"type": "integer", "description": "按住多少毫秒再松开，默认 0（瞬间按下松开）"},
                "hwnd": {"type": "integer", "description": "后台按键的目标窗口"},
                "mode": MODE_SCHEMA,
            },
            "required": ["keys"],
        },
    },
    {
        "name": "screen_scroll",
        "description": (
            "在指定位置滚动。clicks 正数向下/向右，负数向上/向左；axis=horizontal 走水平滚动。"
            "默认向该坐标所在窗口投递滚轮消息（不动真指针）；mode=foreground 才真的转滚轮。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "clicks": {"type": "integer"},
                "axis": {"type": "string", "enum": ["vertical", "horizontal"], "description": "滚动方向，默认 vertical"},
                "mode": MODE_SCHEMA,
            },
            "required": ["x", "y", "clicks"],
        },
    },
    {
        "name": "screen_drag",
        "description": (
            "按住 (x0,y0) 拖到 (x1,y1) 再松开。默认先向目标窗口投递拖拽消息（不移动真实指针），"
            "程序不认后台拖拽时结果里 verified.changed=false 并给 hint；"
            "mode=foreground 直接用真实鼠标拖（会把目标拉到前台、占用指针）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x0": {"type": "integer", "description": "起点 X"},
                "y0": {"type": "integer", "description": "起点 Y"},
                "x1": {"type": "integer", "description": "终点 X"},
                "y1": {"type": "integer", "description": "终点 Y"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "鼠标键，默认 left"},
                "steps": {"type": "integer", "description": "中间分几步移动，省略按距离自动"},
                "hwnd": {"type": "integer", "description": "目标窗口句柄，省略按起点推断"},
                "mode": MODE_SCHEMA,
            },
            "required": ["x0", "y0", "x1", "y1"],
        },
    },
    {
        "name": "screen_macro",
        "description": (
            "录制并回放一串操作。action=start 开始录制（name 可省，默认按时间命名），"
            "之后调用的点击/移动/输入/按键/滚动/拖拽/控件动作都会按顺序记下，action=stop 保存；"
            "action=replay 用 name 原样回放（speed 倍速），任一步没成功就停下并报告是第几步。"
            "录制时元素引用会换成稳定的 automationId（没有的记坐标），回放走同样的通道策略。"
            "另有 status / list / delete。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "stop", "status", "list", "delete", "replay"]},
                "name": {"type": "string", "description": "录制名称；start 可省，replay/delete 必填"},
                "speed": {"type": "number", "description": "回放倍速，默认 1"},
                "timeout": {"type": "number", "description": "回放最长秒数，默认 120"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "screen_focus",
        "description": "把标题包含指定文字的窗口切到前台。只在确实需要真实输入时才用，后台操作不需要它。",
        "inputSchema": {
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
        },
    },
    {
        "name": "screen_stats",
        "description": (
            "采集与事件通道统计：帧率、分辨率、距上次变化时间、事件订阅状态与计数、"
            "输入通道策略、以及本进程最近一次用过的通道。"
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text(payload) -> dict:
    if not isinstance(payload, str):
        payload = json.dumps(payload, ensure_ascii=False, indent=1)
    return {"content": [{"type": "text", "text": payload}]}


def _target(args: dict):
    idx = args.get("idx")
    idx = int(idx) if idx is not None else None
    aid = args.get("automationId") or None
    hwnd = int(args["hwnd"]) if args.get("hwnd") else 0
    snap = STATE.look(hwnd=hwnd) if hwnd else STATE.look()
    return uia_snap.resolve_target(snap, idx=idx, automation_id=aid)


def _run_tool(name: str, args: dict) -> dict:
    if name == "screen_look":
        hwnd = int(args.get("hwnd") or 0)
        return _text(
            STATE.render_look(
                max_lines=int(args.get("max_lines", 120)),
                hwnd=hwnd,
                max_nodes=int(args.get("max_elements", 260)),
                max_depth=int(args.get("depth", 12)),
                include_menus=bool(args.get("menus")),
                with_diff=bool(args.get("diff")),
            )
        )
    if name == "screen_windows":
        return _text(json.dumps(STATE.windows(), ensure_ascii=False, indent=1))
    if name == "screen_wait":
        until = {
            k: v for k, v in {
                "automationId": args.get("until_id"),
                "name_contains": args.get("until_name"),
                "type": args.get("until_type"),
                "value": args.get("until_value"),
                "value_contains": args.get("until_value_contains"),
                "gone": True if args.get("until_gone") else None,
            }.items()
            if v is not None and v != ""
        }
        if until:
            return _text(json.dumps(
                STATE.wait_until(until, timeout=float(args.get("timeout", 10)),
                                 hwnd=int(args.get("hwnd") or 0)),
                ensure_ascii=False))
        res = STATE.wait(
            timeout=float(args.get("timeout", 10)),
            min_ratio=float(args.get("min_ratio", 0.004)),
            source=str(args.get("source", "any")),
        )
        return _text(json.dumps(res, ensure_ascii=False))
    if name == "screen_frame":
        rect = None
        if args.get("hwnd"):
            rect = postmsg.window_rect(int(args["hwnd"]))
        elif isinstance(args.get("rect"), (list, tuple)) and len(args["rect"]) == 4:
            rect = tuple(int(v) for v in args["rect"])
        if rect is not None:
            # a region is asked for because small text matters: keep it 1:1 unless told otherwise
            max_width = int(args.get("max_width") or max(1440, rect[2]))
            quality = int(args.get("quality") or 88)
            data = STATE.capture.jpeg_rect(rect, max_width=max_width, quality=quality)
        else:
            data = STATE.capture.jpeg(max_width=int(args.get("max_width") or 1440),
                                      quality=int(args.get("quality") or 80))
        if data is None:
            return _text({"error": "还没有可用画面", "stats": STATE.capture.stats()})
        return {
            "content": [
                {"type": "text", "text": "当前画面："},
                {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/jpeg"},
            ]
        }
    if name == "screen_click":
        button = str(args.get("button") or "left")
        hold_ms = int(args.get("hold_ms") or 0)
        mode = args.get("mode")
        hwnd = int(args["hwnd"]) if args.get("hwnd") else None
        if args.get("automationId") or args.get("idx") is not None:
            el, err = _target(args)
            if el is None:
                return _text({"ok": False, "error": err})
            return _text(dispatch.click(element=el, button=button, hold_ms=hold_ms, mode=mode))
        if "x" in args and "y" in args:
            return _text(
                dispatch.click(x=int(args["x"]), y=int(args["y"]), hwnd=hwnd,
                               button=button, hold_ms=hold_ms, mode=mode)
            )
        return _text({"ok": False, "error": "需要 automationId、idx 或 x/y"})
    if name == "screen_move":
        if "dx" in args or "dy" in args:
            return _text(
                dispatch.move(dx=int(args.get("dx") or 0), dy=int(args.get("dy") or 0),
                              mode=args.get("mode"))
            )
        if "x" in args and "y" in args:
            return _text(
                dispatch.move(x=int(args["x"]), y=int(args["y"]), mode=args.get("mode"))
            )
        return _text({"ok": False, "error": "需要 dx/dy 或 x/y"})
    if name == "screen_act":
        el, err = _target(args)
        if el is None:
            return _text({"ok": False, "error": err})
        action = str(args.get("action", ""))
        if action.lower() == "list":
            pats = uia_snap.patterns_of(el)
            usable = sorted(
                a for a, p in uia_snap.ACTION_PATTERNS.items() if p in pats and a not in ("click", "press", "set", "setvalue")
            )
            return _text({
                "ok": True,
                "target": el.short(),
                "ref": el.ref(),
                "type": el.ctype,
                "patterns": pats,
                "actions": usable,
                "note": "有对应模式的动作可以在后台完成，不动鼠标也不抢焦点",
            })
        return _text(dispatch.act(el, action, args.get("value"), args.get("mode")))
    if name == "screen_type":
        el = None
        if args.get("automationId") or args.get("idx") is not None:
            el, err = _target(args)
            if el is None:
                return _text({"ok": False, "error": err})
        return _text(
            dispatch.type_text(
                args["text"], el,
                hwnd=int(args["hwnd"]) if args.get("hwnd") else None,
                mode=args.get("mode"),
                replace=bool(args.get("replace", True)),
            )
        )
    if name == "screen_keys":
        return _text(
            dispatch.keys(
                str(args["keys"]),
                hold_ms=int(args.get("hold_ms") or 0),
                hwnd=int(args["hwnd"]) if args.get("hwnd") else None,
                mode=args.get("mode"),
            )
        )
    if name == "screen_scroll":
        return _text(
            dispatch.scroll(int(args["x"]), int(args["y"]), int(args["clicks"]), args.get("mode"),
                            axis=args.get("axis") or "vertical")
        )
    if name == "screen_drag":
        if not all(k in args for k in ("x0", "y0", "x1", "y1")):
            return _text({"ok": False, "error": "需要 x0/y0/x1/y1"})
        return _text(
            dispatch.drag(
                int(args["x0"]), int(args["y0"]), int(args["x1"]), int(args["y1"]),
                button=str(args.get("button") or "left"),
                steps=int(args.get("steps") or 0),
                hwnd=int(args["hwnd"]) if args.get("hwnd") else None,
                mode=args.get("mode"),
            )
        )
    if name == "screen_macro":
        return _text(json.dumps(MACROS.handle(args), ensure_ascii=False, indent=1))
    if name == "screen_focus":
        return _text({"ok": uia_snap._activate_window(args["title"]), "title": args["title"]})
    if name == "screen_stats":
        return _text(
            json.dumps(
                {
                    "version": SERVER_VERSION,
                    "capture": STATE.capture.stats(),
                    "events": STATE.events_status(),
                    "policy": dispatch.policy(),
                    "elevated": postmsg.SELF_ELEVATED,
                    "macro": {"recording": MACROS.recording, "saved": len(MACROS.saved())},
                },
                ensure_ascii=False,
            )
        )
    return _text({"error": f"未知工具 {name}"})


def _record_args(name: str, args: dict) -> dict | None:
    """Arguments worth storing for a macro, or None when the call is not an action.

    `idx` only means something for the snapshot it came from, so it is replaced by
    the control's automationId when it has one, plus its centre so the replay can
    fall back to a positional click.
    """
    if name not in RECORDABLE:
        return None
    if name == "screen_act" and str(args.get("action", "")).lower() == "list":
        return None
    out = dict(args)
    if name in ("screen_click", "screen_type", "screen_act") and (
            args.get("automationId") or args.get("idx") is not None):
        try:
            el, _err = _target(args)
        except Exception:
            el = None
        if el is not None:
            out.pop("idx", None)
            cx, cy = el.center()
            if el.automation_id:
                out["automationId"] = el.automation_id
                if name == "screen_click":
                    out["x"], out["y"] = cx, cy
            elif name == "screen_click":
                out["x"], out["y"] = cx, cy
            elif name == "screen_type":
                # no stable id: click the spot first, then type into whatever has focus
                out["_click_first"] = [cx, cy]
            else:
                out["_unstable"] = True
    return out


def handle_tool(name: str, args: dict) -> dict:
    rec = _record_args(name, args) if MACROS.recording else None
    result = _run_tool(name, args)
    if rec is not None:
        try:
            MACROS.record(name, rec)
        except Exception as exc:
            log(f"macro record failed: {type(exc).__name__}: {exc}")
    return result


def respond(msg_id, result=None, error=None) -> None:
    payload = {"jsonrpc": "2.0"}
    if msg_id is not None:
        payload["id"] = msg_id
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    stats = STATE.start()
    log(f"started: {json.dumps(stats)}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method = msg.get("method")
        msg_id = msg.get("id")
        try:
            if method == "initialize":
                respond(
                    msg_id,
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                )
            elif method == "notifications/initialized":
                continue
            elif method == "ping":
                respond(msg_id, {})
            elif method == "tools/list":
                respond(msg_id, {"tools": TOOLS})
            elif method == "tools/call":
                params = msg.get("params") or {}
                respond(msg_id, handle_tool(params.get("name"), params.get("arguments") or {}))
            elif method is not None and msg_id is not None:
                respond(msg_id, error={"code": -32601, "message": f"unknown method {method}"})
        except Exception as exc:
            log(traceback.format_exc())
            if msg_id is not None:
                respond(msg_id, error={"code": -32000, "message": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    main()
