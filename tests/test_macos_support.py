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
            if "AXTextArea" in script and "focused" in script:
                return 0, json.dumps({"ok": True, "focused": True, "role": "AXTextArea"}), ""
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
    # Verify Cmd+F search shortcut and input-focus JXA check were both issued
    assert any('keystroke "f" using {command down}' in sc for _, sc in scripts)
    assert any("AXTextArea" in sc and "focused" in sc for lang, sc in scripts if lang == "JavaScript")


def test_macos_sender_rejects_substring_title_and_unfocused_input():
    cfg = SenderConfig(process_names=["WeChat"], strict_title_verify=True, restore_clipboard=True)
    sender = WeChatMacOSSender(cfg, _fast_delay())

    # 1. Substring contact names ("张三丰", "张三项目群") MUST NOT match target "张三"
    assert mac_sender_mod._title_matches("张三", "张三") is True
    assert mac_sender_mod._title_matches("张三 (12)", "张三") is True
    assert mac_sender_mod._title_matches("张三（5）", "张三") is True
    assert mac_sender_mod._title_matches("张三丰", "张三") is False
    assert mac_sender_mod._title_matches("张三项目群", "张三") is False

    copied: list[str] = []
    scripts: list[str] = []

    def fake_osascript_substring(script: str, *, lang: str = "AppleScript", timeout: float = 8.0):
        scripts.append(script)
        if lang.lower() in ("javascript", "jxa"):
            return 0, json.dumps({"ok": True, "window_ready": True, "minimized": False, "header_candidates": ["张三丰"]}), ""
        return 0, "", ""

    with (
        mock.patch.object(mac_sender_mod.sys, "platform", "darwin"),
        mock.patch.object(sender, "_find_running_processes", return_value=[{"pid": 100, "name": "WeChat", "exe": ""}]),
        mock.patch.object(mac_sender_mod, "_pbpaste", return_value="ORIG"),
        mock.patch.object(mac_sender_mod, "_pbcopy", side_effect=lambda s: (copied.append(s) or True)),
        mock.patch.object(mac_sender_mod, "_run_osascript", side_effect=fake_osascript_substring),
    ):
        res_sub = sender.send("张三", ["发给张三的私密消息"], [])

    assert res_sub.ok is False
    assert "标题强校验未通过" in res_sub.detail
    assert "发给张三的私密消息" not in copied
    assert copied[-1] == "ORIG"

    # 2. Title matches "张三", but input box cannot be focused -> abort + Escape without pasting!
    copied2: list[str] = []
    scripts2: list[str] = []

    def fake_osascript_no_input(script: str, *, lang: str = "AppleScript", timeout: float = 8.0):
        scripts2.append(script)
        if lang.lower() in ("javascript", "jxa"):
            if "AXTextArea" in script and "focused" in script:
                return 0, json.dumps({"ok": True, "focused": False, "reason": "input_not_found"}), ""
            return 0, json.dumps({"ok": True, "window_ready": True, "minimized": False, "header_candidates": ["张三"]}), ""
        return 0, "", ""

    with (
        mock.patch.object(mac_sender_mod.sys, "platform", "darwin"),
        mock.patch.object(sender, "_find_running_processes", return_value=[{"pid": 100, "name": "WeChat", "exe": ""}]),
        mock.patch.object(mac_sender_mod, "_pbpaste", return_value="ORIG2"),
        mock.patch.object(mac_sender_mod, "_pbcopy", side_effect=lambda s: (copied2.append(s) or True)),
        mock.patch.object(mac_sender_mod, "_run_osascript", side_effect=fake_osascript_no_input),
    ):
        res_no_inp = sender.send("张三", ["不要盲贴"], [])

    assert res_no_inp.ok is False
    assert "输入框" in res_no_inp.detail
    assert any("key code 53" in sc for sc in scripts2)
    assert "不要盲贴" not in copied2
    assert copied2[-1] == "ORIG2"


