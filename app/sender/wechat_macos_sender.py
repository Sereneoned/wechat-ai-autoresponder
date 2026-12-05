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
from app.models import SendResult
from app.sender.base import MessageSender

_MACOS_DEFAULT_PROCS = ("WeChat", "Weixin")
_UTF8_ENV_HINT = {"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}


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
    var limit = Math.min(elems.length, 320);
    for (var i = 0; i < limit; i++) {{
      var el = elems[i];
      try {{
        var role = String(el.role() || "");
        if (role !== "AXStaticText" && role !== "AXButton") continue;
        var ep = el.position();
        if (!ep || ep.length < 2) continue;
        if (ep[0] < midX || ep[1] < minY || ep[1] > maxY) continue;
        var txt = "";
        try {{ txt = String(el.value() || "").trim(); }} catch (e) {{}}
        if (!txt) {{
          try {{ txt = String(el.title() || "").trim(); }} catch (e) {{}}
        }}
        if (!txt) {{
          try {{ txt = String(el.name() || "").trim(); }} catch (e) {{}}
        }}
        if (!txt) {{
          try {{ txt = String(el.description() || "").trim(); }} catch (e) {{}}
        }}
        if (txt && txt.length <= 120 && cands.indexOf(txt) === -1) {{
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
    var limit = Math.min(elems.length, 360);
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
        wanted = {p.lower() for p in self._effective_process_names()}
        matches: list[dict[str, Any]] = []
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
        return matches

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
    ) -> SendResult:
        t0 = time.perf_counter()
        if sys.platform != "darwin":
            return SendResult(ok=False, detail="WeChatMacOSSender 仅支持在 macOS 上运行")

        clean_segments = [s.strip() for s in segments if s and s.strip()]
        if not clean_segments:
            return SendResult(ok=False, detail="发送内容为空，已取消")

        procs = self._find_running_processes()
        if not procs:
            return SendResult(
                ok=False,
                detail=f"未检测到运行中的 macOS 微信进程 ({', '.join(self._effective_process_names())})",
            )
        proc_name = procs[0]["name"]

        saved_clipboard: str | None = _pbpaste() if self.cfg.restore_clipboard else None
        sent_count = 0
        try:
            ok_act, err_act = self._activate_wechat(proc_name)
            if not ok_act:
                return SendResult(ok=False, detail=f"激活 macOS 微信窗口失败: {err_act}")

            # Open search bar (Cmd+F), paste target chat title, press Return
            ok_k, err_k = self._send_keystroke(proc_name, "f", ["command"])
            if not ok_k:
                return SendResult(
                    ok=False,
                    detail=f"发送 Cmd+F 失败（请确认已授予「辅助功能」权限）: {err_k}",
                )
            time.sleep(max(0.35, self.delay_engine.sample_ui_jitter()))

            if not _pbcopy(chat_title):
                return SendResult(ok=False, detail="写入 macOS 剪贴板失败 (pbcopy)")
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
                return SendResult(
                    ok=False,
                    detail=(
                        f"macOS 窗口标题强校验未通过！目标「{chat_title}」，"
                        f"当前识别到「{observed_title or '未知'}」，为防止串台已中止发送"
                    ),
                    verified_title=observed_title,
                    elapsed_sec=round(time.perf_counter() - t0, 2),
                )

            input_ok, input_err = self._focus_input_box(proc_name)
            if not input_ok:
                self._send_keycode(proc_name, 53)  # Escape
                return SendResult(
                    ok=False,
                    detail=(
                        f"已核对会话标题「{observed_title or chat_title}」，但未定位/聚焦 macOS 微信消息输入框"
                        f"（{input_err}），为防误粘贴已中止发送"
                    ),
                    verified_title=observed_title,
                    elapsed_sec=round(time.perf_counter() - t0, 2),
                )

            for idx, seg in enumerate(clean_segments):
                if not _pbcopy(seg):
                    return SendResult(
                        ok=False,
                        detail=f"第 {idx + 1} 段写入 macOS 剪贴板失败",
                        verified_title=observed_title or chat_title,
                        segments_sent=sent_count,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
                time.sleep(self.delay_engine.sample_ui_jitter() * 0.6)
                ok_v, err_v = self._send_keystroke(proc_name, "v", ["command"])
                if not ok_v:
                    return SendResult(
                        ok=False,
                        detail=f"粘贴发送失败: {err_v}",
                        verified_title=observed_title or chat_title,
                        segments_sent=sent_count,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
                time.sleep(self.delay_engine.sample_ui_jitter())
                ok_ret, err_ret = self._send_keycode(proc_name, 36)  # Return
                if not ok_ret:
                    return SendResult(
                        ok=False,
                        detail=f"回车发送失败: {err_ret}",
                        verified_title=observed_title or chat_title,
                        segments_sent=sent_count,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
                sent_count += 1
                if idx < len(segment_gaps_sec) and segment_gaps_sec[idx] > 0:
                    time.sleep(segment_gaps_sec[idx])

            # Optional focus parking (e.g. "文件传输助手") so pure AX mode still gets unread badges on round 2
            park_chat = (self.cfg.park_after_send_chat or "").strip()
            if park_chat and _norm_title(park_chat) != _norm_title(chat_title):
                try:
                    time.sleep(self.delay_engine.sample_ui_jitter())
                    self._send_keystroke(proc_name, "f", ["command"])
                    time.sleep(max(0.3, self.delay_engine.sample_ui_jitter()))
                    if _pbcopy(park_chat):
                        self._send_keystroke(proc_name, "a", ["command"])
                        time.sleep(0.08)
                        self._send_keystroke(proc_name, "v", ["command"])
                        time.sleep(max(0.45, self.delay_engine.sample_ui_jitter()))
                        self._send_keycode(proc_name, 36)
                except Exception:
                    pass

            return SendResult(
                ok=True,
                detail=f"已通过 macOS 辅助功能向「{chat_title}」安全发送 {sent_count} 段消息",
                verified_title=observed_title or chat_title,
                dry_run=False,
                segments_sent=sent_count,
                elapsed_sec=round(time.perf_counter() - t0, 2),
            )
        except Exception as exc:
            return SendResult(
                ok=False,
                detail=f"macOS 微信发送过程异常: {exc}",
                segments_sent=sent_count,
                elapsed_sec=round(time.perf_counter() - t0, 2),
            )
        finally:
            if self.cfg.restore_clipboard and saved_clipboard is not None:
                _pbcopy(saved_clipboard)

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
            "detail": (
                f"已检测到 macOS {proc['name']} (PID {proc['pid']})，主窗口可见且辅助功能发送通道就绪"
                if ready
                else f"已检测到 macOS {proc['name']} (PID {proc['pid']})，主窗口当前隐藏/最小化（发送前会自动激活并做标题强校验）"
            ),
        }
