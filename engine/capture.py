"""Persistent screen capture built on Windows Graphics Capture (真持续流，不是截图轮询).

WGC hands us every composited frame the desktop produces. This module keeps the
newest full-size frame, a small grayscale thumbnail for cheap change detection,
and a rolling change timeline. Nothing here touches disk unless asked.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from windows_capture import Frame, InternalCaptureControl, WindowsCapture

THUMB_W, THUMB_H = 480, 300
# A finer grid (one cell per 2x2 px at 2880x1800) remembers WHEN each cell last
# changed, so a check can ask "did anything in this window change since t". On
# the coarse thumbnail a click that only turns over one digit in a status line
# moves too few points to see. The grid is refreshed at most every
# FINE_INTERVAL seconds: the per-cell map costs ~15 ms on a 2880x1800 screen.
FINE_W, FINE_H = 1440, 900
FINE_INTERVAL = 0.05
# fine cells that must differ before a region counts as changed, and the
# changed cells must span at least REGION_MIN_SPAN columns: a share-of-area
# rule does not work here (0.3% of a small window is less than one cell), and a
# blinking caret is 1-2 cells wide however tall the line is.
REGION_CHANGE_CELLS = 3
REGION_MIN_SPAN = 3


def _cursor_pos() -> tuple[int | None, int | None]:
    import ctypes
    from ctypes import wintypes

    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return None, None
    return pt.x, pt.y


def monitor_rect(index: int = 1) -> tuple[int, int, int, int]:
    """Screen-space rectangle of the Nth monitor (1-based, same order as capture)."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    found: list[tuple[int, int, int, int]] = []
    PROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )

    def _cb(hmon, _hdc, _rect, _data):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            found.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return True

    user32.EnumDisplayMonitors(None, None, PROC(_cb), 0)
    if 0 < index <= len(found):
        return found[index - 1]
    return found[0] if found else (0, 0, 0, 0)


@dataclass
class FrameStats:
    frames: int = 0
    started_at: float = field(default_factory=time.perf_counter)
    last_frame_at: float = 0.0
    last_change_at: float = 0.0
    last_change_ratio: float = 0.0
    width: int = 0
    height: int = 0
    error: str = ""

    @property
    def fps(self) -> float:
        span = self.last_frame_at - self.started_at
        return round((self.frames - 1) / span, 2) if self.frames > 1 and span > 0 else 0.0


