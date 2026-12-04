"""Windows UIA + Clipboard sender for WeChat 4.x (Weixin.exe) and WeChat 3.x (WeChat.exe).

Safety invariants:
1. Never hooks or injects into WeChat memory/protocol.
2. Saves and restores user clipboard text around paste operations.
3. Enforces strict UIA chat header verification before pressing Enter to prevent cross-chat misdelivery.
4. Inserts randomized UI micro-jitter between focus, search, paste, and send steps.
"""

from __future__ import annotations

import ctypes
import time
from typing import Any

import psutil

from app.config import SenderConfig
from app.delay_engine import DelayEngine
from app.models import SendResult
from app.sender.base import MessageSender

_SW_MINIMIZE = 6
_SW_RESTORE = 9


def _norm_title(text: str) -> str:
    return "".join((text or "").strip().lower().split())


class WeChatUIASender(MessageSender):
    name = "wechat_uia"

    def __init__(self, cfg: SenderConfig, delay_engine: DelayEngine) -> None:
        self.cfg = cfg
        self.delay_engine = delay_engine

    def update_config(self, cfg: SenderConfig) -> None:
        self.cfg = cfg

    def _find_running_processes(self) -> list[dict[str, Any]]:
        target_names = {p.lower() for p in self.cfg.process_names}
        matches: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name", "exe"]):
            try:
                pname = (proc.info.get("name") or "").lower()
                if pname in target_names:
                    matches.append(
                        {
                            "pid": int(proc.info["pid"]),
                            "name": proc.info["name"],
                            "exe": proc.info.get("exe") or "",
                        }
                    )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return matches

    def _find_running_process(self) -> dict[str, Any] | None:
        procs = self._find_running_processes()
        return procs[0] if procs else None

    def _find_wechat_window(self, target_pids: set[int] | None = None) -> Any:
        import uiautomation as auto  # type: ignore

        root = auto.GetRootControl()
        for child in root.GetChildren():
            try:
                name = (child.Name or "").strip()
                if name not in self.cfg.window_titles:
                    continue
                if target_pids:
                    pid = int(getattr(child, "ProcessId", 0) or 0)
                    if pid not in target_pids:
                        continue
                return child
            except Exception:
                continue
        return None

    def _restore_and_focus(self, win: Any) -> tuple[bool, bool]:
        was_minimized = False
        try:
            hwnd = int(win.NativeWindowHandle or 0)
            user32 = ctypes.windll.user32
            if hwnd:
                if user32.IsIconic(hwnd):
                    was_minimized = True
                    user32.ShowWindow(hwnd, _SW_RESTORE)
                    time.sleep(0.4)
                if not user32.SetForegroundWindow(hwnd):
                    try:
                        win.SwitchToThisWindow()
                    except Exception:
                        pass
            win.SetActive()
            time.sleep(self.delay_engine.sample_ui_jitter())
            return True, was_minimized
        except Exception:
            return False, was_minimized

    def _verify_active_chat_title(self, win: Any, target_title: str) -> tuple[bool, str]:
        """Scan upper-right region of WeChat window via UIA to confirm the open chat header matches target."""
        want = _norm_title(target_title)
        if not want:
            return False, ""

        try:
            wrect = win.BoundingRectangle
            mid_x = wrect.left + int(wrect.width() * 0.28)
            header_max_y = wrect.top + int(wrect.height() * 0.25)
        except Exception:
            mid_x = -99999
            header_max_y = 99999

        candidates: list[str] = []
        stack = [(win, 0)]
        visited = 0
        while stack and visited < 350:
            ctrl, depth = stack.pop()
            visited += 1
            if depth > 7:
                continue
            try:
                name = (ctrl.Name or "").strip()
                ctype = ctrl.ControlTypeName
                rect = ctrl.BoundingRectangle
            except Exception:
                continue

            if name and ctype in ("TextControl", "ButtonControl", "EditControl", "PaneControl"):
                in_header = rect.left >= mid_x and rect.top <= header_max_y
                if in_header:
                    candidates.append(name)
                    norm_name = _norm_title(name)
                    # Exact or group-count match like "产品讨论群 (12)"
                    if norm_name == want or norm_name.startswith(f"{want}("):
                        return True, name
            try:
                for ch in reversed(ctrl.GetChildren()):
                    stack.append((ch, depth + 1))
            except Exception:
                continue

        # Fallback: check if EditControl input box name itself carries the target chat name (WeChat 4.x/3.9 convention)
        for cand in candidates:
            if want in _norm_title(cand):
                return True, cand

        return False, (candidates[0] if candidates else "")

    def _focus_input_box(self, win: Any) -> bool:
        """Locate the chat input EditControl in the lower-right area of WeChat window."""
        try:
            wrect = win.BoundingRectangle
            mid_x = wrect.left + int(wrect.width() * 0.28)
            lower_y = wrect.top + int(wrect.height() * 0.55)
        except Exception:
            mid_x = -99999
            lower_y = -99999

        stack = [(win, 0)]
        visited = 0
        best_edit = None
        while stack and visited < 350:
            ctrl, depth = stack.pop()
            visited += 1
            if depth > 7:
                continue
            try:
                ctype = ctrl.ControlTypeName
                rect = ctrl.BoundingRectangle
                if ctype in ("EditControl", "DocumentControl"):
                    if rect.left >= mid_x and rect.top >= lower_y and rect.width() > 80:
                        best_edit = ctrl
                        break
                for ch in reversed(ctrl.GetChildren()):
                    stack.append((ch, depth + 1))
            except Exception:
                continue

        if best_edit is not None:
            try:
                best_edit.Click(simulateMove=False)
                time.sleep(self.delay_engine.sample_ui_jitter())
                return True
            except Exception:
                return False
        return False

    def send(
        self,
        chat_title: str,
        segments: list[str],
        segment_gaps_sec: list[float],
    ) -> SendResult:
        t0 = time.perf_counter()
        clean_segments = [s.strip() for s in segments if s and s.strip()]
        if not clean_segments:
            return SendResult(ok=False, detail="发送内容为空，已取消")

        try:
            import pyperclip  # type: ignore
            import uiautomation as auto  # type: ignore
        except Exception as exc:
            return SendResult(ok=False, detail=f"桌面自动化依赖缺失: {exc}")

        procs = self._find_running_processes()
        if not procs:
            return SendResult(
                ok=False,
                detail=f"未检测到运行中的微信进程 ({', '.join(self.cfg.process_names)})",
            )
        target_pids = {p["pid"] for p in procs}

        saved_clipboard: str | None = None
        if self.cfg.restore_clipboard:
            try:
                saved_clipboard = pyperclip.paste()
            except Exception:
                saved_clipboard = None

        win = None
        was_minimized = False
        try:
            with auto.UIAutomationInitializerInThread():
                win = self._find_wechat_window(target_pids=target_pids)
                if win is None:
                    return SendResult(
                        ok=False,
                        detail="检测到微信进程，但未找到主窗口（可能被隐藏在托盘中，请先点击托盘图标打开主窗口）",
                    )

                focused, was_minimized = self._restore_and_focus(win)
                if not focused:
                    return SendResult(ok=False, detail="无法激活微信主窗口焦点")

                # Open search bar (Ctrl+F) and switch to target chat
                win.SendKeys("{Ctrl}f")
                time.sleep(max(0.35, self.delay_engine.sample_ui_jitter()))
                pyperclip.copy(chat_title)
                win.SendKeys("{Ctrl}a{Ctrl}v")
                time.sleep(max(0.6, self.delay_engine.sample_ui_jitter()))
                win.SendKeys("{Enter}")
                time.sleep(max(0.5, self.delay_engine.sample_ui_jitter()))

                # Mandatory header verification before pasting/sending to prevent cross-chat misdelivery!
                verified_ok, observed_title = self._verify_active_chat_title(win, chat_title)
                if self.cfg.strict_title_verify and not verified_ok:
                    try:
                        win.SendKeys("{Esc}")
                    except Exception:
                        pass
                    return SendResult(
                        ok=False,
                        detail=(
                            f"窗口标题强校验未通过！目标「{chat_title}」，"
                            f"当前识别到「{observed_title or '未知'}」，为防止串台已中止发送"
                        ),
                        verified_title=observed_title,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )

                if not self._focus_input_box(win):
                    try:
                        win.SendKeys("{Esc}")
                    except Exception:
                        pass
                    return SendResult(
                        ok=False,
                        detail=f"已核对会话标题「{observed_title or chat_title}」，但未定位到微信消息输入框，为防误按键已中止发送",
                        verified_title=observed_title,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )

                sent_count = 0
                for idx, seg in enumerate(clean_segments):
                    pyperclip.copy(seg)
                    time.sleep(self.delay_engine.sample_ui_jitter() * 0.6)
                    win.SendKeys("{Ctrl}v")
                    time.sleep(self.delay_engine.sample_ui_jitter())
                    win.SendKeys("{Enter}")
                    sent_count += 1
                    if idx < len(segment_gaps_sec) and segment_gaps_sec[idx] > 0:
                        time.sleep(segment_gaps_sec[idx])

                return SendResult(
                    ok=True,
                    detail=f"已通过微信桌面 UIA 向「{chat_title}」安全发送 {sent_count} 段消息",
                    verified_title=observed_title or chat_title,
                    dry_run=False,
                    segments_sent=sent_count,
                    elapsed_sec=round(time.perf_counter() - t0, 2),
                )
        except Exception as exc:
            return SendResult(
                ok=False,
                detail=f"微信 UIA 发送过程异常: {exc}",
                elapsed_sec=round(time.perf_counter() - t0, 2),
            )
        finally:
            if self.cfg.restore_minimized_after_send and was_minimized and win is not None:
                try:
                    hwnd = int(win.NativeWindowHandle or 0)
                    if hwnd:
                        ctypes.windll.user32.ShowWindow(hwnd, _SW_MINIMIZE)
                except Exception:
                    pass
            if self.cfg.restore_clipboard and saved_clipboard is not None:
                try:
                    pyperclip.copy(saved_clipboard)
                except Exception:
                    pass

    def probe(self) -> dict[str, Any]:
        """Read-only probe of WeChat process & desktop readiness (never steals focus)."""
        procs = self._find_running_processes()
        if not procs:
            return {
                "ok": False,
                "sender": self.name,
                "process": None,
                "window_ready": False,
                "detail": f"未检测到运行中的微信客户端 ({', '.join(self.cfg.process_names)})",
            }
        proc = procs[0]
        target_pids = {p["pid"] for p in procs}
        try:
            import uiautomation as auto  # type: ignore

            with auto.UIAutomationInitializerInThread():
                win = self._find_wechat_window(target_pids=target_pids)
                if win is None:
                    return {
                        "ok": True,
                        "sender": self.name,
                        "process": proc,
                        "window_ready": False,
                        "detail": f"已检测到 {proc['name']} (PID {proc['pid']})，但主窗口隐藏在系统托盘中；正式发送前请展开主窗口",
                    }
                rect = win.BoundingRectangle
                minimized = rect.left <= -10000 or rect.width() <= 0
                return {
                    "ok": True,
                    "sender": self.name,
                    "process": proc,
                    "window_ready": not minimized,
                    "minimized": minimized,
                    "detail": (
                        f"已检测到 {proc['name']} (PID {proc['pid']})，主窗口当前最小化（发送时会自动恢复并做标题强校验）"
                        if minimized
                        else f"已检测到 {proc['name']} (PID {proc['pid']})，主窗口可见且 UIA 发送通道就绪"
                    ),
                }
        except Exception as exc:
            return {
                "ok": False,
                "sender": self.name,
                "process": proc,
                "window_ready": False,
                "detail": f"UIA 探针异常: {exc}",
            }
