"""macOS Accessibility (JXA / AppleScript) + pbcopy/pbpaste sender for WeChat 4.x / 3.x.

Safety invariants (identical to Windows WeChatUIASender):
1. Zero memory hook, zero protocol reverse engineering.
2. Saves and restores user clipboard text around paste operations via native `pbpaste`/`pbcopy`.
3. Enforces strict Accessibility chat-header title verification before pressing Return to prevent misdelivery.
4. Inserts randomized UI micro-jitter between activate, Cmd+F search, paste, and Return steps.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from typing import Any

import psutil

from app.config import SenderConfig
from app.delay_engine import DelayEngine
from app.listeners.macos_ax_listener import find_macos_wechat_processes
from app.models import SendResult
from app.sender.base import ContinueCheck, MessageSender

_MACOS_DEFAULT_PROCS = ("WeChat", "Weixin")
_UTF8_ENV_HINT = {"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
_MAX_PASTEBOARD_SNAPSHOT_BYTES = 25 * 1024 * 1024


def _sleep_interruptible(duration: float, should_continue: ContinueCheck | None) -> tuple[bool, str]:
    if duration <= 0:
        return (should_continue() if should_continue else (True, ""))
    deadline = time.perf_counter() + duration
    while True:
        if should_continue is not None:
            ok, reason = should_continue()
            if not ok:
                return False, reason
        rem = deadline - time.perf_counter()
        if rem <= 0:
            return True, ""
        time.sleep(min(0.05, rem))


def _jxa_clipboard_snapshot_script(max_bytes: int = _MAX_PASTEBOARD_SNAPSHOT_BYTES) -> str:
    """Capture NSPasteboard changeCount and multi-type items (images, RTF, file URLs, text) as base64."""
    return f"""
(function() {{
  try {{
    ObjC.import("AppKit");
    var pb = $.NSPasteboard.generalPasteboard;
    var changeCount = Number(pb.changeCount);
    var pbItems = pb.pasteboardItems;
    var outItems = [];
    var totalBytes = 0;
    var skippedLarge = false;
    var count = pbItems ? Number(pbItems.count) : 0;
    for (var i = 0; i < count; i++) {{
      var item = pbItems.objectAtIndex(i);
      var types = item.types;
      var tCount = types ? Number(types.count) : 0;
      var typeEntries = [];
      for (var j = 0; j < tCount; j++) {{
        var uti = ObjC.unwrap(types.objectAtIndex(j));
        var data = item.dataForType(types.objectAtIndex(j));
        if (!data || data.isNil()) continue;
        var len = Number(data.length);
        if (len <= 0) continue;
        if (totalBytes + len > {int(max_bytes)}) {{
          skippedLarge = true;
          continue;
        }}
        var b64 = ObjC.unwrap(data.base64EncodedStringWithOptions(0));
        typeEntries.push({{uti: String(uti), b64: String(b64)}});
        totalBytes += len;
      }}
      if (typeEntries.length > 0) outItems.push(typeEntries);
    }}
    return JSON.stringify({{ok: true, change_count: changeCount, items: outItems, skipped_large: skippedLarge}});
  }} catch (err) {{
    return JSON.stringify({{ok: false, error: String(err)}});
  }}
}})();
"""


def _jxa_clipboard_change_count_script() -> str:
    return """
(function() {
  try {
    ObjC.import("AppKit");
    var pb = $.NSPasteboard.generalPasteboard;
    return JSON.stringify({ok: true, change_count: Number(pb.changeCount)});
  } catch (err) {
    return JSON.stringify({ok: false, error: String(err)});
  }
})();
"""


def _jxa_clipboard_restore_script(items: list[list[dict[str, str]]]) -> str:
    payload = json.dumps(items)
    return f"""
