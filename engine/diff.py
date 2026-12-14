"""两个快照之间的差异（界面变了什么）。

改动只报三类：新出现的元素、消失的元素、值变化的元素。用于 diff=true 的
screen_look，以及 screen_wait 的 uia 通道说明。
"""

from __future__ import annotations

import difflib


def _sig(item: dict) -> tuple:
    return (
        item.get("type") or "",
        item.get("name") or "",
        item.get("automationId") or "",
        item.get("class") or "",
    )


def _label(item: dict) -> str:
    name = (item.get("name") or "").strip().strip('"')
    if len(name) > 40:
        name = name[:40] + "…"
    return f"[{item.get('idx')}] {item.get('type', '')} {name!r}"


def capture(prev: dict | None, cur: dict, max_lines: int = 20) -> list[str]:
    """返回像 '新出现' / '消失' / '值变化' 的行。"""
    if not prev:
        return []
    old = {_sig(e): e for e in prev.get("elements", [])}
    new = {_sig(e): e for e in cur.get("elements", [])}
    lines: list[str] = []
    for sig, e in new.items():
        if sig not in old:
            lines.append(f"新出现  {_label(e)}")
    for sig, e in old.items():
        if sig not in new:
            lines.append(f"消失    {_label(e)}")
    for sig, e in new.items():
        if sig in old and (old[sig].get("value") or "") != (e.get("value") or ""):
            lines.append(
                f"值变化  {_label(e)}: {old[sig].get('value', '')!r} → {e.get('value', '')!r}"
            )
    if len(lines) > max_lines:
        extra = len(lines) - max_lines
        lines = lines[:max_lines] + [f"…另有 {extra} 处变化"]
    return lines


def text_diff(a: str, b: str) -> str:
    """文本层面差异，留给将来做取值对比用。"""
    return "\n".join(
        difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=1)
    )