def test_macos_probe_uses_light_script_and_pbcopy_passes_utf8_env():
    sender = WeChatMacOSSender(SenderConfig(), _fast_delay())
    captured_scripts: list[str] = []

    def fake_probe_osascript(script: str, *, lang: str = "AppleScript", timeout: float = 8.0):
        captured_scripts.append(script)
        return 0, json.dumps({"ok": True, "window_ready": True, "minimized": False, "window_title": "微信"}), ""

    with (
        mock.patch.object(mac_sender_mod.sys, "platform", "darwin"),
        mock.patch.object(sender, "_find_running_processes", return_value=[{"pid": 88, "name": "WeChat", "exe": ""}]),
        mock.patch.object(mac_sender_mod, "_run_osascript", side_effect=fake_probe_osascript),
    ):
        p = sender.probe()

    assert p["ok"] is True
    assert p["window_ready"] is True
    assert len(captured_scripts) == 1
    assert "entireContents" not in captured_scripts[0]

    # Header script must also exclude AXTextField / AXTextArea and tighten maxY to 90 / 0.14
    header_script = mac_sender_mod._jxa_probe_and_header_script("WeChat")
    assert "AXTextField" not in header_script
    assert "AXTextArea" not in header_script
    assert "Math.min(90" in header_script

    # _pbcopy and _pbpaste must pass UTF-8 locale env vars
    seen_envs: list[dict[str, str]] = []

    def fake_subproc_run(cmd, **kwargs):
        seen_envs.append(kwargs.get("env") or {})
        m = mock.MagicMock()
        m.returncode = 0
        m.stdout = "中文内容"
        return m

    with mock.patch.object(mac_sender_mod.subprocess, "run", side_effect=fake_subproc_run):
        assert mac_sender_mod._pbcopy("测试中文") is True
        assert mac_sender_mod._pbpaste() == "中文内容"

    assert len(seen_envs) == 2
    for env in seen_envs:
        assert env.get("LANG") == "en_US.UTF-8"
        assert env.get("LC_ALL") == "en_US.UTF-8"


def test_macos_sender_optional_park_after_send_chat():
    cfg = SenderConfig(
        process_names=["WeChat"],
        strict_title_verify=True,
        restore_clipboard=True,
        park_after_send_chat="文件传输助手",
    )
    sender = WeChatMacOSSender(cfg, _fast_delay())
    copied: list[str] = []

    def fake_osascript(script: str, *, lang: str = "AppleScript", timeout: float = 8.0):
        if lang.lower() in ("javascript", "jxa"):
            if "AXTextArea" in script and "focused" in script:
                return 0, json.dumps({"ok": True, "focused": True}), ""
            return 0, json.dumps({"ok": True, "window_ready": True, "minimized": False, "header_candidates": ["Alex"]}), ""
        return 0, "", ""

    with (
        mock.patch.object(mac_sender_mod.sys, "platform", "darwin"),
        mock.patch.object(sender, "_find_running_processes", return_value=[{"pid": 1, "name": "WeChat", "exe": ""}]),
        mock.patch.object(mac_sender_mod, "_pbpaste", return_value="USER_CLIP"),
        mock.patch.object(mac_sender_mod, "_pbcopy", side_effect=lambda s: (copied.append(s) or True)),
        mock.patch.object(mac_sender_mod, "_run_osascript", side_effect=fake_osascript),
    ):
        res = sender.send("Alex", ["好的收到"], [])

    assert res.ok is True
    assert copied == ["Alex", "好的收到", "文件传输助手", "USER_CLIP"]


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


def test_macos_ax_listener_defers_init_on_failure_and_emits_new_offscreen_unread():
    listener = WeChatMacOSAXListener(ignore_history_on_start=True)

    failed_scan = {"ok": False, "reason": "window_hidden", "items": []}
    init_scan = {
        "ok": True,
        "items": [{"raw": "Alex\n旧消息", "parts": ["Alex", "旧消息"]}],
    }
    new_offscreen_scan = {
        "ok": True,
        "items": [
            {"raw": "新浮现好友\n1条新消息\n刚给你发了条消息", "parts": ["新浮现好友", "1条新消息", "刚给你发了条消息"]},
            {"raw": "Alex\n旧消息", "parts": ["Alex", "旧消息"]},
        ],
    }

    with (
        mock.patch.object(listener, "_find_process_name", return_value="WeChat"),
        mock.patch.object(listener, "_run_jxa_scan", side_effect=[failed_scan, init_scan, new_offscreen_scan]),
    ):
        # Startup scan fails while window hidden -> must NOT mark initialized!
        listener.initialize()
        assert listener._initialized is False

        # First poll after window opens initializes baseline without replaying old history
        assert listener.poll() == []
        assert listener._initialized is True

        # Next poll sees a previously off-screen contact bump to top with unread > 0 -> MUST emit!
        events = listener.poll()
        assert len(events) == 1
        assert events[0].chat_title == "新浮现好友"
        assert "刚给你发了条消息" in events[0].text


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