class ScreenCapture:
    """Latest-frame holder fed by a Windows Graphics Capture worker thread."""

    def __init__(self, monitor_index: int = 1, cursor: bool = True, change_threshold: float = 0.004):
        self.monitor_index = monitor_index
        self._cursor = cursor
        self._change_threshold = change_threshold
        self._lock = threading.Lock()
        self._frame: np.ndarray | None = None
        self._thumb: np.ndarray | None = None
        self._prev_thumb: np.ndarray | None = None
        self._stats = FrameStats()
        self._changes: deque[tuple[float, float]] = deque(maxlen=256)
        # fine grid: per cell, the time it last changed (0 = never)
        self._tmap: np.ndarray | None = None
        self._prev_fine: np.ndarray | None = None
        self._fine_at = 0.0
        self._monitor: tuple[int, int, int, int] | None = None
        self._capture: WindowsCapture | None = None
        self._control: InternalCaptureControl | None = None
        self._thread_started = False

    # ---------------------------------------------------------------- control
    def start(self) -> "ScreenCapture":
        if self._thread_started:
            return self
        # draw_border=False hides the yellow "this screen is being captured" frame
        # that Windows 11 22H2+ paints around the monitor. The final attempt drops
        # the flag so capture still works on builds that reject it.
        attempts = [
            dict(
                cursor_capture=self._cursor,
                monitor_index=self.monitor_index,
                minimum_update_interval=16,
                draw_border=False,
            ),
            dict(
                cursor_capture=self._cursor,
                monitor_index=self.monitor_index,
                draw_border=False,
            ),
            dict(monitor_index=self.monitor_index, draw_border=False),
            dict(monitor_index=self.monitor_index),
        ]
        last_error: Exception | None = None
        for kwargs in attempts:
            try:
                cap = WindowsCapture(**kwargs)

                @cap.event
                def on_frame_arrived(frame: Frame, control: InternalCaptureControl):
                    self._on_frame(frame, control)

                @cap.event
                def on_closed():
                    with self._lock:
                        self._stats.error = "closed"

                self._capture = cap
                self._control = cap.start_free_threaded()
                self._thread_started = True
                break
            except Exception as exc:
                # Older capture stacks reject the minimum update interval outright.
                last_error = exc
                self._capture = None
                self._control = None
        if not self._thread_started:
            self._stats.error = f"{type(last_error).__name__}: {last_error}"
            return self
        # wait for the first frame so the caller sees a ready snapshot
        deadline = time.perf_counter() + 3.0
        while time.perf_counter() < deadline:
            with self._lock:
                if self._frame is not None or self._stats.error:
                    break
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        control = self._control
        if control is not None:
            try:
                control.stop()
            except Exception:
                pass
        self._thread_started = False

    # ------------------------------------------------------------------- frame
    def _fine_update(self, buf: np.ndarray, now: float) -> None:
        """Record, per fine cell, when it last changed. Caller holds the lock.

        The pointer is painted into the frame and its "busy" ring animates
        even when nothing happens, so the box around the pointer is ignored.
        """
        h, w = buf.shape[0], buf.shape[1]
        fy = max(1, h // FINE_H)
        fx = max(1, w // FINE_W)
        fine = buf[::fy, ::fx, :3].astype(np.int16)
        prev = self._prev_fine
        if prev is None or prev.shape != fine.shape or self._tmap is None:
            self._tmap = np.zeros(fine.shape[:2], dtype=np.float32)
        else:
            moved = np.abs(fine - prev).max(axis=2) > 18.0
            # Frames can pause (capture hiccup, lock screen, another tool). The
            # diff across such a gap cannot be attributed to any one moment, so
            # it is not stamped: otherwise a stalled stream would report the
            # whole window as "changed" the instant it resumes.
            if now - self._stats.last_frame_at > 0.25:
                moved[:] = False
            if moved.any():
                cx, cy = _cursor_pos()
                if cx is not None:
                    # the busy ring around the arrow reaches ~32 px above/left and
                    # ~96 px below/right of the hot spot at 200% scaling
                    moved[max(0, (cy - 32) // fy):max(0, (cy + 96) // fy),
                          max(0, (cx - 32) // fx):max(0, (cx + 96) // fx)] = False
                if moved.any():
                    self._tmap[moved] = now
        self._prev_fine = fine

    def _on_frame(self, frame: Frame, control: InternalCaptureControl) -> None:
        buf = np.asarray(frame.frame_buffer)
        if buf.ndim != 3 or buf.shape[2] != 4:
            return
        now = time.perf_counter()
        h, w = buf.shape[0], buf.shape[1]

        # cheap thumbnail: stride-sample the BGRA buffer down to a fixed grid
        sy = max(1, h // THUMB_H)
        sx = max(1, w // THUMB_W)
        thumb = buf[::sy, ::sx, :3].astype(np.int16)
        thumb = (thumb.sum(axis=2) / 3.0).astype(np.float32)

        with self._lock:
            prev = self._prev_thumb
            ratio = 0.0
            if prev is not None and prev.shape == thumb.shape:
                mask = np.abs(thumb - prev) > 18.0
                ratio = float(mask.mean())
            if now - self._fine_at >= FINE_INTERVAL:
                self._fine_at = now
                self._fine_update(buf, now)
            self._prev_thumb = thumb
            self._thumb = thumb.astype(np.uint8)
            self._frame = buf.copy()
            self._stats.frames += 1
            self._stats.last_frame_at = now
            self._stats.width = w
            self._stats.height = h
            self._stats.last_change_ratio = round(ratio, 5)
            if ratio >= self._change_threshold:
                self._stats.last_change_at = now
                self._changes.append((now, round(ratio, 4)))

    # ----------------------------------------------------------------- getters
    def snapshot(self) -> np.ndarray | None:
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    def thumbnail(self) -> np.ndarray | None:
        with self._lock:
            return None if self._thumb is None else self._thumb.copy()

    def stats(self) -> dict:
        with self._lock:
            s = self._stats
            return {
                "frames": s.frames,
                "fps": s.fps,
                "width": s.width,
                "height": s.height,
                "age_seconds": round(time.perf_counter() - s.last_frame_at, 3) if s.last_frame_at else None,
                "since_change_seconds": round(time.perf_counter() - s.last_change_at, 3) if s.last_change_at else None,
                "last_change_ratio": s.last_change_ratio,
                "error": s.error or None,
            }

    def changes_since(self, ts: float) -> list[dict]:
        with self._lock:
            return [{"at": round(t, 3), "ratio": r} for t, r in self._changes if t >= ts]

    def wait_for_change(self, since: float, timeout: float = 10.0, min_ratio: float = 0.004) -> dict:
        """Block until a frame differs from the state at `since`, or time out."""
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            with self._lock:
                hit = [(t, r) for t, r in self._changes if t > since and r >= min_ratio]
            if hit:
                t, r = hit[-1]
                return {"changed": True, "at": round(t, 3), "ratio": r, "waited": round(time.perf_counter() - since, 3)}
            time.sleep(0.03)
        return {"changed": False, "waited": round(time.perf_counter() - since, 3)}

    def region_change(
        self, rect: tuple[int, int, int, int] | None, since: float
    ) -> dict:
        """How much of a screen-space rectangle changed since `since`.

        The whole-screen threshold is far too coarse for a click that only
        lights up one button, so this reads the fine per-cell change times.
        `rect=None` checks the whole frame.
        """
        with self._lock:
            tmap = self._tmap
            if tmap is None:
                return {"changed": False, "ratio": 0.0, "cells": 0}
            th, tw = tmap.shape
            hit = tmap > since
            box = (0, 0, tw, th)
            if rect:
                mx, my, mw, mh = self.monitor_original
                x, y, w, h = rect
                if mw and mh:
                    x0 = max(0, min(tw - 1, int((x - mx) * tw / mw)))
                    y0 = max(0, min(th - 1, int((y - my) * th / mh)))
                    x1 = max(x0 + 1, min(tw, int((x + w - mx) * tw / mw)))
                    y1 = max(y0 + 1, min(th, int((y + h - my) * th / mh)))
                    box = (x0, y0, x1, y1)
            x0, y0, x1, y1 = box
            inside = hit[y0:y1, x0:x1]
            cells = int(inside.sum())
            ratio = float(inside.mean()) if inside.size else 0.0
            bbox = None
            if cells:
                ys, xs = np.nonzero(inside)
                mx, my, mw, mh = self.monitor_original
                sx = mw / tw if tw else 1.0
                sy = mh / th if th else 1.0
                bbox = (
                    int(mx + (x0 + xs.min()) * sx), int(my + (y0 + ys.min()) * sy),
                    int((xs.max() - xs.min() + 1) * sx), int((ys.max() - ys.min() + 1) * sy),
                )
                # a thin vertical strip is a caret, not a reaction
                if xs.max() - xs.min() + 1 < REGION_MIN_SPAN and ys.max() - ys.min() + 1 >= 4:
                    cells = 0
                    bbox = None
        return {
            "changed": cells >= REGION_CHANGE_CELLS,
            "ratio": round(ratio, 5),
            "cells": cells,
            "bbox": bbox,
        }

    # ------------------------------------------------------------------ encode
    def jpeg(self, max_width: int = 1440, quality: int = 70) -> bytes | None:
        frame = self.snapshot()
        if frame is None:
            return None
        return self._encode(frame, max_width, quality)

    def jpeg_rect(
        self, rect: tuple[int, int, int, int], max_width: int = 1440, quality: int = 70
    ) -> bytes | None:
        """Crop the live frame to a screen-space rectangle (one window).

        The frame is the monitor, so a window on another monitor or partly
        off-screen is clamped instead of failing.
        """
        frame = self.snapshot()
        if frame is None:
            return None
        mx, my, mw, mh = self.monitor_original
        x, y, w, h = rect
        # the decoded frame may be scaled relative to the monitor rectangle
        fh, fw = frame.shape[0], frame.shape[1]
        sx = fw / mw if mw else 1.0
        sy = fh / mh if mh else 1.0
        x0 = max(0, min(fw - 1, int((x - mx) * sx)))
        y0 = max(0, min(fh - 1, int((y - my) * sy)))
        x1 = max(x0 + 1, min(fw, int((x - mx + w) * sx)))
        y1 = max(y0 + 1, min(fh, int((y - my + h) * sy)))
        crop = frame[y0:y1, x0:x1]
        if crop.size == 0:
            return None
        return self._encode(crop, max_width, quality)

    @property
    def monitor_original(self) -> tuple[int, int, int, int]:
        if self._monitor is None:
            self._monitor = monitor_rect(self.monitor_index)
        return self._monitor

    def _encode(self, frame, max_width: int, quality: int) -> bytes:
        import io

        from PIL import Image

        img = Image.fromarray(frame[:, :, [2, 1, 0]])
        if img.width > max_width:
            ratio = max_width / img.width
            img = img.resize((max_width, int(img.height * ratio)), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality)
        return out.getvalue()