(function() {{
  try {{
    ObjC.import("AppKit");
    var rawItems = {payload};
    var pb = $.NSPasteboard.generalPasteboard;
    pb.clearContents();
    var arr = $.NSMutableArray.alloc.init;
    for (var i = 0; i < rawItems.length; i++) {{
      var pbItem = $.NSPasteboardItem.alloc.init;
      var entries = rawItems[i];
      for (var j = 0; j < entries.length; j++) {{
        var d = $.NSData.alloc.initWithBase64EncodedStringOptions(entries[j].b64, 0);
        if (d && !d.isNil()) {{
          pbItem.setDataForType(d, entries[j].uti);
        }}
      }}
      arr.addObject(pbItem);
    }}
    var ok = Boolean(pb.writeObjects(arr));
    return JSON.stringify({{ok: ok}});
  }} catch (err) {{
    return JSON.stringify({{ok: false, error: String(err)}});
  }}
}})();
"""


class _MacOSClipboardGuard:
    """NSPasteboard multi-format + changeCount guard with clean pbcopy/pbpaste fallback."""

    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self._native_items: list[list[dict[str, str]]] | None = None
        self._last_change_count: int | None = None
        self._saved_text: str | None = None
        self._last_written_text: str | None = None
        self.warning: str = ""

    @staticmethod
    def _run_pb_jxa(script: str) -> dict[str, Any] | None:
        rc, out, _ = _run_osascript(script, lang="JavaScript", timeout=4.0)
        if rc != 0 or not out:
            return None
        try:
            data = json.loads(out)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def snapshot(self) -> None:
        if not self.enabled:
            return
        # Attempt NSPasteboard multi-format snapshot when real AppKit pasteboard responds
        snap = self._run_pb_jxa(_jxa_clipboard_snapshot_script())
        if snap and snap.get("ok") and "change_count" in snap and isinstance(snap.get("items"), list):
            self._native_items = snap["items"]
            self._last_change_count = int(snap["change_count"])
            if snap.get("skipped_large"):
                self.warning = "发送前剪贴板包含超过 25MB 的对象，仅备份了其余较小格式"
            return
        # Fallback to plain-text pbpaste (also used seamlessly by unit tests)
        self._saved_text = _pbpaste()

    def write_text(self, text: str) -> bool:
        ok = _pbcopy(text)
        if ok:
            self._last_written_text = text
            if self._native_items is not None:
                cc = self._run_pb_jxa(_jxa_clipboard_change_count_script())
                if cc and cc.get("ok") and "change_count" in cc:
                    self._last_change_count = int(cc["change_count"])
        return ok

    def restore(self) -> str:
        if not self.enabled:
            return ""
        if self._native_items is not None:
            cc = self._run_pb_jxa(_jxa_clipboard_change_count_script())
            if (
                cc
                and cc.get("ok")
                and "change_count" in cc
                and self._last_change_count is not None
                and int(cc["change_count"]) != self._last_change_count
            ):
                self.warning = "发送期间检测到用户新复制了剪贴板内容，已保留新内容未覆盖"
                return self.warning
            if self._native_items:
                res = self._run_pb_jxa(_jxa_clipboard_restore_script(self._native_items))
                if not (res and res.get("ok")):
                    self.warning = "macOS 多格式剪贴板恢复失败，建议检查剪贴板内容"
            return self.warning

        if self._saved_text is None:
            return self.warning
        cur_clip = _pbpaste()
        if (
            self._last_written_text is not None
            and cur_clip is not None
            and cur_clip != self._last_written_text
            and cur_clip != self._saved_text
        ):
            self.warning = "发送期间检测到用户新复制了剪贴板内容，已保留新内容未覆盖"
            return self.warning
        _pbcopy(self._saved_text)
        return self.warning


def _norm_title(text: str) -> str:
    return "".join((text or "").strip().lower().split())


def _title_matches(observed: str, target: str) -> bool:
    """Strict header title match: exact equality or exact group-member count suffix like '项目群 (12)'."""
    want = _norm_title(target)
    obs = _norm_title(observed)
    if not want or not obs:
        return False
    if obs == want:
        return True
    return re.fullmatch(rf"{re.escape(want)}[（(]\d+[)）]", obs) is not None


def _is_macos_process_name(name: str) -> bool:
    low = (name or "").strip().lower()
    return low in {"wechat", "weixin"}


def _run_osascript(script: str, *, lang: str = "AppleScript", timeout: float = 8.0) -> tuple[int, str, str]:
    cmd = ["osascript"]
    if lang.lower() in ("javascript", "jxa"):
        cmd.extend(["-l", "JavaScript"])
    cmd.extend(["-e", script])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return -1, "", "osascript timed out"
    except FileNotFoundError:
        return -1, "", "osascript command not found (requires macOS)"
    except Exception as exc:
        return -1, "", str(exc)


def _pbpaste() -> str | None:
    try:
        proc = subprocess.run(
            ["pbpaste"],
            capture_output=True,
            text=True,
            timeout=3.0,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, **_UTF8_ENV_HINT},
        )
        return proc.stdout if proc.returncode == 0 else None
    except Exception:
        return None


def _pbcopy(text: str) -> bool:
    try:
        proc = subprocess.run(
            ["pbcopy"],
            input=text,
            text=True,
            timeout=3.0,
            encoding="utf-8",
            env={**os.environ, **_UTF8_ENV_HINT},
        )
        return proc.returncode == 0
    except Exception:
        return False


def _jxa_light_probe_script(proc_name: str) -> str:
    """Lightweight read-only probe checking only WeChat window bounds (no entireContents traversal)."""
    safe_proc = json.dumps(proc_name)
    return f"""
