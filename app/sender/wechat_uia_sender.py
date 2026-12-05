"""Windows UIA + Clipboard sender for WeChat 4.x (Weixin.exe) and WeChat 3.x (WeChat.exe).

Safety invariants:
1. Never hooks or injects into WeChat memory/protocol.
2. Saves and restores user clipboard text around paste operations.
3. Enforces strict UIA chat header verification before pressing Enter to prevent cross-chat misdelivery.
4. Inserts randomized UI micro-jitter between focus, search, paste, and send steps.
"""

from __future__ import annotations

import ctypes
import re
import sys
import time
from typing import Any

import psutil

from app.config import SenderConfig
from app.delay_engine import DelayEngine
from app.models import SendResult
from app.sender.base import ContinueCheck, MessageSender

_SW_MINIMIZE = 6
_SW_RESTORE = 9

# Safe serializable Win32 clipboard formats (HGLOBAL memory handles)
_CF_TEXT = 1
_CF_DIB = 8
_CF_OEMTEXT = 7
_CF_UNICODETEXT = 13
_CF_HDROP = 15
_CF_DIBV5 = 17
_SAFE_STANDARD_FORMATS = {_CF_TEXT, _CF_OEMTEXT, _CF_UNICODETEXT, _CF_DIB, _CF_DIBV5, _CF_HDROP}
_SAFE_NAMED_FORMATS = {"HTML Format", "Rich Text Format", "PNG", "image/png", "image/jpeg"}
_GMEM_MOVEABLE = 0x0002
_MAX_CLIPBOARD_SNAPSHOT_BYTES = 25 * 1024 * 1024


def _sleep_interruptible(duration: float, should_continue: ContinueCheck | None) -> tuple[bool, str]:
    """Sleep in small slices while checking should_continue so pause/takeover cancels immediately."""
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


