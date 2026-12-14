"""Glue: one place that owns the frame stream, the event subscription and snapshots."""

from __future__ import annotations

import time

from .capture import ScreenCapture
from . import postmsg, uia_snap
from .uia_events import UiaEvents, STRUCTURE_CHANGE
from .uia_snap import Snapshot, Element, diff_snapshots, resolve_target, snapshot_foreground


def _ident_match(e: Element, ident: dict) -> bool:
    """Do the cheap snapshot fields already satisfy the identity conditions?"""
    aid = ident.get("automationId")
    if aid and e.automation_id != str(aid):
        return False
    name = ident.get("name_contains")
    if name and str(name).lower() not in e.name.lower():
        return False
    ctype = ident.get("type")
    if ctype:
        want = str(ctype).lower().replace("control", "")
        if e.ctype.lower().replace("control", "") != want:
            return False
    return True


def _value_match(value: str, cond: dict) -> bool:
    exact = cond.get("value")
    if exact is not None and str(value).strip() == str(exact).strip():
        return True
    part = cond.get("value_contains")
    return part is not None and str(part) in str(value)


class ScreenState:
    def __init__(self, monitor_index: int = 1, cursor: bool = True):
        self.capture = ScreenCapture(monitor_index=monitor_index, cursor=cursor)
        self.events = UiaEvents()
        self._last: Snapshot | None = None
        self._prev: Snapshot | None = None
        self._last_hwnd = 0
        self._started = False

    def start(self) -> dict:
        if not self._started:
            self.capture.start()
            self.events.start()
            self._started = True
        return {**self.capture.stats(), "events": self.events.status()}

    def stop(self) -> None:
        self.events.stop()
        self.capture.stop()

    # ------------------------------------------------------------------ look
    def look(self, refresh: bool = True, hwnd: int = 0, max_nodes: int = 260,
             max_depth: int = 12, include_menus: bool = False) -> Snapshot:
        need = refresh or self._last is None or (hwnd and hwnd != self._last_hwnd)
        if need:
            self._prev = self._last
            self._last = snapshot_foreground(
                max_nodes=max_nodes, max_depth=max_depth, hwnd=hwnd,
                include_menus=include_menus,
            )
            self._last_hwnd = self._last.window_hwnd
        return self._last

    def windows(self) -> list[dict]:
        return postmsg.list_top_windows()

    def diff(self) -> dict:
        if self._last is None:
            return {"first": True, "added": 0, "removed": 0, "changed": 0}
        return diff_snapshots(self._prev, self._last)

    def element(self, idx: int) -> Element | None:
        return self._last.by_idx(idx) if self._last is not None else None

    def resolve(self, idx: int | None = None, automation_id: str | None = None):
        return resolve_target(self.look(), idx=idx, automation_id=automation_id)

    def render_look(self, max_lines: int = 120, hwnd: int = 0, max_nodes: int = 260,
                    max_depth: int = 12, include_menus: bool = False,
                    with_diff: bool = False) -> str:
        snap = self.look(hwnd=hwnd, max_nodes=max_nodes, max_depth=max_depth,
                         include_menus=include_menus)
        stats = self.capture.stats()
        ev = self.events.status()
        since = stats["since_change_seconds"]
        since_txt = f"{since}s" if since is not None else "—"
        head = [
            f"采集: {stats['fps']} fps, {stats['width']}x{stats['height']}, "
            f"距上次画面变化 {since_txt}"
            if stats["width"]
            else f"采集不可用: {stats['error']}",
            f"事件通道: {'已订阅' if ev['running'] else '未启动'} "
            f"焦点={ev['counts'].get('focus', 0)} 结构={ev['counts'].get('structure', 0)}"
            + (f" 错误={ev['error']}" if ev["error"] else ""),
            f"元素: {len(snap.elements)} 个" + ("（已截断）" if snap.truncated else ""),
        ]
        if with_diff:
            d = self.diff()
            head.append(
                f"较上次: +{d['added']} -{d['removed']} ~{d['changed']}"
                + ("（窗口标题变了）" if d.get("window_changed") else "")
            )
        return "\n".join(head) + "\n" + snap.render(max_lines=max_lines)

    # ------------------------------------------------------------------ wait
    def wait(
        self, timeout: float = 10.0, min_ratio: float = 0.004, source: str = "any"
    ) -> dict:
        """Wait for a change on either channel; `source` pins one channel."""
        source = (source or "any").lower()
        if source not in ("any", "uia", "visual"):
            return {"changed": False, "error": f"未知 source={source!r}"}

        start = time.perf_counter()
        self.events.drain()  # backlog does not count as a fresh change

        if source == "visual":
            result = self.capture.wait_for_change(start, timeout=timeout, min_ratio=min_ratio)
            result["source"] = "visual"
            return result

        while True:
            elapsed = time.perf_counter() - start
            events = self.events.drain()
            if events and source in ("any", "uia"):
                kinds: dict[str, int] = {}
                for ev in events:
                    kinds[ev["kind"]] = kinds.get(ev["kind"], 0) + 1
                recent = [
                    {"type": ev["kind"]} if ev["kind"] == "focus"
                    else {"type": "structure", "change": STRUCTURE_CHANGE.get(ev["change"], ev["change"])}
                    for ev in events[-12:]
                ]
                return {
                    "changed": True,
                    "source": "uia",
                    "waited": round(elapsed, 3),
                    "kinds": kinds,
                    "recent": recent,
                }
            if elapsed >= timeout:
                return {"changed": False, "waited": round(elapsed, 3), "source": source}
            if source == "uia":
                time.sleep(0.05)
                continue
            remaining = max(0.01, min(0.15, timeout - elapsed))
            result = self.capture.wait_for_change(start, timeout=remaining, min_ratio=min_ratio)
            if result.get("changed"):
                result["source"] = "visual"
                return result

    def events_summary(self) -> dict:
        return self.events.summary()

    # ---------------------------------------------------------------- confirm
    def confirm_action(
        self, mark: float, timeout: float = 0.8, ctx: dict | None = None
    ) -> dict:
        """Did anything actually happen after an action taken at `mark`?

        Any one of three signals counts: a UIA event anywhere, pixels changing
        inside the target window, or the clicked control's own toggle/selection
        state. A miss is only "nothing was seen", never proof that it failed.
        """
        ctx = ctx or {}
        # Events from other processes are chatter: only the target's own count.
        want_pid = postmsg.pid_of(ctx["hwnd"]) if ctx.get("hwnd") else None
        self.events.drain()  # backlog from before the action proves nothing
        deadline = time.perf_counter() + timeout
        while True:
            events = self.events.drain()
            if want_pid:
                events = [ev for ev in events if ev.get("pid") in (None, want_pid)]
            if events:
                return {"changed": True, "by": "uia"}
            region = self.capture.region_change(ctx.get("rect"), mark)
            if region["changed"]:
                return {
                    "changed": True,
                    "by": "visual",
                    "ratio": region["ratio"],
                    "cells": region["cells"],
                    "bbox": region["bbox"],
                }
            if time.perf_counter() >= deadline:
                break
            time.sleep(0.03)
        element = ctx.get("element")
        if element is not None:
            state = uia_snap.toggle_state(element)
            if state is not None and state != ctx.get("state_before"):
                return {"changed": True, "by": "state", "state": state}
        return {"changed": False, "by": None, "waited": round(time.perf_counter() - mark, 3)}

    # ------------------------------------------------------------ wait until
    def wait_until(self, cond: dict, timeout: float = 10.0, hwnd: int = 0) -> dict:
        """Block until an element matching `cond` shows up, or is gone.

        Re-reads the tree roughly every 100ms, so the caller waits on a fact
        ("the dialog is open", "the field says 完成") instead of on pixels.
        """
        ident = {k: cond[k] for k in ("automationId", "name_contains", "type") if cond.get(k)}
        if not ident:
            return {"met": False, "error": "条件至少要有 until_name / until_id / until_type 之一"}
        gone = bool(cond.get("gone"))
        want_value = cond.get("value") is not None or cond.get("value_contains") is not None
        start = time.perf_counter()
        checked = 0
        while True:
            try:
                snap = self.look(refresh=True, hwnd=hwnd)
            except Exception as exc:
                return {"met": False, "error": f"{type(exc).__name__}: {exc}"}
            checked += 1
            hit = None
            for e in snap.elements:
                if not _ident_match(e, ident):
                    continue
                value = None
                if want_value:
                    got = uia_snap.read_value(e)
                    if not got.get("ok") or not _value_match(got["value"], cond):
                        continue
                    value = got["value"]
                hit = (e, value)
                break
            elapsed = round(time.perf_counter() - start, 3)
            if gone and hit is None:
                return {"met": True, "gone": True, "waited": elapsed, "checked": checked,
                        "condition": cond}
            if hit is not None and not gone:
                e, value = hit
                out = {
                    "met": True,
                    "waited": elapsed,
                    "checked": checked,
                    "condition": cond,
                    "idx": e.idx,
                    "type": e.ctype,
                    "name": e.name,
                    "automationId": e.automation_id,
                    "rect": list(e.rect),
                }
                if want_value:
                    out["value"] = value
                return out
            if time.perf_counter() - start >= timeout:
                return {
                    "met": False,
                    "timed_out": True,
                    "waited": elapsed,
                    "checked": checked,
                    "last": {"window": snap.window_title, "elements": len(snap.elements)},
                    "condition": cond,
                    "hint": "超时：目标窗口里没有满足条件的元素",
                }
            time.sleep(0.08)

    def events_status(self) -> dict:
        return self.events.status()
