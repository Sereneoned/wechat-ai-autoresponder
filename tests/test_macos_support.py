"""Unit tests for macOS Accessibility sender, pure-AX listener, and Darwin platform routing."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

from app.config import AppConfig, DelayConfig, SenderConfig
from app.delay_engine import DelayEngine
from app.engine import AutoResponderEngine
from app.listeners.macos_ax_listener import WeChatMacOSAXListener
from app.llm.factory import MockEchoProvider
from app.sender import wechat_macos_sender as mac_sender_mod
from app.sender.wechat_macos_sender import WeChatMacOSSender


def _fast_delay() -> DelayEngine:
    return DelayEngine(
        DelayConfig(
            ui_step_min_sec=0.05,
            ui_step_max_sec=0.05,
            split_gap_min_sec=0.1,
            split_gap_max_sec=0.1,
        )
    )


def test_macos_sender_happy_path_and_clipboard_restore():
    # Even with Windows-style `.exe` config, macOS sender must normalize to `WeChat`
    cfg = SenderConfig(process_names=["Weixin.exe", "WeChat.exe"], strict_title_verify=True, restore_clipboard=True)
    sender = WeChatMacOSSender(cfg, _fast_delay())

    copied: list[str] = []
    scripts: list[tuple[str, str]] = []

    def fake_osascript(script: str, *, lang: str = "AppleScript", timeout: float = 8.0):
        scripts.append((lang, script))
        if lang.lower() in ("javascript", "jxa"):
            return (
                0,
                json.dumps(
                    {
                        "ok": True,
                        "window_ready": True,
                        "minimized": False,
                        "window_title": "微信",
                        "header_candidates": ["产品讨论群 (12)"],
                    }
                ),
                "",
            )
        return 0, "", ""

    with (
        mock.patch.object(mac_sender_mod.sys, "platform", "darwin"),
        mock.patch.object(sender, "_find_running_processes", return_value=[{"pid": 4321, "name": "WeChat", "exe": "/Applications/WeChat.app/Contents/MacOS/WeChat"}]),
        mock.patch.object(mac_sender_mod, "_pbpaste", return_value="USER_ORIGINAL_CLIPBOARD"),
        mock.patch.object(mac_sender_mod, "_pbcopy", side_effect=lambda s: (copied.append(s) or True)),
        mock.patch.object(mac_sender_mod, "_run_osascript", side_effect=fake_osascript),
    ):
        res = sender.send("产品讨论群", ["第一段你好", "第二段补充"], [0.05])

    assert res.ok is True
    assert res.segments_sent == 2
    assert res.verified_title == "产品讨论群 (12)"
    # Search target -> seg 1 -> seg 2 -> original clipboard restored!
    assert copied == ["产品讨论群", "第一段你好", "第二段补充", "USER_ORIGINAL_CLIPBOARD"]
    # Verify Cmd+F search shortcut was issued
    assert any('keystroke "f" using {command down}' in sc for _, sc in scripts)


def test_macos_sender_aborts_and_escapes_on_title_mismatch():
    cfg = SenderConfig(process_names=["WeChat"], strict_title_verify=True, restore_clipboard=True)
    sender = WeChatMacOSSender(cfg, _fast_delay())

    copied: list[str] = []
    scripts: list[str] = []

    def fake_osascript(script: str, *, lang: str = "AppleScript", timeout: float = 8.0):
        scripts.append(script)
        if lang.lower() in ("javascript", "jxa"):
            return (
                0,
                json.dumps(
                    {
                        "ok": True,
                        "window_ready": True,
                        "minimized": False,
                        "header_candidates": ["公司大老板"],
                    }
                ),
                "",
            )
        return 0, "", ""

    with (
        mock.patch.object(mac_sender_mod.sys, "platform", "darwin"),
        mock.patch.object(sender, "_find_running_processes", return_value=[{"pid": 4321, "name": "WeChat", "exe": ""}]),
        mock.patch.object(mac_sender_mod, "_pbpaste", return_value="ORIG"),
        mock.patch.object(mac_sender_mod, "_pbcopy", side_effect=lambda s: (copied.append(s) or True)),
        mock.patch.object(mac_sender_mod, "_run_osascript", side_effect=fake_osascript),
    ):
        res = sender.send("Alex", ["绝对不能错发给老板的话"], [])

    assert res.ok is False
    assert "标题强校验未通过" in res.detail
    assert res.verified_title == "公司大老板"
    # Escape (key code 53) sent, reply message NEVER copied, original clipboard restored
    assert any("key code 53" in sc for sc in scripts)
    assert "绝对不能错发给老板的话" not in copied
    assert copied[-1] == "ORIG"


def test_macos_sender_probe_reports_accessibility_permission_hint():
    sender = WeChatMacOSSender(SenderConfig(), _fast_delay())
    with (
        mock.patch.object(mac_sender_mod.sys, "platform", "darwin"),
        mock.patch.object(sender, "_find_running_processes", return_value=[{"pid": 999, "name": "WeChat", "exe": ""}]),
        mock.patch.object(
            mac_sender_mod,
            "_run_osascript",
            return_value=(1, "", "execution error: System Events got an error: osascript is not allowed assistive access. (-1719)"),
        ),
    ):
        probe = sender.probe()

    assert probe["ok"] is False
    assert probe["window_ready"] is False
    assert "辅助功能" in probe["detail"]


def test_macos_ax_listener_incremental_polling_and_group_at_detection():
    listener = WeChatMacOSAXListener(ignore_history_on_start=True)

    scan_1 = {
        "ok": True,
        "items": [
            {"raw": "Alex\n昨天聊过的旧消息", "parts": ["Alex", "昨天聊过的旧消息"]},
            {"raw": "产品研发群\n2\n[有人@我] 张三: 帮忙看下接口", "parts": ["产品研发群", "2", "[有人@我] 张三: 帮忙看下接口"]},
        ],
    }
    scan_2 = {
        "ok": True,
        "items": [
            {"raw": "Alex\n1条新消息\n在吗？macOS 版本做好了吗", "parts": ["Alex", "1条新消息", "在吗？macOS 版本做好了吗"]},
            {"raw": "产品研发群\n3\n[有人@我] 李四: 新版发我一下", "parts": ["产品研发群", "3", "[有人@我] 李四: 新版发我一下"]},
        ],
    }

    with (
        mock.patch.object(listener, "_find_process_name", return_value="WeChat"),
        mock.patch.object(listener, "_run_jxa_scan", side_effect=[scan_1, scan_2, scan_2]),
    ):
        # First poll initializes watermarks -> zero historical replay
        listener.initialize()
        events = listener.poll()
        assert len(events) == 2

        by_title = {e.chat_title: e for e in events}
        assert by_title["Alex"].is_group is False
        assert "macOS" in by_title["Alex"].text

        assert by_title["产品研发群"].is_group is True
        assert "@我" in by_title["产品研发群"].text

        # Third poll with unchanged items produces zero duplicates
        assert listener.poll() == []
        assert listener.health()["ok"] is True


def test_engine_routes_to_macos_adapters_on_darwin(tmp_path: Path):
    cfg = AppConfig(mode="draft_approval")
    cfg.listener.mode = "uia"
    cfg.storage.db_path = str(tmp_path / "mac.db")

    with mock.patch("app.engine.sys.platform", "darwin"):
        eng = AutoResponderEngine(
            cfg,
            tmp_path / "config.yaml",
            llm_provider=MockEchoProvider(),
            start_background_threads=False,
        )
        try:
            assert isinstance(eng.real_sender, WeChatMacOSSender)
            assert isinstance(eng.listener, WeChatMacOSAXListener)
            with mock.patch.object(eng.real_sender, "probe", return_value={"ok": True, "sender": "wechat_macos_ax", "window_ready": True, "detail": "ok"}), \
                 mock.patch.object(eng.listener, "health", return_value={"ok": True, "mode": "uia", "detail": "ok", "tracked_sessions": 0}):
                snap = eng.status_snapshot()
            assert snap["platform"] == "darwin"
            assert snap["platform_label"] == "macOS"
        finally:
            eng.store.close()
