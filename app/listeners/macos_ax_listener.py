"""Adapter B (macOS): Pure macOS Accessibility (JXA / System Events) listener for WeChat 4.x / 3.x.

Zero database or key dependency — suitable for standalone deployment on any Mac.
Scans visible left-pane session list rows in WeChat's main window for unread badges & preview changes.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from typing import Any

import psutil

from app.listeners.base import MessageListener
from app.models import IncomingMessage

_UNREAD_RE = re.compile(r"(?:(\d+)\s*条新消息|\[(\d+)条\]|(\d+)\s+unread)", re.IGNORECASE)
_GROUP_PREVIEW_RE = re.compile(r"^[^:\n]{1,24}:\s+.+")


def _jxa_scan_sessions_script(proc_name: str) -> str:
    safe_proc = json.dumps(proc_name)
    return f"""
(function() {{
  try {{
    var se = Application("System Events");
    var procs = se.processes.whose({{name: {safe_proc}}})();
    if (!procs || procs.length === 0) {{
      return JSON.stringify({{ok: false, reason: "process_not_found", items: []}});
    }}
    var p = procs[0];
    var wins = p.windows();
    if (!wins || wins.length === 0) {{
      return JSON.stringify({{ok: false, reason: "window_hidden", items: []}});
    }}
    var w = wins[0];
    var pos = w.position();
    var sz = w.size();
    var wx = pos[0], wy = pos[1], ww = sz[0], wh = sz[1];
    if (ww <= 100 || wh <= 100) {{
      return JSON.stringify({{ok: false, reason: "window_minimized", items: []}});
    }}
    var leftMaxX = wx + ww * 0.42;
    var items = [];
    var seen = {{}};
    var elems = [];
    try {{ elems = w.entireContents(); }} catch (e) {{ elems = []; }}
    var limit = Math.min(elems.length, 450);
    for (var i = 0; i < limit && items.length < 40; i++) {{
      var el = elems[i];
      try {{
        var role = String(el.role() || "");
        if (role !== "AXRow" && role !== "AXCell" && role !== "AXGroup") continue;
        var ep = el.position();
        if (!ep || ep.length < 2 || ep[0] > leftMaxX || ep[1] < wy + 40) continue;
        var texts = [];
        try {{
          var kids = el.entireContents();
          var kLim = Math.min(kids.length, 16);
          for (var j = 0; j < kLim; j++) {{
            try {{
              var k = kids[j];
              var kr = String(k.role() || "");
              if (kr === "AXStaticText" || kr === "AXButton" || kr === "AXImage") {{
                var v = "";
                try {{ v = String(k.value() || "").trim(); }} catch (e) {{}}
                if (!v) {{ try {{ v = String(k.title() || "").trim(); }} catch (e) {{}} }}
                if (!v) {{ try {{ v = String(k.description() || "").trim(); }} catch (e) {{}} }}
                if (v && texts.indexOf(v) === -1) texts.push(v);
              }}
            }} catch (e) {{}}
          }}
        }} catch (e) {{}}
        if (texts.length < 2) continue;
        var raw = texts.join("\\n");
        if (seen[raw]) continue;
        seen[raw] = true;
        items.push({{raw: raw, parts: texts}});
      }} catch (e) {{}}
    }}
    return JSON.stringify({{ok: true, items: items}});
  }} catch (err) {{
    return JSON.stringify({{ok: false, reason: "ax_error", error: String(err), items: []}});
  }}
}})();
"""


class WeChatMacOSAXListener(MessageListener):
    name = "uia"  # Unified desktop-scan mode identifier across Windows & macOS

    def __init__(
        self,
        *,
        process_names: list[str] | None = None,
        ignore_history_on_start: bool = True,
    ) -> None:
        self.process_names = process_names or ["WeChat", "Weixin"]
        self.ignore_history_on_start = ignore_history_on_start
        self._seen_signatures: dict[str, str] = {}
        self._last_sessions: list[dict[str, Any]] = []
        self._last_error: str = ""
        self._last_scan_ok: bool = False
        self._initialized = False

    def _effective_process_names(self) -> list[str]:
        names: list[str] = []
        for p in self.process_names:
            stem = p[:-4] if p.lower().endswith(".exe") else p
            if stem and stem not in names:
                names.append(stem)
        for d in ("WeChat", "Weixin"):
            if d not in names:
                names.append(d)
        return names

    def _find_process_name(self) -> str | None:
        wanted = {p.lower() for p in self._effective_process_names()}
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pname = (proc.info.get("name") or "").strip()
                if pname.lower() in wanted:
                    return pname
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return None

    def _run_jxa_scan(self, proc_name: str) -> dict[str, Any]:
        if sys.platform != "darwin":
            return {"ok": False, "reason": "not_macos", "error": "仅支持在 macOS 运行", "items": []}
        try:
            proc = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", _jxa_scan_sessions_script(proc_name)],
                capture_output=True,
                text=True,
                timeout=8.0,
                encoding="utf-8",
                errors="replace",
            )
        except Exception as exc:
            return {"ok": False, "reason": "exec_error", "error": str(exc), "items": []}
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            if "assistive" in err.lower() or "-1719" in err or "-25211" in err:
                return {
                    "ok": False,
                    "reason": "accessibility_denied",
                    "error": "尚未授予 macOS「辅助功能」权限，请前往 系统设置 → 隐私与安全性 → 辅助功能，勾选当前终端/Python",
                    "items": [],
                }
            return {"ok": False, "reason": "osascript_failed", "error": err, "items": []}
        try:
            return json.loads((proc.stdout or "").strip())
        except json.JSONDecodeError:
            return {"ok": False, "reason": "bad_json", "error": (proc.stdout or "")[:120], "items": []}

    @staticmethod
    def parse_raw_session_items(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for entry in raw_items:
            raw = str(entry.get("raw") or "").strip()
            parts = [str(x).strip() for x in (entry.get("parts") or []) if str(x).strip()]
            if not parts and raw:
                parts = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            if not parts:
                continue

            unread = 0
            m = _UNREAD_RE.search(raw)
            if m:
                unread = int(m.group(1) or m.group(2) or m.group(3) or 1)
            else:
                # Standalone numeric badge element in row (e.g. ["Alex", "2", "你好"])
                for p in parts[1:]:
                    if p.isdigit() and 1 <= int(p) <= 999:
                        unread = int(p)
                        break

            title_clean = _UNREAD_RE.sub("", parts[0]).strip()
            if not title_clean:
                continue
            cid = f"macax::{title_clean}"
            if cid in seen_ids:
                continue
            seen_ids.add(cid)

            non_badge_parts = [p for p in parts[1:] if not p.isdigit() and not _UNREAD_RE.fullmatch(p)]
            preview = non_badge_parts[-1] if non_badge_parts else ""
            is_group = ("[有人@我]" in raw) or bool(_GROUP_PREVIEW_RE.match(preview))
            parsed.append(
                {
                    "chat_id": cid,
                    "name": title_clean,
                    "is_group": is_group,
                    "unread": unread,
                    "last_message": preview[:200],
                    "raw_name": raw,
                }
            )
        return parsed

    def _scan_session_items(self) -> list[dict[str, Any]]:
        self._last_scan_ok = False
        pname = self._find_process_name()
        if not pname:
            self._last_error = "未检测到运行中的 macOS 微信（WeChat.app），请先打开并登录微信"
            return []
        res = self._run_jxa_scan(pname)
        if not res.get("ok"):
            reason = res.get("reason", "")
            if reason in ("window_hidden", "window_minimized"):
                self._last_error = "macOS 微信主窗口当前隐藏或最小化，纯桌面扫描模式需保持主窗口展开可见"
            elif reason == "accessibility_denied":
                self._last_error = res.get("error") or "缺少 macOS 辅助功能权限"
            else:
                self._last_error = res.get("error") or f"扫描 macOS 微信会话列表失败 ({reason})"
            return []
        items = self.parse_raw_session_items(res.get("items") or [])
        self._last_error = ""
        self._last_scan_ok = True
        self._last_sessions = items
        return items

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
        pname = self._find_process_name()
        if not pname:
            return {
                "ok": False,
                "mode": self.name,
                "detail": self._last_error or "未检测到运行中的 macOS 微信（WeChat.app）",
                "tracked_sessions": len(self._seen_signatures),
            }
        return {
            "ok": not bool(self._last_error),
            "mode": self.name,
            "detail": self._last_error or "macOS 纯桌面辅助功能监听已连接微信主窗口（零数据库依赖）",
            "tracked_sessions": len(self._seen_signatures),
        }