(function() {{
  try {{
    var se = Application("System Events");
    var procs = se.processes.whose({{name: {safe_proc}}})();
    if (!procs || procs.length === 0) {{
      return JSON.stringify({{ok: false, reason: "process_not_found"}});
    }}
    var p = procs[0];
    var wins = p.windows();
    if (!wins || wins.length === 0) {{
      return JSON.stringify({{ok: true, window_ready: false, minimized: true, window_title: ""}});
    }}
    var w = wins[0];
    var sz = w.size();
    var ww = sz[0], wh = sz[1];
    var wTitle = "";
    try {{ wTitle = String(w.name() || "").trim(); }} catch (e) {{}}
    return JSON.stringify({{
      ok: true,
      window_ready: ww > 100 && wh > 100,
      minimized: ww <= 0 || wh <= 0,
      window_title: wTitle
    }});
  }} catch (err) {{
    return JSON.stringify({{ok: false, reason: "ax_error", error: String(err)}});
  }}
}})();
"""


def _jxa_probe_and_header_script(proc_name: str) -> str:
    safe_proc = json.dumps(proc_name)
    return f"""
(function() {{
  try {{
    var se = Application("System Events");
    var procs = se.processes.whose({{name: {safe_proc}}})();
    if (!procs || procs.length === 0) {{
      return JSON.stringify({{ok: false, reason: "process_not_found"}});
    }}
    var p = procs[0];
    var wins = p.windows();
    if (!wins || wins.length === 0) {{
      return JSON.stringify({{ok: true, window_ready: false, minimized: true, header_candidates: []}});
    }}
    var w = wins[0];
    var pos = w.position();
    var sz = w.size();
    var wx = pos[0], wy = pos[1], ww = sz[0], wh = sz[1];
    if (ww <= 0 || wh <= 0) {{
      return JSON.stringify({{ok: false, reason: "window_minimized", header_candidates: []}});
    }}
    var midX = wx + ww * 0.28;
    var minY = wy - 5;
    var maxY = wy + Math.min(90, Math.floor(wh * 0.14));
    var cands = [];
    var wTitle = "";
    try {{ wTitle = String(w.name() || "").trim(); }} catch (e) {{}}
    if (wTitle && wTitle !== "微信" && wTitle !== "WeChat") {{
      cands.push(wTitle);
    }}
    var elems = [];
    try {{ elems = w.entireContents(); }} catch (e) {{ elems = []; }}
    var limit = Math.min(elems.length, 800);
    for (var i = 0; i < limit; i++) {{
      var el = elems[i];
      try {{
        var role = String(el.role() || "");
        if (role !== "AXStaticText" && role !== "AXButton" && role !== "AXHeading") continue;
        var ep = el.position();
        if (!ep || ep.length < 2) continue;
        if (ep[0] < midX || ep[1] < minY || ep[1] > maxY) continue;
        var txt = "";
        try {{ txt = String(el.value() || "").trim(); }} catch (e) {{}}
        if (!txt || txt === "missing value") {{
          try {{ txt = String(el.title() || "").trim(); }} catch (e) {{}}
        }}
        if (!txt || txt === "missing value") {{
          try {{ txt = String(el.name() || "").trim(); }} catch (e) {{}}
        }}
        if (!txt || txt === "missing value") {{
          try {{ txt = String(el.description() || "").trim(); }} catch (e) {{}}
        }}
        if (!txt || txt === "missing value") {{
          try {{ txt = String(el.help() || "").trim(); }} catch (e) {{}}
        }}
        if (txt && txt !== "missing value" && txt.length <= 120 && cands.indexOf(txt) === -1) {{
          cands.push(txt);
        }}
      }} catch (e) {{}}
    }}
    return JSON.stringify({{
      ok: true,
      window_ready: ww > 100 && wh > 100,
      minimized: ww <= 0 || wh <= 0,
      window_title: wTitle,
      header_candidates: cands
    }});
  }} catch (err) {{
    return JSON.stringify({{ok: false, reason: "ax_error", error: String(err)}});
  }}
}})();
"""


def _jxa_focus_input_script(proc_name: str) -> str:
    """Locate and focus the lower-right chat input box (AXTextArea / AXTextField) before pasting."""
    safe_proc = json.dumps(proc_name)
    return f"""