def test_macos_ax_listener_zero_rows_reports_not_ok_with_stages():
    listener = WeChatMacOSAXListener(ignore_history_on_start=True)
    empty_scan = {"ok": True, "total_elements": 18, "role_counts": {"AXWindow": 1, "AXGroup": 17}, "items": []}

    with (
        mock.patch.object(listener, "_find_process_name", return_value="WeChat"),
        mock.patch.object(listener, "_run_jxa_scan", return_value=empty_scan),
    ):
        listener.initialize()
        h = listener.health()

    assert h["ok"] is False
    assert h["stages"]["process_found"] is True
    assert h["stages"]["window_accessible"] is True
    assert h["stages"]["ax_scan_ok"] is True
    assert h["stages"]["rows_parsed"] == 0
    assert h["stages"]["total_ax_elements"] == 18
    assert "diagnose_macos_ax.py" in h["detail"]


def test_macos_ax_listener_consolidated_row_and_nav_filter():
    items = WeChatMacOSAXListener.parse_raw_session_items(
        [
            {"raw": "搜索", "parts": ["搜索"]},
            {"raw": "聊天", "parts": ["聊天"]},
            {"raw": "Alex  1条新消息  你好在吗", "parts": ["Alex  1条新消息  你好在吗"]},
        ]
    )
    assert len(items) == 1
    assert items[0]["name"] == "Alex"
    assert items[0]["unread"] == 1
    assert items[0]["last_message"] == "你好在吗"


def test_macos_process_lookup_pgrep_fallback_on_sysctl_eperm():
    from app.listeners import macos_ax_listener as mod

    def fake_pgrep(cmd, **kwargs):
        if cmd[-1] == "WeChat":
            return mock.MagicMock(returncode=0, stdout="12345\n")
        return mock.MagicMock(returncode=1, stdout="")

    with (
        mock.patch.object(mod.psutil, "process_iter", side_effect=PermissionError(1, "Operation not permitted (sysctl)")),
        mock.patch.object(mod.subprocess, "run", side_effect=fake_pgrep),
    ):
        procs, err = mod.find_macos_wechat_processes(["WeChat"])

    assert err == ""
    assert procs == [{"pid": 12345, "name": "WeChat", "exe": ""}]


def test_preflight_bind_fails_fast_on_occupied_port():
    import socket
    import pytest
    from app.main import _preflight_bind

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    busy_port = sock.getsockname()[1]
    try:
        with pytest.raises(SystemExit) as exc:
            _preflight_bind("127.0.0.1", busy_port)
        assert exc.value.code == 1
    finally:
        sock.close()


def test_custom_provider_status_does_not_mislabel_as_mock(tmp_path: Path):
    cfg = AppConfig(mode="draft_approval")
    cfg.storage.db_path = str(tmp_path / "custom.db")
    eng = AutoResponderEngine(
        cfg,
        tmp_path / "config.yaml",
        llm_provider=MockEchoProvider(),
        start_background_threads=False,
    )
    try:
        # Simulate a fork adding a custom provider such as `xunyou_kb`
        object.__setattr__(eng.config.llm, "provider", "xunyou_kb")
        eng.llm.model = "qwen3.5:4b-kb"  # type: ignore[attr-defined]
        with mock.patch.object(eng.real_sender, "probe", return_value={"ok": True}), \
             mock.patch.object(eng.listener, "health", return_value={"ok": True}):
            snap = eng.status_snapshot()
        assert snap["llm_provider"] == "xunyou_kb"
        assert snap["llm_model"] == "qwen3.5:4b-kb"
    finally:
        eng.store.close()


def test_macos_ax_diagnostics_api_route(tmp_path: Path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from tests.test_engine_pipeline import NullListener, RecordingSender

    cfg = AppConfig(mode="draft_approval")
    cfg.storage.db_path = str(tmp_path / "diag.db")
    rec = RecordingSender()
    eng = AutoResponderEngine(
        cfg,
        tmp_path / "config.yaml",
        listener=NullListener(),
        llm_provider=MockEchoProvider(),
        real_sender=rec,
        dry_sender=rec,
        start_background_threads=False,
    )
    try:
        with TestClient(create_app(engine=eng)) as client:
            r = client.get("/api/diagnostics/macos-ax")
            assert r.status_code == 200
            data = r.json()
            assert "ok" in data
    finally:
        eng.store.close()
