"""Record and replay tool calls.

A macro is the exact arguments of every action tool that ran while recording
was on, in order, with the gaps between them. Replay feeds the same arguments
back through the tool handler, so it goes through the same channel policy,
verification and error reporting as the original actions — nothing here
synthesises input itself.

Element references are normalised on record: `idx` only means something for the
snapshot it came from, so it is replaced by the control's automationId when it
has one, plus its centre so the replay can fall back to a positional click.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

NAME_RE = re.compile(r"^[\w\-\u4e00-\u9fff]{1,64}$")
RECORDABLE = ("screen_click", "screen_move", "screen_type", "screen_keys",
              "screen_scroll", "screen_drag", "screen_act")
# the most a replay ever waits between two steps, whatever the original gaps were
MAX_GAP = 1.5


def _payload(result) -> dict:
    """The JSON object inside an MCP text result."""
    if isinstance(result, dict) and result.get("content"):
        try:
            return json.loads(result["content"][0]["text"])
        except Exception:
            return {"ok": False, "error": "无法解析工具结果"}
    return result if isinstance(result, dict) else {"ok": False, "error": "工具没有返回结果"}


class MacroStore:
    def __init__(self, run_tool, root: str | Path) -> None:
        self._run = run_tool
        self._dir = Path(root)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._rec: dict | None = None
        self._replaying = False

    # ------------------------------------------------------------- recording
    @property
    def recording(self) -> bool:
        return self._rec is not None

    def record(self, tool: str, args: dict) -> None:
        """Add one step; ignored unless recording, and never while replaying."""
        if self._rec is None or self._replaying or tool not in RECORDABLE:
            return
        now = time.perf_counter()
        steps = self._rec["steps"]
        gap = 0 if not steps else int((now - self._rec["_last"]) * 1000)
        self._rec["_last"] = now
        steps.append({"tool": tool, "args": dict(args), "gap_ms": gap})

    def _save(self, rec: dict) -> Path:
        path = self._dir / f"{rec['name']}.json"
        body = {k: v for k, v in rec.items() if not k.startswith("_")}
        path.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        return path

    def _load(self, name: str) -> dict:
        path = self._dir / f"{name}.json"
        if not path.is_file():
            raise FileNotFoundError(name)
        return json.loads(path.read_text(encoding="utf-8"))

    def saved(self) -> list[dict]:
        out = []
        for path in sorted(self._dir.glob("*.json")):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            out.append({"name": rec.get("name", path.stem), "steps": len(rec.get("steps", [])),
                        "updated": rec.get("updated")})
        return out

    # --------------------------------------------------------------- replay
    def _replay_step(self, tool: str, args: dict) -> list[dict]:
        results = []
        if args.get("_unstable"):
            return [{"tool": tool, "ok": False,
                     "error": "这一步引用的控件没有稳定的 automationId，回放会找错元素；重新录制并优先选带 id 的控件"}]
        click_first = args.get("_click_first")
        if click_first:
            first = dict(args)
            first.pop("_click_first", None)
            res = self._run("screen_click", {"x": int(click_first[0]), "y": int(click_first[1]),
                                              "mode": args.get("mode"),
                                              **({"hwnd": args["hwnd"]} if args.get("hwnd") else {})})
            results.append({"tool": "screen_click", **_payload(res)})
            args = first
            time.sleep(0.15)
        res = self._run(tool, args)
        out = _payload(res)
        # an automationId that no longer resolves falls back to the recorded position
        if (tool == "screen_click" and not out.get("ok") and args.get("automationId")
                and args.get("x") is not None and args.get("y") is not None):
            fallback = {k: v for k, v in args.items() if k != "automationId"}
            res = self._run(tool, fallback)
            out = _payload(res)
            out["fallback"] = "xy"
        results.append({"tool": tool, **out})
        return results

    def replay(self, name: str, speed: float = 1.0, timeout: float = 120.0) -> dict:
        try:
            rec = self._load(name)
        except FileNotFoundError:
            return {"ok": False, "error": f"没有名为 {name!r} 的录制"}
        steps = rec.get("steps", [])
        if not steps:
            return {"ok": False, "error": "这段录制是空的"}
        if self._rec is not None:
            return {"ok": False, "error": "正在录制，先 stop 再回放"}
        try:
            speed = min(10.0, max(0.1, float(speed)))
        except (TypeError, ValueError):
            speed = 1.0
        self._replaying = True
        results: list[dict] = []
        started = time.perf_counter()
        stopped: str | None = None
        try:
            for i, step in enumerate(steps):
                if time.perf_counter() - started > timeout:
                    stopped = "timeout"
                    break
                gap = step.get("gap_ms", 0)
                if i and gap:
                    time.sleep(min(MAX_GAP, gap / 1000.0) / speed)
                try:
                    batch = self._replay_step(step["tool"], dict(step["args"]))
                except Exception as exc:
                    batch = [{"tool": step["tool"], "ok": False, "error": f"{type(exc).__name__}: {exc}"}]
                results.extend(batch)
                if not batch[-1].get("ok"):
                    stopped = "failed"
                    break
        finally:
            self._replaying = False
        out = {
            "ok": stopped is None,
            "name": name,
            "steps": len(steps),
            "done": sum(1 for r in results if r.get("ok")),
            "elapsed": round(time.perf_counter() - started, 2),
            "results": results,
        }
        if stopped == "failed":
            last = results[-1] if results else {}
            out["error"] = f"第 {len(results)} 步没有成功，已停止：{last.get('error') or last.get('why') or '未送达'}"
        elif stopped == "timeout":
            out["error"] = f"超过 {timeout:g} 秒未跑完，已停止"
        return out

    # --------------------------------------------------------------- handle
    def handle(self, args: dict) -> dict:
        action = str(args.get("action") or "status").lower()
        name = str(args.get("name") or "").strip()

        if action == "start":
            if self._rec is not None:
                return {"ok": False, "error": f"已经在录制 {self._rec['name']!r}，先 stop"}
            if not name:
                name = time.strftime("macro-%m%d-%H%M%S")
            if not NAME_RE.match(name):
                return {"ok": False, "error": "名称只能是 1-64 位的中英文、数字、下划线和短横线"}
            if (self._dir / f"{name}.json").exists():
                return {"ok": False, "error": f"已经有一段录制叫 {name!r}，换个名字或先 delete"}
            self._rec = {"name": name, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                         "steps": [], "_last": time.perf_counter()}
            return {"ok": True, "recording": name, "steps": 0,
                    "note": "接下来调用的点击/移动/输入/按键/滚动/拖拽/控件动作都会被记下，直到 action=stop"}

        if action == "stop":
            if self._rec is None:
                return {"ok": False, "error": "当前没有在录制"}
            rec, self._rec = self._rec, None
            if not rec["steps"]:
                return {"ok": False, "error": "录制是空的，没有保存", "name": rec["name"]}
            rec["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
            path = self._save(rec)
            return {"ok": True, "name": rec["name"], "steps": len(rec["steps"]),
                    "file": str(path)}

        if action == "status":
            if self._rec is None:
                return {"ok": True, "recording": None, "saved": self.saved()}
            return {"ok": True, "recording": self._rec["name"], "steps": len(self._rec["steps"])}

        if action == "list":
            return {"ok": True, "macros": self.saved()}

        if action == "delete":
            if not name:
                return {"ok": False, "error": "delete 需要name"}
            path = self._dir / f"{name}.json"
            if not path.is_file():
                return {"ok": False, "error": f"没有名为 {name!r} 的录制"}
            path.unlink()
            return {"ok": True, "deleted": name}

        if action == "replay":
            if not name:
                return {"ok": False, "error": "replay 需要name"}
            return self.replay(name, args.get("speed", 1.0), float(args.get("timeout", 120)))

        return {"ok": False, "error": f"未知操作 {action!r}，可用 start/stop/status/list/delete/replay"}