(function() {{
  try {{
    var se = Application("System Events");
    var procs = se.processes.whose({{name: {safe_proc}}})();
    if (!procs || procs.length === 0) {{
      return JSON.stringify({{ok: false, focused: false, reason: "process_not_found"}});
    }}
    var wins = procs[0].windows();
    if (!wins || wins.length === 0) {{
      return JSON.stringify({{ok: false, focused: false, reason: "window_hidden"}});
    }}
    var w = wins[0];
    var pos = w.position();
    var sz = w.size();
    var wx = pos[0], wy = pos[1], ww = sz[0], wh = sz[1];
    var midX = wx + ww * 0.25;
    var lowerY = wy + wh * 0.52;
    var elems = [];
    try {{ elems = w.entireContents(); }} catch (e) {{ elems = []; }}
    var limit = Math.min(elems.length, 800);
    var best = null;
    var bestY = -1;
    for (var i = 0; i < limit; i++) {{
      var el = elems[i];
      try {{
        var role = String(el.role() || "");
        if (role !== "AXTextArea" && role !== "AXTextField") continue;
        var ep = el.position();
        var es = el.size();
        if (!ep || ep.length < 2 || !es || es.length < 2) continue;
        if (ep[0] < midX || ep[1] < lowerY || es[0] < 80) continue;
        if (ep[1] >= bestY) {{
          best = el;
          bestY = ep[1];
        }}
      }} catch (e) {{}}
    }}
    if (!best) {{
      return JSON.stringify({{ok: true, focused: false, reason: "input_not_found"}});
    }}
    try {{ best.focused = true; }} catch (e) {{}}
    var isFocused = false;
    try {{ isFocused = Boolean(best.focused()); }} catch (e) {{ isFocused = true; }}
    if (!isFocused) {{
      try {{ best.actions.byName("AXPress").perform(); isFocused = true; }} catch (e) {{}}
    }}
    return JSON.stringify({{ok: true, focused: isFocused, role: String(best.role() || "")}});
  }} catch (err) {{
    return JSON.stringify({{ok: false, focused: false, reason: "ax_error", error: String(err)}});
  }}
}})();
"""


class WeChatMacOSSender(MessageSender):
    name = "wechat_macos_ax"

    def __init__(self, cfg: SenderConfig, delay_engine: DelayEngine) -> None:
        self.cfg = cfg
        self.delay_engine = delay_engine

    def update_config(self, cfg: SenderConfig) -> None:
        self.cfg = cfg

    def _effective_process_names(self) -> list[str]:
        # Even if user copied a Windows config.yaml with `.exe` names, auto-include macOS WeChat process names.
        names: list[str] = []
        for p in self.cfg.process_names:
            stem = p[:-4] if p.lower().endswith(".exe") else p
            if stem and stem not in names:
                names.append(stem)
        for d in _MACOS_DEFAULT_PROCS:
            if d not in names:
                names.append(d)
        return names

    def _find_running_processes(self) -> list[dict[str, Any]]:
        procs, _err = find_macos_wechat_processes(self._effective_process_names())
        return procs

    def _run_jxa_json(self, script: str, *, timeout: float = 8.0) -> dict[str, Any]:
        rc, out, err = _run_osascript(script, lang="JavaScript", timeout=timeout)
        if rc != 0:
            low = (err or out).lower()
            if "not allowed assistive access" in low or "assistive" in low or "-1719" in low or "-25211" in low:
                return {
                    "ok": False,
                    "reason": "accessibility_denied",
                    "error": "尚未授予 macOS「辅助功能」权限，请前往 系统设置 → 隐私与安全性 → 辅助功能，勾选当前终端/Python。",
                }
            return {"ok": False, "reason": "osascript_failed", "error": err or out or f"rc={rc}"}
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return {"ok": False, "reason": "bad_json", "error": out[:200]}
        if not data.get("ok") and "assistive" in str(data.get("error", "")).lower():
            data["reason"] = "accessibility_denied"
        return data

    def _inspect_window_light(self, proc_name: str) -> dict[str, Any]:
        return self._run_jxa_json(_jxa_light_probe_script(proc_name), timeout=5.0)

    def _inspect_window_ax(self, proc_name: str) -> dict[str, Any]:
        return self._run_jxa_json(_jxa_probe_and_header_script(proc_name), timeout=8.0)

    def _focus_input_box(self, proc_name: str) -> tuple[bool, str]:
        info = self._run_jxa_json(_jxa_focus_input_script(proc_name), timeout=6.0)
        if info.get("ok") and info.get("focused"):
            time.sleep(self.delay_engine.sample_ui_jitter() * 0.5)
            return True, ""
        return False, str(info.get("error") or info.get("reason") or "未定位到微信消息输入框")

    def _verify_active_chat_title(self, proc_name: str, target_title: str) -> tuple[bool, str]:
        want = _norm_title(target_title)
        if not want:
            return False, ""
        info = self._inspect_window_ax(proc_name)
        if not info.get("ok"):
            return False, ""
        cands = [str(x).strip() for x in (info.get("header_candidates") or []) if str(x).strip()]
        for cand in cands:
            if _title_matches(cand, target_title):
                return True, cand
        return False, (cands[0] if cands else "")

    def _activate_wechat(self, proc_name: str) -> tuple[bool, str]:
        safe_app = proc_name.replace('"', "")
        script = f"""