class _WindowsClipboardGuard:
    """Multi-format Win32 clipboard backup/restore with external-modification guard (falls back to pyperclip)."""

    def __init__(self, pyperclip_mod: Any, *, enabled: bool = True) -> None:
        self._pyperclip = pyperclip_mod
        self.enabled = enabled
        self._use_win32 = (
            enabled
            and sys.platform == "win32"
            and getattr(pyperclip_mod, "__file__", None) is not None
            and hasattr(ctypes, "windll")
        )
        self._saved_formats: list[tuple[int, bytes]] = []
        self._saved_text: str | None = None
        self._last_written_seq: int | None = None
        self._last_written_text: str | None = None
        self.warning: str = ""

    @staticmethod
    def _get_seq() -> int | None:
        try:
            return int(ctypes.windll.user32.GetClipboardSequenceNumber())
        except Exception:
            return None

    def snapshot(self) -> None:
        if not self.enabled:
            return
        if self._use_win32:
            try:
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32
                kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
                kernel32.GlobalLock.restype = ctypes.c_void_p
                kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
                kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
                kernel32.GlobalSize.restype = ctypes.c_size_t
                user32.GetClipboardData.restype = ctypes.c_void_p
                user32.GetClipboardFormatNameW.argtypes = [ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_int]

                if user32.OpenClipboard(None):
                    try:
                        total_bytes = 0
                        unsupported_non_text = False
                        fmt = user32.EnumClipboardFormats(0)
                        while fmt:
                            is_safe = fmt in _SAFE_STANDARD_FORMATS
                            if not is_safe and fmt >= 0xC000:
                                buf = ctypes.create_unicode_buffer(128)
                                if user32.GetClipboardFormatNameW(fmt, buf, 128):
                                    is_safe = buf.value in _SAFE_NAMED_FORMATS
                            if is_safe:
                                handle = user32.GetClipboardData(fmt)
                                if handle:
                                    size = int(kernel32.GlobalSize(handle) or 0)
                                    if 0 < size <= _MAX_CLIPBOARD_SNAPSHOT_BYTES - total_bytes:
                                        ptr = kernel32.GlobalLock(handle)
                                        if ptr:
                                            try:
                                                raw = ctypes.string_at(ptr, size)
                                                self._saved_formats.append((int(fmt), raw))
                                                total_bytes += size
                                            finally:
                                                kernel32.GlobalUnlock(handle)
                                    elif size > _MAX_CLIPBOARD_SNAPSHOT_BYTES - total_bytes:
                                        unsupported_non_text = True
                            elif fmt not in (2, 16, 17):  # Ignore auto-synthesized CF_BITMAP/CF_LOCALE
                                unsupported_non_text = True
                            fmt = user32.EnumClipboardFormats(fmt)
                        if unsupported_non_text and not self._saved_formats:
                            self.warning = "发送前剪贴板包含超大或特殊非文本对象，无法完整备份"
                        self._last_written_seq = self._get_seq()
                    finally:
                        user32.CloseClipboard()
                    return
            except Exception:
                # Fall back to text backup cleanly
                self._use_win32 = False

        try:
            self._saved_text = self._pyperclip.paste()
        except Exception:
            self._saved_text = None

    def write_text(self, text: str) -> None:
        self._pyperclip.copy(text)
        self._last_written_text = text
        if self._use_win32:
            self._last_written_seq = self._get_seq()

    def restore(self) -> str:
        if not self.enabled:
            return ""
        if self._use_win32:
            cur_seq = self._get_seq()
            if (
                self._last_written_seq is not None
                and cur_seq is not None
                and cur_seq != self._last_written_seq
            ):
                self.warning = "发送期间检测到用户新复制了剪贴板内容，已保留新内容未覆盖"
                return self.warning
            if not self._saved_formats:
                return self.warning
            try:
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32
                kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
                kernel32.GlobalAlloc.restype = ctypes.c_void_p
                kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
                kernel32.GlobalLock.restype = ctypes.c_void_p
                kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
                kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
                user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
                user32.SetClipboardData.restype = ctypes.c_void_p

                if user32.OpenClipboard(None):
                    try:
                        user32.EmptyClipboard()
                        for fmt, raw in self._saved_formats:
                            hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(raw))
                            if not hmem:
                                continue
                            ptr = kernel32.GlobalLock(hmem)
                            if not ptr:
                                kernel32.GlobalFree(hmem)
                                continue
                            try:
                                ctypes.memmove(ptr, raw, len(raw))
                            finally:
                                kernel32.GlobalUnlock(hmem)
                            if not user32.SetClipboardData(fmt, hmem):
                                kernel32.GlobalFree(hmem)
                    finally:
                        user32.CloseClipboard()
                return self.warning
            except Exception as exc:
                self.warning = f"多格式剪贴板恢复异常: {exc}"
                return self.warning

        if self._saved_text is None:
            return self.warning
        try:
            cur_clip = self._pyperclip.paste()
            if (
                self._last_written_text is not None
                and isinstance(cur_clip, str)
                and cur_clip != self._last_written_text
                and cur_clip != self._saved_text
            ):
                self.warning = "发送期间检测到用户新复制了剪贴板内容，已保留新内容未覆盖"
                return self.warning
            self._pyperclip.copy(self._saved_text)
        except Exception:
            pass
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
        """Scan upper-right chat title bar via UIA (Fail-Closed, excluding inputs) to prevent cross-chat misdelivery."""
        want = _norm_title(target_title)
        if not want:
            return False, ""

        try:
            wrect = win.BoundingRectangle
            w_width = wrect.width()
            w_height = wrect.height()
            if w_width <= 0 or w_height <= 0:
                return False, ""
            mid_x = wrect.left + int(w_width * 0.28)
            header_min_y = wrect.top - 5
            header_max_y = wrect.top + min(90, int(w_height * 0.14))
        except Exception:
            # Fail-Closed: never fall back to full-window scan when coordinates cannot be read
            return False, ""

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

            # Strictly exclude input controls (EditControl/DocumentControl) so search/input text cannot spoof headers
            if name and ctype in ("TextControl", "ButtonControl", "PaneControl"):
                in_header = (
                    rect.width() > 0
                    and rect.height() > 0
                    and rect.left >= mid_x
                    and header_min_y <= rect.top <= header_max_y
                )
                if in_header:
                    candidates.append(name)
                    if _title_matches(name, target_title):
                        return True, name
            try:
                for ch in reversed(ctrl.GetChildren()):
                    stack.append((ch, depth + 1))
            except Exception:
                continue

        return False, (candidates[0] if candidates else "")

    def _find_input_box(self, win: Any) -> Any:
        """Locate the chat input EditControl in the lower-right area of WeChat window."""
        try:
            wrect = win.BoundingRectangle
            mid_x = wrect.left + int(wrect.width() * 0.28)
            lower_y = wrect.top + int(wrect.height() * 0.55)
        except Exception:
            return None

        stack = [(win, 0)]
        visited = 0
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
                        return ctrl
                for ch in reversed(ctrl.GetChildren()):
                    stack.append((ch, depth + 1))
            except Exception:
                continue
        return None

    def _focus_input_box(self, win: Any) -> bool:
        """Locate and click the chat input EditControl in the lower-right area of WeChat window."""
        best_edit = self._find_input_box(win)
        if best_edit is not None:
            try:
                best_edit.Click(simulateMove=False)
                time.sleep(self.delay_engine.sample_ui_jitter())
                return True
            except Exception:
                return False
        return False

    def _read_input_box_text(self, win: Any) -> str | None:
        """Best-effort read of remaining text in the chat input box after Enter (None if unreadable)."""
        edit = self._find_input_box(win)
        if edit is None:
            return None
        try:
            vp = edit.GetValuePattern()
            if vp is not None:
                val = getattr(vp, "Value", None)
                if isinstance(val, str):
                    return val
        except Exception:
            pass
        return None

    def send(
        self,
        chat_title: str,
        segments: list[str],
        segment_gaps_sec: list[float],
        *,
        should_continue: ContinueCheck | None = None,
    ) -> SendResult:
        t0 = time.perf_counter()
        clean_segments = [s.strip() for s in segments if s and s.strip()]
        if not clean_segments:
            return SendResult(ok=False, status="failed", detail="发送内容为空，已取消")

        try:
            import pyperclip  # type: ignore
            import uiautomation as auto  # type: ignore
        except Exception as exc:
            return SendResult(ok=False, status="failed", detail=f"桌面自动化依赖缺失: {exc}")

        procs = self._find_running_processes()
        if not procs:
            return SendResult(
                ok=False,
                status="failed",
                detail=f"未检测到运行中的微信进程 ({', '.join(self.cfg.process_names)})",
            )
        target_pids = {p["pid"] for p in procs}

        clip_guard = _WindowsClipboardGuard(pyperclip, enabled=self.cfg.restore_clipboard)
        clip_guard.snapshot()

        win = None
        was_minimized = False
        sent_count = 0
        seg_results: list[dict[str, Any]] = []
        enter_dispatched = False
        result: SendResult | None = None
        try:
            with auto.UIAutomationInitializerInThread():
                win = self._find_wechat_window(target_pids=target_pids)
                if win is None:
                    result = SendResult(
                        ok=False,
                        status="failed",
                        detail="检测到微信进程，但未找到主窗口（可能被隐藏在托盘中，请先点击托盘图标打开主窗口）",
                    )
                    return result

                focused, was_minimized = self._restore_and_focus(win)
                if not focused:
                    result = SendResult(ok=False, status="failed", detail="无法激活微信主窗口焦点")
                    return result

                # Open search bar (Ctrl+F) and switch to target chat
                win.SendKeys("{Ctrl}f")
                time.sleep(max(0.35, self.delay_engine.sample_ui_jitter()))
                clip_guard.write_text(chat_title)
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
                    result = SendResult(
                        ok=False,
                        status="failed",
                        detail=(
                            f"窗口标题强校验未通过！目标「{chat_title}」，"
                            f"当前识别到「{observed_title or '未知'}」，为防止串台已中止发送"
                        ),
                        verified_title=observed_title,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
                    return result

                if not self._focus_input_box(win):
                    try:
                        win.SendKeys("{Esc}")
                    except Exception:
                        pass
                    result = SendResult(
                        ok=False,
                        status="failed",
                        detail=f"已核对会话标题「{observed_title or chat_title}」，但未定位到微信消息输入框，为防误按键已中止发送",
                        verified_title=observed_title,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
                    return result

                for idx, seg in enumerate(clean_segments):
                    # Check pause / human-takeover cancellation before every segment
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

                    # Re-verify chat header & re-focus input before every subsequent segment (prevents mid-gap chat switch!)
                    if idx > 0:
                        if self.cfg.strict_title_verify:
                            re_ok, re_obs = self._verify_active_chat_title(win, chat_title)
                            if not re_ok:
                                try:
                                    win.SendKeys("{Esc}")
                                except Exception:
                                    pass
                                seg_results.append(
                                    {"index": idx, "status": "failed", "detail": f"段间标题变更为「{re_obs or '未知'}」"}
                                )
                                result = SendResult(
                                    ok=False,
                                    status="failed",
                                    detail=(
                                        f"第 {idx + 1} 段发送前检测到会话标题已切换为「{re_obs or '未知'}」，"
                                        f"为防串台已中止后续发送（前 {sent_count} 段已发出）"
                                    ),
                                    verified_title=re_obs,
                                    segments_sent=sent_count,
                                    segment_results=seg_results,
                                    elapsed_sec=round(time.perf_counter() - t0, 2),
                                )
                                return result
                        if not self._focus_input_box(win):
                            try:
                                win.SendKeys("{Esc}")
                            except Exception:
                                pass
                            seg_results.append({"index": idx, "status": "failed", "detail": "段间重新聚焦输入框失败"})
                            result = SendResult(
                                ok=False,
                                status="failed",
                                detail=f"第 {idx + 1} 段发送前未能重新聚焦微信输入框，已中止后续发送",
                                verified_title=observed_title or chat_title,
                                segments_sent=sent_count,
                                segment_results=seg_results,
                                elapsed_sec=round(time.perf_counter() - t0, 2),
                            )
                            return result

                    clip_guard.write_text(seg)
                    time.sleep(self.delay_engine.sample_ui_jitter() * 0.6)
                    win.SendKeys("{Ctrl}v")
                    time.sleep(self.delay_engine.sample_ui_jitter())
                    enter_dispatched = True
                    win.SendKeys("{Enter}")

                    # Best-effort check: if exact pasted text is STILL sitting unsent in input box, do NOT mark sent!
                    time.sleep(0.12)
                    rem_text = self._read_input_box_text(win)
                    if rem_text is not None and _norm_title(rem_text) == _norm_title(seg):
                        enter_dispatched = False
                        seg_results.append(
                            {"index": idx, "status": "unknown", "detail": "回车后输入框仍残留相同正文"}
                        )
                        result = SendResult(
                            ok=False,
                            status="unknown",
                            detail=f"第 {idx + 1} 段按下回车后输入框仍残留原文本，无法确认是否发出，请先到微信核对",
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

                # Optional focus parking (e.g. "文件传输助手") so pure UIA mode still gets unread badges on round 2
                park_chat = (self.cfg.park_after_send_chat or "").strip()
                if park_chat and _norm_title(park_chat) != _norm_title(chat_title):
                    try:
                        time.sleep(self.delay_engine.sample_ui_jitter())
                        win.SendKeys("{Ctrl}f")
                        time.sleep(max(0.3, self.delay_engine.sample_ui_jitter()))
                        clip_guard.write_text(park_chat)
                        win.SendKeys("{Ctrl}a{Ctrl}v")
                        time.sleep(max(0.45, self.delay_engine.sample_ui_jitter()))
                        win.SendKeys("{Enter}")
                    except Exception:
                        pass

                result = SendResult(
                    ok=True,
                    status="sent",
                    detail=f"已通过微信桌面 UIA 向「{chat_title}」安全发送 {sent_count} 段消息",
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
                    else f"微信 UIA 发送过程异常: {exc}"
                ),
                segments_sent=sent_count,
                segment_results=seg_results,
                elapsed_sec=round(time.perf_counter() - t0, 2),
            )
            return result
        finally:
            if self.cfg.restore_minimized_after_send and was_minimized and win is not None:
                try:
                    hwnd = int(win.NativeWindowHandle or 0)
                    if hwnd:
                        ctypes.windll.user32.ShowWindow(hwnd, _SW_MINIMIZE)
                except Exception:
                    pass
            clip_warn = clip_guard.restore()
            if clip_warn and result is not None and not result.clipboard_warning:
                result.clipboard_warning = clip_warn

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
