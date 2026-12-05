"""Adapter B: Pure Windows UI Automation (UIA) listener for WeChat 4.x / 3.x.

Zero database or key dependency — suitable for standalone deployment on any Windows PC.
Scans visible session list items in the WeChat main window for unread badges & preview changes.
"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any

import psutil

from app.listeners.base import MessageListener
from app.models import IncomingMessage

_UNREAD_RE = re.compile(r"(?:(\d+)\s*条新消息|\[(\d+)条\])")
_GROUP_PREVIEW_RE = re.compile(r"^[^:\n]{1,24}:\s+.+")


class WeChatUIAListener(MessageListener):
    name = "uia"

    def __init__(
        self,
        window_titles: list[str] | None = None,
        *,
        process_names: list[str] | None = None,
        ignore_history_on_start: bool = True,
    ) -> None:
        self.window_titles = window_titles or ["微信", "WeChat"]
        self.process_names = process_names or ["Weixin.exe", "WeChat.exe"]
        self.ignore_history_on_start = ignore_history_on_start
        self._seen_signatures: dict[str, str] = {}
        self._last_sessions: list[dict[str, Any]] = []
        self._last_error: str = ""
        self._last_scan_ok: bool = False
        self._initialized = False

    def _wechat_pids(self) -> set[int]:
        wanted = {p.lower() for p in self.process_names}
        pids: set[int] = set()
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if (proc.info.get("name") or "").lower() in wanted:
                    pids.add(int(proc.info["pid"]))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return pids

    def _find_window(self) -> Any:
        try:
            import uiautomation as auto  # type: ignore
        except Exception as exc:
            self._last_error = f"uiautomation 模块不可用: {exc}"
            return None

        target_pids = self._wechat_pids()
        if not target_pids:
            self._last_error = f"未检测到运行中的微信进程 ({', '.join(self.process_names)})"
            return None

        root = auto.GetRootControl()
        for child in root.GetChildren():
            try:
                name = (child.Name or "").strip()
                cls = (child.ClassName or "").strip()
                pid = int(getattr(child, "ProcessId", 0) or 0)
                if pid not in target_pids:
                    continue
                if name in self.window_titles or "WeChatMainWnd" in cls or "Qt51514QWindowIcon" in cls:
                    return child
            except Exception:
                continue
        return None

    def _scan_session_items(self) -> list[dict[str, Any]]:
        self._last_scan_ok = False
        try:
            import uiautomation as auto  # type: ignore
        except Exception as exc:
            self._last_error = f"uiautomation 模块不可用: {exc}"
            return []

        try:
            with auto.UIAutomationInitializerInThread():
                win = self._find_window()
                if win is None:
                    if not self._last_error:
                        self._last_error = "未检测到可见的微信主窗口（如微信最小化到托盘，纯 UIA 模式需保持窗口未最小化）"
                    return []
                try:
                    rect = win.BoundingRectangle
                    if rect.width() <= 0 or rect.height() <= 0 or rect.left <= -10000:
                        self._last_error = "微信主窗口当前处于最小化状态，纯 UIA 监听需恢复窗口可见"
                        return []
                except Exception:
                    pass

                items: list[dict[str, Any]] = []
                title_counts: dict[str, int] = {}
                # Walk up to depth 6 looking for ListItem controls (works across WeChat 3.9 & 4.x Qt/UIA)
                stack = [(win, 0)]
                while stack and len(items) < 40:
                    ctrl, depth = stack.pop()
                    if depth > 6:
                        continue
                    try:
                        ctype = ctrl.ControlTypeName
                        cname = (ctrl.Name or "").strip()
                    except Exception:
                        continue
                    if ctype == "ListItemControl" and cname:
                        unread = 0
                        m = _UNREAD_RE.search(cname)
                        if m:
                            unread = int(m.group(1) or m.group(2) or 1)
                        lines = [ln.strip() for ln in cname.splitlines() if ln.strip()]
                        title = lines[0] if lines else cname
                        # Strip trailing unread badge wording from title
                        title_clean = _UNREAD_RE.sub("", title).strip()
                        preview = lines[-1] if len(lines) > 1 else ""
                        is_group = ("[有人@我]" in cname) or bool(_GROUP_PREVIEW_RE.match(preview))
                        norm_k = title_clean.lower()
                        title_counts[norm_k] = title_counts.get(norm_k, 0) + 1
                        occ = title_counts[norm_k]
                        cid = f"uia::{title_clean}" if occ == 1 else f"uia::{title_clean}#{occ}"
                        items.append(
                            {
                                "chat_id": cid,
                                "name": title_clean,
                                "is_group": is_group,
                                "unread": unread,
                                "last_message": preview[:200],
                                "raw_name": cname,
                            }
                        )
                        continue
                    try:
                        children = ctrl.GetChildren()
                        for ch in reversed(children):
                            stack.append((ch, depth + 1))
                    except Exception:
                        continue
                self._last_error = ""
                self._last_scan_ok = True
                self._last_sessions = items
                return items
        except Exception as exc:
            self._last_error = f"扫描微信 UIA 会话列表异常: {exc}"
            return []

    def initialize(self) -> None:
        items = self._scan_session_items()
        if not self._last_scan_ok:
            return
        if self.ignore_history_on_start:
            for item in items:
                sig = hashlib.sha1(item["raw_name"].encode("utf-8")).hexdigest()
                self._seen_signatures[item["chat_id"]] = sig
        self._initialized = True

    def poll(self) -> list[IncomingMessage]:
        if not self._initialized:
            self.initialize()
            return []
        items = self._scan_session_items()
        if not self._last_scan_ok:
            return []
        events: list[IncomingMessage] = []
        now = time.time()
        for item in items:
            cid = item["chat_id"]
            sig = hashlib.sha1(item["raw_name"].encode("utf-8")).hexdigest()
            prev = self._seen_signatures.get(cid)
            self._seen_signatures[cid] = sig
            if prev == sig:
                continue
            if item["unread"] <= 0:
                continue
            text = item["last_message"] or item["raw_name"]
            if "[有人@我]" in item["raw_name"] and "[有人@我]" not in text:
                text = f"@我 {text}"
            events.append(
                IncomingMessage(
                    chat_id=cid,
                    chat_title=item["name"],
                    sender=item["name"],
                    text=text,
                    timestamp=now,
                    is_group=bool(item.get("is_group")),
                    is_self=False,
                    msg_type="text",
                    source="uia",
                )
            )
        return events

    def list_sessions(self, limit: int = 30, query: str = "") -> list[dict[str, Any]]:
        items = self._scan_session_items() or self._last_sessions
        q = (query or "").strip().lower()
        out = [
            {
                "chat_id": it["chat_id"],
                "name": it["name"],
                "is_group": it["is_group"],
                "unread": it["unread"],
                "last_message": it["last_message"],
            }
            for it in items
            if not q or q in it["name"].lower()
        ]
        return out[:limit]

    def health(self) -> dict[str, Any]:
        try:
            import uiautomation as auto  # type: ignore

            with auto.UIAutomationInitializerInThread():
                win = self._find_window()
        except Exception as exc:
            self._last_error = f"UIA 监听探针异常: {exc}"
            win = None
        if win is None:
            return {
                "ok": False,
                "mode": self.name,
                "detail": self._last_error or "未找到微信桌面窗口",
                "tracked_sessions": len(self._seen_signatures),
            }
        return {
            "ok": not bool(self._last_error),
            "mode": self.name,
            "detail": self._last_error or "纯 UIA 桌面监听已连接微信主窗口（零数据库依赖）",
            "tracked_sessions": len(self._seen_signatures),
        }
