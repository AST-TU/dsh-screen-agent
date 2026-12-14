"""UIA event subscriptions on a dedicated COM thread.

Focus and structure changes arrive as callbacks instead of being polled, so the
agent learns *that* the interface changed, the moment it changes. The callbacks
record only the event kind and timestamp: touching UIA from inside a callback
risks deadlock, and the next snapshot is cheap enough to supply the detail.
"""

from __future__ import annotations

import ctypes
import queue
import threading
import time

TREESCOPE_SUBTREE = 7
QUEUE_LIMIT = 4000

# UIA StructureChangeType
STRUCTURE_CHANGE = {
    0: "child_added",
    1: "child_removed",
    2: "children_invalidated",
    3: "children_bulk_added",
    4: "children_bulk_removed",
    5: "children_reordered",
}


class _Recorder:
    """Collects callback hits into a bounded queue. No UIA calls inside."""

    def __init__(self, q: "queue.Queue", counts: dict):
        self._q = q
        self._counts = counts

    def push(self, kind: str, detail: int = -1, pid: int | None = None) -> None:
        self._counts[kind] = self._counts.get(kind, 0) + 1
        try:
            self._q.put_nowait(
                {"kind": kind, "change": detail, "pid": pid, "ts": round(time.perf_counter(), 3)}
            )
        except queue.Full:
            pass


class UiaEvents:
    """Background subscriber for UIA focus and structure change events."""

    def __init__(self) -> None:
        self._q: "queue.Queue" = queue.Queue(maxsize=QUEUE_LIMIT)
        self._counts: dict[str, int] = {}
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: str | None = None
        self._running = False

    # -------------------------------------------------------------- lifecycle
    def start(self, wait_seconds: float = 6.0) -> bool:
        if self._running:
            return True
        self._thread = threading.Thread(target=self._run, name="uia-events", daemon=True)
        self._thread.start()
        ok = self._ready.wait(wait_seconds)
        if not ok and self._error is None:
            self._error = "事件订阅线程启动超时"
        self._running = ok and self._error is None
        return self._running

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.5)

    # ----------------------------------------------------------------- read
    def drain(self) -> list[dict]:
        items = []
        while True:
            try:
                items.append(self._q.get_nowait())
            except queue.Empty:
                break
        return items

    def summary(self, limit: int = 20) -> dict:
        items = self.drain()
        if not items:
            return {"events": 0}
        kinds: dict[str, int] = {}
        for it in items:
            kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1
        shaped = []
        for it in items[-limit:]:
            if it["kind"] == "structure":
                shaped.append({"type": "structure", "change": STRUCTURE_CHANGE.get(it["change"], it["change"])})
            else:
                shaped.append({"type": it["kind"]})
        return {"events": len(items), "kinds": kinds, "recent": shaped}

    def status(self) -> dict:
        return {
            "running": self._running,
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "error": self._error,
            "counts": dict(self._counts),
            "pending": self._q.qsize(),
        }

    # ---------------------------------------------------------------- worker
    def _run(self) -> None:
        rec = _Recorder(self._q, self._counts)
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            core = comtypes.client.GetModule("UIAutomationCore.dll")

            class FocusHandler(comtypes.COMObject):
                _com_interfaces_ = [core.IUIAutomationFocusChangedEventHandler]

                def HandleFocusChangedEvent(self, sender):
                    rec.push("focus", -1, _pid(sender))
                    return 0

            class StructureHandler(comtypes.COMObject):
                _com_interfaces_ = [core.IUIAutomationStructureChangedEventHandler]

                def HandleStructureChangedEvent(self, sender, changeType, runtimeId):
                    rec.push("structure", int(changeType), _pid(sender))
                    return 0

            # A fresh client object: COM interface pointers do not cross
            # apartments, and the snapshot side owns its own instance.
            iuia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=core.IUIAutomation,
            )
            try:  # a hung provider must not hang the event thread
                iuia2 = iuia.QueryInterface(core.IUIAutomation2)
                iuia2.ConnectionTimeout = 3000
                iuia2.TransactionTimeout = 3000
            except Exception:
                pass
            # Which process changed is the one fact worth keeping: without it
            # every window's events look alike and verification cannot tell
            # the target's reaction from chatter elsewhere on the desktop.
            cache = iuia.CreateCacheRequest()
            cache.AddProperty(30002)  # UIA_ProcessIdPropertyId
            cache.TreeScope = 1  # TreeScope_Element

            def _pid(sender):
                try:
                    return int(sender.CachedProcessId)
                except Exception:
                    return None

            try:
                root = iuia.GetRootElement()
            except Exception:
                hwnd = ctypes.windll.user32.GetDesktopWindow()
                root = iuia.ElementFromHandle(ctypes.c_void_p(hwnd))

            focus = FocusHandler()
            struct = StructureHandler()
            fp = focus.QueryInterface(core.IUIAutomationFocusChangedEventHandler)
            sp = struct.QueryInterface(core.IUIAutomationStructureChangedEventHandler)

            iuia.AddFocusChangedEventHandler(cache, fp)
            iuia.AddStructureChangedEventHandler(root, TREESCOPE_SUBTREE, cache, sp)

            self._ready.set()
            while not self._stop.is_set():
                comtypes.client.PumpEvents(0.04)

            try:
                iuia.RemoveFocusChangedEventHandler(fp)
            except Exception:
                pass
            try:
                iuia.RemoveStructureChangedEventHandler(root, sp)
            except Exception:
                pass
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            self._ready.set()
