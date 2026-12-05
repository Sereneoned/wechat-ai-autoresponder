"""Adapter B (macOS): Pure macOS Accessibility (JXA / System Events) listener for WeChat 4.x / 3.x.

Zero database or key dependency — suitable for standalone deployment on any Mac.
Features:
- Sandbox-safe process discovery (psutil with graceful `pgrep` fallback on macOS sysctl restrictions).
- Multi-strategy Accessibility session extraction (AXTable/AXOutline/AXList rows + left-pane nodes,
  supporting both multi-child rows and WeChat 4.x consolidated single-text nodes).
- Granular health stages (`process_found`, `window_accessible`, `ax_scan_ok`, `rows_parsed`) so empty
  AX scans never report false-positive `ok=True`.
- Privacy-safe `diagnose_macos_ax_structure()` that reports ONLY element roles, counts, geometry,
  and text-length buckets — NEVER chat names or message text.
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
_NAV_STOPWORDS = {
    "微信",
    "wechat",
    "搜索",
    "search",
    "聊天",
    "通讯录",
    "收藏",
    "朋友圈",
    "视频号",
    "看一看",
    "搜一搜",
    "小程序",
    "文件",
    "设置",
    "更多",
    "折叠的群聊",
    "关闭",
    "最小化",
    "全屏",
}


def _jxa_scan_sessions_script(proc_name: str) -> str:
    safe_proc = json.dumps(proc_name)
    return f"""
(function() {{
  function readText(el) {{
    var out = [];
    var getters = [
      function() {{ return el.title(); }},
      function() {{ return el.name(); }},
      function() {{ return el.value(); }},
      function() {{ return el.description(); }},
      function() {{ return el.help(); }}
    ];
    for (var i = 0; i < getters.length; i++) {{
      try {{
        var v = getters[i]();
        if (v !== null && v !== undefined) {{
          var s = String(v).trim();
          if (s && s !== "missing value" && out.indexOf(s) === -1) out.push(s);
        }}
      }} catch (e) {{}}
    }}
    return out;
  }}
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
    var leftMaxX = wx + ww * 0.45;
    var items = [];
    var seen = {{}};
    var elems = [];
    try {{ elems = w.entireContents(); }} catch (e) {{ elems = []; }}
    var totalElems = elems.length;
    var limit = Math.min(totalElems, 1200);
    var roleCounts = {{}};

    function collectCandidate(el) {{
      if (items.length >= 45) return;
      try {{
        var role = String(el.role() || "");
        var ep = el.position();
        var es = el.size();
        if (!ep || ep.length < 2 || !es || es.length < 2) return;
        if (ep[0] > leftMaxX || ep[1] < wy + 36) return;
        if (es[0] < 80 || es[1] < 24 || es[1] > 140) return;

        var texts = [];
        var selfTexts = readText(el);
        for (var st = 0; st < selfTexts.length; st++) {{
          var lines = selfTexts[st].split(/\\r?\\n/);
          for (var li = 0; li < lines.length; li++) {{
            var ln = lines[li].trim();
            if (ln && texts.indexOf(ln) === -1) texts.push(ln);
          }}
        }}
        try {{
          var kids = el.entireContents();
          var kLim = Math.min(kids.length, 24);
          for (var j = 0; j < kLim; j++) {{
            var k = kids[j];
            try {{
              var kr = String(k.role() || "");
              if (kr === "AXStaticText" || kr === "AXButton" || kr === "AXImage" || kr === "AXTextField" || kr === "AXGroup") {{
                var kt = readText(k);
                for (var tIdx = 0; tIdx < kt.length; tIdx++) {{
                  var kLines = kt[tIdx].split(/\\r?\\n/);
                  for (var kli = 0; kli < kLines.length; kli++) {{
                    var kln = kLines[kli].trim();
                    if (kln && texts.indexOf(kln) === -1) texts.push(kln);
                  }}
                }}
              }}
            }} catch (e) {{}}
          }}
        }} catch (e) {{}}

        if (texts.length === 0) return;
        // Accept either multi-part rows OR single consolidated row text (e.g. WeChat 4.x AXDescription)
        var raw = texts.join("\\n");
        if (texts.length === 1 && es[1] < 38) return;
        if (seen[raw]) return;
        seen[raw] = true;
        items.push({{raw: raw, parts: texts, role: role, h: es[1]}});
      }} catch (e) {{}}
    }}

    for (var i = 0; i < limit; i++) {{
      var el = elems[i];
      try {{
        var role = String(el.role() || "");
        roleCounts[role] = (roleCounts[role] || 0) + 1;
        if (role === "AXTable" || role === "AXOutline" || role === "AXList") {{
          try {{
            var rows = el.rows();
            for (var ri = 0; ri < Math.min(rows.length, 45); ri++) {{
              collectCandidate(rows[ri]);
            }}
          }} catch (e) {{}}
        }} else if (role === "AXRow" || role === "AXCell" || role === "AXGroup" || role === "AXButton" || role === "AXStaticText") {{
          collectCandidate(el);
        }}
      }} catch (e) {{}}
    }}
    return JSON.stringify({{
      ok: true,
      total_elements: totalElems,
      role_counts: roleCounts,
      items: items
    }});
  }} catch (err) {{
    return JSON.stringify({{ok: false, reason: "ax_error", error: String(err), items: []}});
  }}
}})();
"""


def _jxa_diagnose_structure_script(proc_name: str) -> str:
    """Privacy-safe JXA probe: NEVER returns raw text/names/previews, only roles, bounds, and length buckets."""
    safe_proc = json.dumps(proc_name)
    return f"""