tell application "{safe_app}"
    reopen
    activate
end tell
"""
        rc, _, err = _run_osascript(script, lang="AppleScript", timeout=6.0)
        if rc != 0:
            return False, err or f"无法激活 {safe_app}"
        time.sleep(max(0.35, self.delay_engine.sample_ui_jitter()))
        return True, ""

    def _send_keystroke(self, proc_name: str, key: str, modifiers: list[str] | None = None) -> tuple[bool, str]:
        safe_proc = proc_name.replace('"', "")
        if modifiers:
            mod_str = "{" + ", ".join(f"{m} down" for m in modifiers) + "}"
            stmt = f'keystroke "{key}" using {mod_str}'
        else:
            stmt = f'keystroke "{key}"'
        script = f'tell application "System Events" to tell process "{safe_proc}" to {stmt}'
        rc, _, err = _run_osascript(script, lang="AppleScript", timeout=5.0)
        return rc == 0, err

    def _send_keycode(self, proc_name: str, key_code: int) -> tuple[bool, str]:
        safe_proc = proc_name.replace('"', "")
        script = f'tell application "System Events" to tell process "{safe_proc}" to key code {int(key_code)}'
        rc, _, err = _run_osascript(script, lang="AppleScript", timeout=5.0)
        return rc == 0, err

    def send(
        self,
        chat_title: str,
        segments: list[str],
        segment_gaps_sec: list[float],
        *,
        should_continue: ContinueCheck | None = None,
    ) -> SendResult:
        t0 = time.perf_counter()
        if sys.platform != "darwin":
            return SendResult(ok=False, status="failed", detail="WeChatMacOSSender 仅支持在 macOS 上运行")

        clean_segments = [s.strip() for s in segments if s and s.strip()]
        if not clean_segments:
            return SendResult(ok=False, status="failed", detail="发送内容为空，已取消")

        procs = self._find_running_processes()
        if not procs:
            return SendResult(
                ok=False,
                status="failed",
                detail=f"未检测到运行中的 macOS 微信进程 ({', '.join(self._effective_process_names())})",
            )
        proc_name = procs[0]["name"]

        clip_guard = _MacOSClipboardGuard(enabled=self.cfg.restore_clipboard)
        clip_guard.snapshot()
        sent_count = 0
        seg_results: list[dict[str, Any]] = []
        enter_dispatched = False
        result: SendResult | None = None
        try:
            ok_act, err_act = self._activate_wechat(proc_name)
            if not ok_act:
                result = SendResult(ok=False, status="failed", detail=f"激活 macOS 微信窗口失败: {err_act}")
                return result

            # Open search bar (Cmd+F), paste target chat title, press Return
            ok_k, err_k = self._send_keystroke(proc_name, "f", ["command"])
            if not ok_k:
                result = SendResult(
                    ok=False,
                    status="failed",
                    detail=f"发送 Cmd+F 失败（请确认已授予「辅助功能」权限）: {err_k}",
                )
                return result
            time.sleep(max(0.35, self.delay_engine.sample_ui_jitter()))

            if not clip_guard.write_text(chat_title):
                result = SendResult(ok=False, status="failed", detail="写入 macOS 剪贴板失败 (pbcopy)")
                return result
            self._send_keystroke(proc_name, "a", ["command"])
            time.sleep(0.08)
            self._send_keystroke(proc_name, "v", ["command"])
            time.sleep(max(0.65, self.delay_engine.sample_ui_jitter()))
            self._send_keycode(proc_name, 36)  # Return
            time.sleep(max(0.55, self.delay_engine.sample_ui_jitter()))

            # Mandatory Accessibility header verification to prevent cross-chat misdelivery!
            verified_ok, observed_title = self._verify_active_chat_title(proc_name, chat_title)
            if self.cfg.strict_title_verify and not verified_ok:
                self._send_keycode(proc_name, 53)  # Escape
                result = SendResult(
                    ok=False,
                    status="failed",
                    detail=(
                        f"macOS 窗口标题强校验未通过！目标「{chat_title}」，"
                        f"当前识别到「{observed_title or '未知'}」，为防止串台已中止发送"
                    ),
                    verified_title=observed_title,
                    elapsed_sec=round(time.perf_counter() - t0, 2),
                )
                return result

            input_ok, input_err = self._focus_input_box(proc_name)
            if not input_ok:
                self._send_keycode(proc_name, 53)  # Escape
                result = SendResult(
                    ok=False,
                    status="failed",
                    detail=(
                        f"已核对会话标题「{observed_title or chat_title}」，但未定位/聚焦 macOS 微信消息输入框"
                        f"（{input_err}），为防误粘贴已中止发送"
                    ),
                    verified_title=observed_title,
                    elapsed_sec=round(time.perf_counter() - t0, 2),
                )
                return result

            for idx, seg in enumerate(clean_segments):
                if should_continue is not None:
                    ok_cont, cancel_reason = should_continue()
                    if not ok_cont:
                        seg_results.append({"index": idx, "status": "cancelled", "detail": cancel_reason})
                        result = SendResult(
                            ok=False,
                            status="failed",
                            cancelled=True,
                            detail=f"发送已中止（{cancel_reason}），已停止后续第 {idx + 1} 段发送",
                            verified_title=observed_title or chat_title,
                            segments_sent=sent_count,
                            segment_results=seg_results,
                            elapsed_sec=round(time.perf_counter() - t0, 2),
                        )
                        return result

                # Per-segment re-verification before segment 2+ (defends against mid-gap window/chat switch)
                if idx > 0:
                    if self.cfg.strict_title_verify:
                        re_ok, re_obs = self._verify_active_chat_title(proc_name, chat_title)
                        if not re_ok:
                            self._send_keycode(proc_name, 53)  # Escape
                            seg_results.append(
                                {"index": idx, "status": "failed", "detail": f"段间标题变更为「{re_obs or '未知'}」"}
                            )
                            result = SendResult(
                                ok=False,
                                status="failed",
                                detail=(
                                    f"第 {idx + 1} 段发送前检测到 macOS 微信会话已切换为「{re_obs or '未知'}」，"
                                    f"为防串台已中止后续发送（前 {sent_count} 段已发出）"
                                ),
                                verified_title=re_obs,
                                segments_sent=sent_count,
                                segment_results=seg_results,
                                elapsed_sec=round(time.perf_counter() - t0, 2),
                            )
                            return result
                    re_inp_ok, re_inp_err = self._focus_input_box(proc_name)
                    if not re_inp_ok:
                        self._send_keycode(proc_name, 53)  # Escape
                        seg_results.append({"index": idx, "status": "failed", "detail": re_inp_err})
                        result = SendResult(
                            ok=False,
                            status="failed",
                            detail=f"第 {idx + 1} 段发送前未能重新聚焦输入框（{re_inp_err}），已中止后续发送",
                            verified_title=observed_title or chat_title,
                            segments_sent=sent_count,
                            segment_results=seg_results,
                            elapsed_sec=round(time.perf_counter() - t0, 2),
                        )
                        return result

                if not clip_guard.write_text(seg):
                    seg_results.append({"index": idx, "status": "failed", "detail": "pbcopy failed"})
                    result = SendResult(
                        ok=False,
                        status="failed",
                        detail=f"第 {idx + 1} 段写入 macOS 剪贴板失败",
                        verified_title=observed_title or chat_title,
                        segments_sent=sent_count,
                        segment_results=seg_results,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
                    return result
                time.sleep(self.delay_engine.sample_ui_jitter() * 0.6)
                ok_v, err_v = self._send_keystroke(proc_name, "v", ["command"])
                if not ok_v:
                    seg_results.append({"index": idx, "status": "failed", "detail": err_v})
                    result = SendResult(
                        ok=False,
                        status="failed",
                        detail=f"粘贴发送失败: {err_v}",
                        verified_title=observed_title or chat_title,
                        segments_sent=sent_count,
                        segment_results=seg_results,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
                    return result
                time.sleep(self.delay_engine.sample_ui_jitter())
                enter_dispatched = True
                ok_ret, err_ret = self._send_keycode(proc_name, 36)  # Return
                if not ok_ret:
                    enter_dispatched = False
                    seg_results.append({"index": idx, "status": "unknown", "detail": err_ret})
                    result = SendResult(
                        ok=False,
                        status="unknown",
                        detail=f"第 {idx + 1} 段回车发送返回异常（是否发出不确定，请到微信核对）: {err_ret}",
                        verified_title=observed_title or chat_title,
                        segments_sent=sent_count,
                        segment_results=seg_results,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
                    return result
                enter_dispatched = False
                sent_count += 1
                seg_results.append({"index": idx, "status": "sent", "detail": "ok"})
                if idx < len(segment_gaps_sec) and segment_gaps_sec[idx] > 0:
                    ok_sleep, sleep_cancel = _sleep_interruptible(segment_gaps_sec[idx], should_continue)
                    if not ok_sleep:
                        seg_results.append(
                            {"index": idx + 1, "status": "cancelled", "detail": sleep_cancel}
                        )
                        result = SendResult(
                            ok=False,
                            status="failed",
                            cancelled=True,
                            detail=f"段间等待被中止（{sleep_cancel}），已停止后续段落发送",
                            verified_title=observed_title or chat_title,
                            segments_sent=sent_count,
                            segment_results=seg_results,
                            elapsed_sec=round(time.perf_counter() - t0, 2),
                        )
                        return result

            # Optional focus parking (e.g. "文件传输助手") so pure AX mode still gets unread badges on round 2
            park_chat = (self.cfg.park_after_send_chat or "").strip()
            if park_chat and _norm_title(park_chat) != _norm_title(chat_title):
                try:
                    time.sleep(self.delay_engine.sample_ui_jitter())
                    self._send_keystroke(proc_name, "f", ["command"])
                    time.sleep(max(0.3, self.delay_engine.sample_ui_jitter()))
                    if clip_guard.write_text(park_chat):
                        self._send_keystroke(proc_name, "a", ["command"])
                        time.sleep(0.08)
                        self._send_keystroke(proc_name, "v", ["command"])
                        time.sleep(max(0.45, self.delay_engine.sample_ui_jitter()))
                        self._send_keycode(proc_name, 36)
                except Exception:
                    pass

            result = SendResult(
                ok=True,
                status="sent",
                detail=f"已通过 macOS 辅助功能向「{chat_title}」安全发送 {sent_count} 段消息",
                verified_title=observed_title or chat_title,
                dry_run=False,
                segments_sent=sent_count,
                segment_results=seg_results,
                elapsed_sec=round(time.perf_counter() - t0, 2),
            )
            return result
        except Exception as exc:
            status_val = "unknown" if enter_dispatched else "failed"
            result = SendResult(
                ok=False,
                status=status_val,
                detail=(
                    f"第 {sent_count + 1} 段回车后发生异常（是否已发出不确定，请到微信核对）: {exc}"
                    if enter_dispatched
                    else f"macOS 微信发送过程异常: {exc}"
                ),
                segments_sent=sent_count,
                segment_results=seg_results,
                elapsed_sec=round(time.perf_counter() - t0, 2),
            )
            return result
        finally:
            clip_warn = clip_guard.restore()
            if clip_warn and result is not None and not result.clipboard_warning:
                result.clipboard_warning = clip_warn

    def probe(self) -> dict[str, Any]:
        """Read-only probe of macOS WeChat process & Accessibility readiness (never steals focus)."""
        if sys.platform != "darwin":
            return {
                "ok": False,
                "sender": self.name,
                "process": None,
                "window_ready": False,
                "detail": "当前非 macOS 系统",
            }
        procs = self._find_running_processes()
        if not procs:
            return {
                "ok": False,
                "sender": self.name,
                "process": None,
                "window_ready": False,
                "detail": "未检测到运行中的 macOS 微信（WeChat.app），请先打开并登录微信",
            }
        proc = procs[0]
        ax = self._inspect_window_light(proc["name"])
        if not ax.get("ok"):
            if ax.get("reason") == "accessibility_denied":
                return {
                    "ok": False,
                    "sender": self.name,
                    "process": proc,
                    "window_ready": False,
                    "detail": ax.get("error") or "缺少 macOS 辅助功能权限",
                }
            return {
                "ok": True,
                "sender": self.name,
                "process": proc,
                "window_ready": False,
                "detail": f"已检测到 {proc['name']} (PID {proc['pid']})，但未能读取窗口状态：{ax.get('error', '')}",
            }
        ready = bool(ax.get("window_ready"))
        return {
            "ok": True,
            "sender": self.name,
            "process": proc,
            "window_ready": ready,
            "minimized": bool(ax.get("minimized")),
            "stages": {
                "process_found": True,
                "accessibility_granted": True,
                "window_ready": ready,
            },
            "detail": (
                f"已检测到 macOS {proc['name']} (PID {proc['pid']})，主窗口可见且辅助功能发送通道就绪"
                if ready
                else f"已检测到 macOS {proc['name']} (PID {proc['pid']})，主窗口当前隐藏/最小化（发送前会自动激活并做标题强校验）"
            ),
        }