(function() {{
  function textLen(el) {{
    var maxL = 0;
    var fns = [
      function() {{ return el.title(); }},
      function() {{ return el.name(); }},
      function() {{ return el.value(); }},
      function() {{ return el.description(); }},
      function() {{ return el.help(); }}
    ];
    for (var i = 0; i < fns.length; i++) {{
      try {{
        var v = fns[i]();
        if (v !== null && v !== undefined) {{
          var s = String(v).trim();
          if (s && s !== "missing value" && s.length > maxL) maxL = s.length;
        }}
      }} catch (e) {{}}
    }}
    return maxL;
  }}
  function lenBucket(n) {{
    if (n <= 0) return "0";
    if (n <= 8) return "1-8";
    if (n <= 30) return "9-30";
    return "31+";
  }}
  try {{
    var se = Application("System Events");
    var procs = se.processes.whose({{name: {safe_proc}}})();
    if (!procs || procs.length === 0) {{
      return JSON.stringify({{ok: false, reason: "process_not_found"}});
    }}
    var p = procs[0];
    var wins = p.windows();
    if (!wins || wins.length === 0) {{
      return JSON.stringify({{ok: false, reason: "window_hidden", window_count: 0}});
    }}
    var w = wins[0];
    var pos = w.position();
    var sz = w.size();
    var wx = pos[0], wy = pos[1], ww = sz[0], wh = sz[1];
    var elems = [];
    try {{ elems = w.entireContents(); }} catch (e) {{ elems = []; }}
    var roleCounts = {{}};
    var regionRoles = {{left_pane: {{}}, right_header: {{}}, right_body: {{}}, other: {{}}}};
    var leftSamples = [];
    var headerSamples = [];
    var limit = Math.min(elems.length, 1000);
    for (var i = 0; i < limit; i++) {{
      var el = elems[i];
      try {{
        var r = String(el.role() || "unknown");
        roleCounts[r] = (roleCounts[r] || 0) + 1;
        var ep = el.position();
        var es = el.size();
        var rx = ep ? Math.round(ep[0] - wx) : -1;
        var ry = ep ? Math.round(ep[1] - wy) : -1;
        var rw = es ? Math.round(es[0]) : -1;
        var rh = es ? Math.round(es[1]) : -1;
        var tl = textLen(el);
        var region = "other";
        if (ep && ep[0] <= wx + ww * 0.45 && ep[1] >= wy + 36) {{
          region = "left_pane";
          if (leftSamples.length < 20 && (tl > 0 || (rw >= 80 && rh >= 30 && rh <= 130))) {{
            leftSamples.push({{role: r, rx: rx, ry: ry, w: rw, h: rh, text_len_bucket: lenBucket(tl)}});
          }}
        }} else if (ep && ep[0] > wx + ww * 0.25 && ep[1] <= wy + wh * 0.25) {{
          region = "right_header";
          if (headerSamples.length < 15 && tl > 0) {{
            headerSamples.push({{role: r, rx: rx, ry: ry, w: rw, h: rh, text_len_bucket: lenBucket(tl)}});
          }}
        }} else if (ep && ep[0] > wx + ww * 0.25) {{
          region = "right_body";
        }}
        regionRoles[region][r] = (regionRoles[region][r] || 0) + 1;
      }} catch (e) {{}}
    }}
    return JSON.stringify({{
      ok: true,
      privacy_redacted: true,
      window_count: wins.length,
      window_size: [Math.round(ww), Math.round(wh)],
      total_elements: elems.length,
      scanned_elements: limit,
      role_counts: roleCounts,
      region_roles: regionRoles,
      left_pane_samples: leftSamples,
      right_header_samples: headerSamples
    }});
  }} catch (err) {{
    return JSON.stringify({{ok: false, reason: "ax_error", error: String(err)}});
  }}
}})();
"""


def find_macos_wechat_processes(process_names: list[str] | None = None) -> tuple[list[dict[str, Any]], str]:
    """Find running macOS WeChat processes safely; gracefully falls back to `pgrep` if sysctl is sandbox-blocked."""
    names: list[str] = []
    for p in process_names or []:
        stem = p[:-4] if p.lower().endswith(".exe") else p
        if stem and stem not in names:
            names.append(stem)
    for d in ("WeChat", "Weixin"):
        if d not in names:
            names.append(d)
    wanted = {n.lower() for n in names}

    matches: list[dict[str, Any]] = []
    psutil_err = ""
    try:
        for proc in psutil.process_iter(["pid", "name", "exe"]):
            try:
                pname = (proc.info.get("name") or "").strip()
                if pname.lower() in wanted:
                    matches.append(
                        {
                            "pid": int(proc.info["pid"]),
                            "name": pname,
                            "exe": proc.info.get("exe") or "",
                        }
                    )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return matches, ""
    except (PermissionError, OSError) as exc:
        psutil_err = str(exc)

    # Graceful fallback to `pgrep -x` when macOS sandbox blocks psutil sysctl()
    seen_pids: set[int] = set()
    for cand in names:
        try:
            r = subprocess.run(
                ["pgrep", "-x", cand],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if r.returncode == 0:
                for line in r.stdout.split():
                    if line.strip().isdigit():
                        pid = int(line.strip())
                        if pid not in seen_pids:
                            seen_pids.add(pid)
                            matches.append({"pid": pid, "name": cand, "exe": ""})
        except Exception:
            continue
    if matches:
        return matches, ""
    return [], (
        f"当前运行环境受限，无法枚举系统进程（{psutil_err}）。请退出受限沙盒并在常规终端中启动。"
        if psutil_err
        else ""
    )


def diagnose_macos_ax_structure(process_names: list[str] | None = None) -> dict[str, Any]:
    """Run a strictly privacy-safe Accessibility structure diagnostic on macOS WeChat."""
    if sys.platform != "darwin":
        return {"ok": False, "platform": sys.platform, "detail": "仅支持在 macOS 上运行 AX 结构诊断"}
    procs, proc_err = find_macos_wechat_processes(process_names)
    if proc_err:
        return {"ok": False, "platform": "darwin", "reason": "process_enum_restricted", "detail": proc_err}
    if not procs:
        return {"ok": False, "platform": "darwin", "reason": "process_not_found", "detail": "未检测到运行中的 WeChat 进程"}

    pname = procs[0]["name"]
    try:
        proc = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", _jxa_diagnose_structure_script(pname)],
            capture_output=True,
            text=True,
            timeout=10.0,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as exc:
        return {"ok": False, "platform": "darwin", "reason": "exec_error", "detail": str(exc)}

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return {"ok": False, "platform": "darwin", "reason": "osascript_failed", "detail": err}

    try:
        data = json.loads((proc.stdout or "").strip())
    except json.JSONDecodeError:
        return {"ok": False, "platform": "darwin", "reason": "bad_json", "detail": (proc.stdout or "")[:160]}

    data["platform"] = "darwin"
    data["process"] = pname
    total = int(data.get("total_elements") or 0)
    left_samples = data.get("left_pane_samples") or []
    if data.get("ok") and total <= 25 and not left_samples:
        data["diagnosis"] = (
            "WeChat 4.x macOS 自绘界面当前仅向系统 Accessibility 暴露了极少量顶层控件（未暴露左侧会话列表）。"
            "纯桌面扫描模式无法可靠读取未读消息，建议改用 `local_db` 模式配合 wechat-readonly-mcp v1.2.0 读取本地只读库。"
        )
    elif data.get("ok") and not left_samples:
        data["diagnosis"] = (
            "已访问到微信主窗口，但在左侧区域未发现带文本或列表行特征的控件；请确认微信主窗口处于「聊天」主界面且未最小化。"
        )
    elif data.get("ok"):
        data["diagnosis"] = (
            f"检测到 {len(left_samples)} 个左侧区域控件样本（总元素 {total} 个），可用于校准 macOS 微信 4.x 列表解析规则。"
        )
    return data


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
        self._last_total_elements: int = 0
        self._last_ax_scan_ok: bool = False
        self._last_window_accessible: bool = False
        self._initialized = False

    def _find_process_name(self) -> str | None:
        procs, err = find_macos_wechat_processes(self.process_names)
        if err:
            self._last_error = err
            return None
        return procs[0]["name"] if procs else None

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
        seen_raws: set[str] = set()
        title_counts: dict[str, int] = {}
        for entry in raw_items:
            raw = str(entry.get("raw") or "").strip()
            parts = [str(x).strip() for x in (entry.get("parts") or []) if str(x).strip()]
            if not parts and raw:
                parts = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            if not parts:
                continue

            # If WeChat 4.x consolidated everything into one string separated by spaces/commas/tabs
            if len(parts) == 1 and ("  " in parts[0] or "，" in parts[0] or "\t" in parts[0]):
                split_parts = [p.strip() for p in re.split(r"\t+|\s{2,}", parts[0]) if p.strip()]
                if len(split_parts) >= 2:
                    parts = split_parts

            unread = 0
            m = _UNREAD_RE.search(raw)
            if m:
                unread = int(m.group(1) or m.group(2) or m.group(3) or 1)
            else:
                for p in parts[1:]:
                    if p.isdigit() and 1 <= int(p) <= 999:
                        unread = int(p)
                        break

            title_clean = _UNREAD_RE.sub("", parts[0]).strip()
            if not title_clean or title_clean.lower() in _NAV_STOPWORDS:
                continue
            dedup_sig = raw or "\n".join(parts)
            if dedup_sig in seen_raws:
                continue
            seen_raws.add(dedup_sig)

            norm_k = title_clean.lower()
            title_counts[norm_k] = title_counts.get(norm_k, 0) + 1
            occ = title_counts[norm_k]
            cid = f"macax::{title_clean}" if occ == 1 else f"macax::{title_clean}#{occ}"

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
        pname = self._find_process_name()
        if not pname:
            self._last_window_accessible = False
            self._last_ax_scan_ok = False
            if not self._last_error:
                self._last_error = "未检测到运行中的 macOS 微信（WeChat.app），请先打开并登录微信"
            return []
        res = self._run_jxa_scan(pname)
        if not res.get("ok"):
            self._last_ax_scan_ok = False
            reason = res.get("reason", "")
            self._last_window_accessible = reason not in ("window_hidden", "window_minimized", "process_not_found")
            if reason in ("window_hidden", "window_minimized"):
                self._last_error = "macOS 微信主窗口当前隐藏或最小化，纯桌面扫描模式需保持主窗口展开可见"
            elif reason == "accessibility_denied":
                self._last_error = res.get("error") or "缺少 macOS 辅助功能权限"
            else:
                self._last_error = res.get("error") or f"扫描 macOS 微信会话列表失败 ({reason})"
            return []

        self._last_window_accessible = True
        self._last_ax_scan_ok = True
        self._last_total_elements = int(res.get("total_elements") or 0)
        items = self.parse_raw_session_items(res.get("items") or [])
        self._last_sessions = items
        if not items:
            self._last_error = (
                f"已访问 macOS 微信主窗口（扫描 {self._last_total_elements} 个辅助功能节点），"
                "但未解析到任何会话行。若使用微信 4.x 自绘界面，建议运行 `python3 scripts/diagnose_macos_ax.py` "
                "或改用 `local_db` 本地只读库模式。"
            )
        else:
            self._last_error = ""
        return items

    def initialize(self) -> None:
        items = self._scan_session_items()
        # Only mark initialized once we actually succeeded in scanning visible rows
        if not self._last_ax_scan_ok or not items:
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
        rows_parsed = len(self._last_sessions)
        stages = {
            "process_found": bool(pname),
            "window_accessible": bool(pname and self._last_window_accessible),
            "ax_scan_ok": bool(pname and self._last_ax_scan_ok),
            "rows_parsed": rows_parsed,
            "total_ax_elements": self._last_total_elements,
        }
        if not pname:
            return {
                "ok": False,
                "mode": self.name,
                "detail": self._last_error or "未检测到运行中的 macOS 微信（WeChat.app）",
                "tracked_sessions": len(self._seen_signatures),
                "stages": stages,
            }
        # Never claim ok=True if AX scan returned 0 session rows!
        ready = bool(self._last_ax_scan_ok and rows_parsed > 0 and not self._last_error)
        return {
            "ok": ready,
            "mode": self.name,
            "detail": (
                f"macOS 纯桌面辅助功能监听就绪（已识别 {rows_parsed} 个会话）"
                if ready
                else (self._last_error or "已找到微信进程，但尚未识别到会话列表（请展开微信聊天主界面或切换 local_db 模式）")
            ),
            "tracked_sessions": len(self._seen_signatures),
            "stages": stages,
        }
