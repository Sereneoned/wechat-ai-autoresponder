"""Comprehensive regression tests for Issue #2 (identity ambiguity, per-segment retry/cancel,
single-use echo identity, non-loopback auth & CSRF, clipboard protection, and tri-state delivery).
"""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml
from fastapi.testclient import TestClient

from app.config import AppConfig, DelayConfig, SenderConfig, load_config, save_config, validate_server_security
from app.delay_engine import DelayEngine
from app.engine import AutoResponderEngine
from app.listeners.base import MessageListener
from app.listeners.local_db_listener import LocalWeChatDBListener
from app.listeners.macos_ax_listener import WeChatMacOSAXListener
from app.llm.factory import MockEchoProvider
from app.main import create_app
from app.models import IncomingMessage, SendResult
from app.sender import wechat_macos_sender as mac_sender_mod
from app.sender.base import MessageSender
from app.sender.wechat_macos_sender import WeChatMacOSSender
from app.sender.wechat_uia_sender import WeChatUIASender
from app.storage import StateStore
from tests.test_engine_pipeline import NullListener, RecordingSender, _make_engine


class _StaticSessionsListener(MessageListener):
    name = "local_db"

    def __init__(self, sessions: list[dict[str, Any]], confirm_result: dict[str, Any] | None = None) -> None:
        self._sessions = sessions
        self._confirm_result = confirm_result

    def initialize(self) -> None:
        pass

    def poll(self) -> list[IncomingMessage]:
        return []

    def list_sessions(self, limit: int = 30, query: str = "") -> list[dict[str, Any]]:
        return list(self._sessions)[:limit]

    def health(self) -> dict[str, Any]:
        return {"ok": True, "mode": self.name, "detail": "ok", "tracked_sessions": len(self._sessions)}

    def confirm_outgoing_messages(
        self,
        chat_id: str,
        expected_segments: list[str],
        *,
        after_ts: float,
        timeout_sec: float = 1.8,
    ) -> dict[str, Any] | None:
        return self._confirm_result


def _fast_delay() -> DelayEngine:
    return DelayEngine(
        DelayConfig(
            ui_step_min_sec=0.05,
            ui_step_max_sec=0.05,
            split_gap_min_sec=0.1,
            split_gap_max_sec=0.1,
        )
    )


# ---- P0-1: Same-name session identity isolation & Fail-Closed ambiguity ----


def test_same_name_identity_isolation_and_ambiguous_send_fail_closed(tmp_path: Path):
    sessions = [
        {"chat_id": "wxid_alex_1", "name": "Alex", "is_group": False, "last_message": "hi"},
        {"chat_id": "wxid_alex_2", "name": "Alex", "is_group": False, "last_message": "yo"},
        {"chat_id": "wxid_unique_bob", "name": "UniqueBob", "is_group": False, "last_message": "ok"},
    ]
    listener = _StaticSessionsListener(sessions)
    rec = RecordingSender()
    cfg = AppConfig(mode="whitelist_auto")
    cfg.storage.db_path = str(tmp_path / "ambig.db")
    cfg.llm.provider = "mock_echo"
    cfg.delay.active_hours_enabled = False
    cfg.listener.whitelist = ["wxid_alex_1"]

    eng = AutoResponderEngine(
        cfg,
        tmp_path / "config.yaml",
        listener=listener,
        llm_provider=MockEchoProvider(),
        real_sender=rec,
        dry_sender=rec,
        start_background_threads=False,
    )
    try:
        # 1. Stable chat_id binding isolates same-name contacts AND survives target renaming!
        assert eng._is_whitelisted("wxid_alex_1", "Alex(已改新名字)", "local_db") is True
        assert eng._is_whitelisted("wxid_alex_2", "Alex", "local_db") is False

        # 2. Legacy name-only whitelist entry MUST Fail-Closed when >=2 distinct sessions share "Alex"
        eng.update_config({"listener": {"whitelist": ["Alex", "UniqueBob"]}})
        assert eng._is_whitelisted("wxid_alex_1", "Alex", "local_db") is False
        assert eng._is_whitelisted("wxid_alex_2", "Alex", "local_db") is False
        assert eng._is_whitelisted("wxid_unique_bob", "UniqueBob", "local_db") is True

        # 3. Explicit migration converts unambiguous "UniqueBob" -> "wxid_unique_bob", skips ambiguous "Alex"
        mig = eng.migrate_whitelist_names_to_ids()
        assert mig["ok"] is True
        assert len(mig["migrated"]) == 1
        assert mig["migrated"][0]["to"] == "wxid_unique_bob"
        assert len(mig["ambiguous"]) == 1
        assert mig["ambiguous"][0]["entry"] == "Alex"

        # 4. Even if wxid_alex_1 is authorized by ID, real send to ambiguous title "Alex" MUST Fail-Closed!
        eng.update_config({"listener": {"whitelist": ["wxid_alex_1"]}})
        res = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex_1",
                chat_title="Alex",
                sender="Alex",
                text="帮我发一下",
                timestamp=time.time(),
                source="local_db",
            ),
            immediate_flush=True,
        )
        assert res["outcome"]["status"] == "draft_created"
        assert "同名会话" in res["outcome"]["draft"]["reason"]
        draft_id = res["outcome"]["draft"]["id"]

        # Approving a real send to ambiguous "Alex" must also be refused before touching UI
        with pytest.raises(ValueError, match="同名会话"):
            eng.approve_draft(draft_id, send_immediately=True, dry_run_override=False)
        assert len(rec.calls) == 0

        # Direct _execute_job must also Fail-Closed on duplicate title
        job = eng._enqueue_job(
            chat_id="wxid_alex_1",
            chat_title="Alex",
            is_group=False,
            incoming_text="hi",
            reply_text="hello",
            segments=["hello"],
            segment_gaps_sec=[],
            wait_sec=0.0,
            delay_plan={},
            draft_id=draft_id,
            dry_run=False,
            bypass_rate_limit=True,
        )
        eng._execute_job(job)
        assert len(rec.calls) == 0

        # 5. Pure macOS AX parser preserves duplicate visible names instead of silently dropping row #2
        dup_items = WeChatMacOSAXListener.parse_raw_session_items(
            [
                {"raw": "Alex\n1条新消息\n你好呀", "parts": ["Alex", "1条新消息", "你好呀"]},
                {"raw": "Alex\n昨天发的文件", "parts": ["Alex", "昨天发的文件"]},
            ]
        )
        assert len(dup_items) == 2
        assert dup_items[0]["chat_id"] != dup_items[1]["chat_id"]
    finally:
        eng.store.close()


# ---- P0-2: Partial multi-segment failure retries ONLY remaining segments ----


def test_partial_multisegment_failure_retries_only_remaining_segments(tmp_path: Path):
    calls: list[list[str]] = []

    class _FlakySecondSegmentSender(MessageSender):
        name = "flaky_seg2"

        def __init__(self) -> None:
            self.attempt = 0

        def send(
            self,
            chat_title: str,
            segments: list[str],
            segment_gaps_sec: list[float],
            *,
            should_continue=None,
        ) -> SendResult:
            self.attempt += 1
            calls.append(list(segments))
            if self.attempt == 1:
                # Segment 1 succeeded, segment 2 failed!
                return SendResult(
                    ok=False,
                    status="failed",
                    detail="第 2 段发送失败（测试注入）",
                    verified_title=chat_title,
                    segments_sent=1,
                    segment_results=[
                        {"index": 0, "status": "sent", "detail": "ok"},
                        {"index": 1, "status": "failed", "detail": "injected"},
                    ],
                )
            return SendResult(
                ok=True,
                status="sent",
                detail="ok",
                verified_title=chat_title,
                segments_sent=len(segments),
            )

        def probe(self) -> dict[str, Any]:
            return {"ok": True, "sender": self.name, "detail": "ok"}

    sender = _FlakySecondSegmentSender()
    eng, _ = _make_engine(tmp_path, mode="draft_approval", sender=sender)
    eng.config.delay.split_threshold_chars = 20
    eng.delay_engine.update_config(eng.config.delay)
    try:
        seg1 = "第一段已经发出的内容，绝对不能重复再发一遍。"
        seg2 = "第二段当时失败了，重试时只应该发送这一段。"
        draft = eng.store.create_draft(
            "wxid_alex", "Alex", False, "讲一下方案", f"{seg1}\n{seg2}", "manual", {}
        )
        eng.approve_draft(draft["id"], send_immediately=True)

        deadline = time.time() + 3.0
        cur = None
        while time.time() < deadline:
            cur = eng.store.get_draft(draft["id"])
            if cur and cur["status"] == "pending" and "第 1–1 段已发出" in cur["reason"]:
                break
            time.sleep(0.05)

        assert cur is not None
        assert cur["status"] == "pending"
        # Draft now holds ONLY segment 2, and segment 1 was recorded in sent_events & echo tokens!
        assert cur["reply_text"] == seg2
        assert cur["delay_plan"]["send_progress"]["remaining_segments"] == [seg2]
        assert eng.store.count_sent_since(0.0, chat_id="wxid_alex", include_dry_run=False) == 1
        assert eng.store.is_recent_bot_message("wxid_alex", seg1) is True

        # Retry approval -> MUST send ONLY seg2 (never duplicate seg1!)
        eng.approve_draft(draft["id"], send_immediately=True)
        deadline = time.time() + 3.0
        while time.time() < deadline:
            cur2 = eng.store.get_draft(draft["id"])
            if cur2 and cur2["status"] == "sent":
                break
            time.sleep(0.05)

        assert len(calls) == 2
        assert calls[0] == [seg1, seg2]
        assert calls[1] == [seg2]
        assert eng.store.get_draft(draft["id"])["status"] == "sent"
    finally:
        eng.stop()
        eng.store.close()


# ---- P0-3: Mid-segment pause, human takeover, and chat title switch cancellation ----


def test_mid_segment_pause_takeover_and_title_switch_stop_remaining_segments(tmp_path: Path):
    # 1. Windows UIA sender: chat header switches from "Alex" -> "公司老板" between segment 1 and segment 2
    uia_sender = WeChatUIASender(SenderConfig(strict_title_verify=True, restore_clipboard=True), _fast_delay())

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_auto = types.SimpleNamespace(UIAutomationInitializerInThread=_Ctx)
    uia_copied: list[str] = []
    uia_keys: list[str] = []
    fake_win = mock.MagicMock()
    fake_win.NativeWindowHandle = 0
    fake_win.SendKeys.side_effect = lambda k: uia_keys.append(k)
    fake_pyperclip = types.SimpleNamespace(
        paste=lambda: uia_copied[-1] if uia_copied else "ORIG_WIN",
        copy=lambda s: uia_copied.append(s),
    )

    with (
        mock.patch.dict(sys.modules, {"uiautomation": fake_auto, "pyperclip": fake_pyperclip}),
        mock.patch.object(uia_sender, "_find_running_processes", return_value=[{"pid": 10, "name": "Weixin.exe", "exe": ""}]),
        mock.patch.object(uia_sender, "_find_wechat_window", return_value=fake_win),
        mock.patch.object(uia_sender, "_restore_and_focus", return_value=(True, False)),
        mock.patch.object(uia_sender, "_verify_active_chat_title", side_effect=[(True, "Alex"), (False, "公司老板")]),
        mock.patch.object(uia_sender, "_focus_input_box", return_value=True),
        mock.patch.object(uia_sender, "_read_input_box_text", return_value=""),
    ):
        res_win_switch = uia_sender.send("Alex", ["第一段发给Alex", "第二段绝不能错发给老板"], [0.05])

    assert res_win_switch.ok is False
    assert res_win_switch.segments_sent == 1
    assert "切换" in res_win_switch.detail
    assert "第二段绝不能错发给老板" not in uia_copied
    assert "{Esc}" in uia_keys

    # 2. macOS AX sender: header switches between segment 1 and segment 2 -> Esc & abort before seg 2
    mac_sender = WeChatMacOSSender(SenderConfig(process_names=["WeChat"], strict_title_verify=True), _fast_delay())
    mac_copied: list[str] = []
    mac_scripts: list[str] = []
    header_call = {"n": 0}

    def fake_mac_osascript(script: str, *, lang: str = "AppleScript", timeout: float = 8.0):
        mac_scripts.append(script)
        if lang.lower() in ("javascript", "jxa"):
            if "NSPasteboard" in script:
                return 1, "", ""
            if "AXTextArea" in script and "focused" in script:
                return 0, json.dumps({"ok": True, "focused": True}), ""
            header_call["n"] += 1
            title = "Alex" if header_call["n"] == 1 else "公司老板"
            return 0, json.dumps({"ok": True, "window_ready": True, "minimized": False, "header_candidates": [title]}), ""
        return 0, "", ""

    with (
        mock.patch.object(mac_sender_mod.sys, "platform", "darwin"),
        mock.patch.object(mac_sender, "_find_running_processes", return_value=[{"pid": 1, "name": "WeChat", "exe": ""}]),
        mock.patch.object(mac_sender_mod, "_pbpaste", return_value="ORIG_MAC"),
        mock.patch.object(mac_sender_mod, "_pbcopy", side_effect=lambda s: (mac_copied.append(s) or True)),
        mock.patch.object(mac_sender_mod, "_run_osascript", side_effect=fake_mac_osascript),
    ):
        res_mac_switch = mac_sender.send("Alex", ["第一段mac", "第二段mac不可误发"], [0.05])

    assert res_mac_switch.ok is False
    assert res_mac_switch.segments_sent == 1
    assert "第二段mac不可误发" not in mac_copied
    assert any("key code 53" in sc for sc in mac_scripts)

    # 3. Engine mid-segment emergency pause & human takeover immediately cancel segment 2!
    seg1_started = threading.Event()
    proceed_gap = threading.Event()
    sent_segs_observed: list[str] = []

    class _InterruptibleTestSender(MessageSender):
        name = "interruptible"

        def send(self, chat_title, segments, segment_gaps_sec, *, should_continue=None) -> SendResult:
            sent_count = 0
            for idx, seg in enumerate(segments):
                if should_continue is not None:
                    ok_c, why = should_continue()
                    if not ok_c:
                        return SendResult(
                            ok=False, status="failed", cancelled=True, detail=why, segments_sent=sent_count
                        )
                sent_segs_observed.append(seg)
                sent_count += 1
                if idx == 0:
                    seg1_started.set()
                    proceed_gap.wait(timeout=3.0)
            return SendResult(ok=True, status="sent", detail="ok", segments_sent=sent_count)

        def probe(self) -> dict[str, Any]:
            return {"ok": True, "sender": self.name, "detail": "ok"}

    eng, _ = _make_engine(tmp_path, mode="draft_approval", sender=_InterruptibleTestSender())
    eng.config.delay.split_threshold_chars = 15
    eng.delay_engine.update_config(eng.config.delay)
    try:
        d = eng.store.create_draft(
            "wxid_alex",
            "Alex",
            False,
            "请问流程",
            "第一段正常发出的说明。\n第二段应该被人工接管拦截。",
            "manual",
            {},
        )
        eng.approve_draft(d["id"], send_immediately=True)
        assert seg1_started.wait(timeout=3.0) is True

        # Owner intervenes manually in WeChat right between segment 1 and segment 2!
        eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex",
                chat_title="Alex",
                sender="我",
                text="我自己来跟你说",
                timestamp=time.time(),
                is_self=True,
            )
        )
        proceed_gap.set()

        deadline = time.time() + 3.0
        while time.time() < deadline:
            cur = eng.store.get_draft(d["id"])
            if cur and cur["status"] == "pending":
                break
            time.sleep(0.05)

        assert sent_segs_observed == ["第一段正常发出的说明。"]
        cur_d = eng.store.get_draft(d["id"])
        assert cur_d is not None and cur_d["status"] == "pending"
        assert cur_d["reply_text"] == "第二段应该被人工接管拦截。"
    finally:
        eng.stop()
        eng.store.close()


# ---- P1-1: Single-use / local_id echo matching never swallows real human same-text ----


def test_same_text_human_message_after_bot_echo_still_triggers_takeover(tmp_path: Path):
    eng, _ = _make_engine(tmp_path, mode="whitelist_auto")
    try:
        # Bot sends a common short reply "好的"
        eng.store.record_sent("wxid_alex", "Alex", "好的", dry_run=False, segments=["好的"])

        # 1st observation (local_id=501): bot's own echo -> consumed, NO mute
        r_echo = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex",
                chat_title="Alex",
                sender="我",
                text="好的",
                timestamp=time.time(),
                local_id=501,
                is_self=True,
            )
        )
        assert r_echo["reason"] == "识别为机器人刚发出的回显消息"
        assert eng.store.get_active_mute("wxid_alex") is None

        # 2nd observation seconds later (local_id=502): human owner ALSO types "好的" -> MUST trigger takeover mute!
        r_human_same = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex",
                chat_title="Alex",
                sender="我",
                text="好的",
                timestamp=time.time(),
                local_id=502,
                is_self=True,
            )
        )
        assert r_human_same["reason"] == "触发人工接管静音"
        assert eng.store.get_active_mute("wxid_alex") is not None

        # Exact DB-bound local_id check: bound local_id=601 is recognized as bot echo, while local_id=602 triggers mute
        eng.store.clear_mute("wxid_alex")
        eng.store.bind_bot_echo_local_id("wxid_alex", "收到", 601)
        r_bound = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex", chat_title="Alex", sender="我", text="收到", timestamp=time.time(), local_id=601, is_self=True
            )
        )
        assert r_bound["reason"] == "识别为机器人刚发出的回显消息"
        r_other_lid = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex", chat_title="Alex", sender="我", text="收到", timestamp=time.time(), local_id=602, is_self=True
            )
        )
        assert r_other_lid["reason"] == "触发人工接管静音"
    finally:
        eng.stop()
        eng.store.close()


# ---- P1-2: Non-loopback deployment auth enforcement, unified API auth, CSRF, env token hygiene ----


def test_non_loopback_requires_strong_auth_token_and_protects_all_apis_and_csrf(monkeypatch, tmp_path: Path):
    # 1. Non-loopback host without >=16-char auth_token MUST be blocked
    validate_server_security("127.0.0.1", "")
    validate_server_security("::1", "")
    validate_server_security("localhost", "")
    with pytest.raises(ValueError, match="非本机地址"):
        validate_server_security("0.0.0.0", "")
    with pytest.raises(ValueError, match="非本机地址"):
        validate_server_security("192.168.1.20", "too-short")
    validate_server_security("0.0.0.0", "super-strong-console-token-2026")

    # 2. Env WX_RESPONDER_AUTH_TOKEN never leaks to config.yaml and is masked in masked_dict()
    cfg_path = tmp_path / "config.yaml"
    monkeypatch.setenv("WX_RESPONDER_AUTH_TOKEN", "env-super-secret-token-987654")
    cfg = load_config(cfg_path)
    assert cfg.server.auth_token == "env-super-secret-token-987654"
    assert "****" in cfg.masked_dict()["server"]["auth_token"]
    assert cfg.masked_dict()["server"]["auth_token_source"] == "env"
    save_config(cfg_path, cfg)
    raw_disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert raw_disk["server"]["auth_token"] == ""

    # 3. All read AND write API routes require token when configured, and cross-origin CSRF is rejected with 403
    cfg.server.host = "0.0.0.0"
    cfg.storage.db_path = str(tmp_path / "auth.db")
    cfg.llm.provider = "mock_echo"
    rec = RecordingSender()
    eng = AutoResponderEngine(
        cfg,
        cfg_path,
        listener=NullListener(),
        llm_provider=MockEchoProvider(),
        real_sender=rec,
        dry_sender=rec,
        start_background_threads=False,
    )
    try:
        with TestClient(create_app(engine=eng)) as client:
            # Missing / wrong token -> 401 on EVERY read & write route
            assert client.get("/api/status").status_code == 401
            assert client.get("/api/drafts").status_code == 401
            assert client.get("/api/logs").status_code == 401
            assert client.post("/api/control/pause", json={"reason": "x"}).status_code == 401
            assert client.get("/api/status", headers={"Authorization": "Bearer wrong"}).status_code == 401

            # Valid Bearer & X-Auth-Token succeed
            hdr_bearer = {"Authorization": "Bearer env-super-secret-token-987654"}
            hdr_x = {"X-Auth-Token": "env-super-secret-token-987654"}
            assert client.get("/api/status", headers=hdr_bearer).status_code == 200
            assert client.get("/api/drafts", headers=hdr_x).status_code == 200

            # Cross-origin mutating request -> 403 CSRF guard
            r_csrf = client.post(
                "/api/control/pause",
                json={"reason": "evil"},
                headers={**hdr_x, "Origin": "https://evil.example"},
            )
            assert r_csrf.status_code == 403

            # Same-origin mutating request succeeds
            r_same = client.post(
                "/api/control/pause",
                json={"reason": "ok"},
                headers={**hdr_x, "Origin": "http://testserver"},
            )
            assert r_same.status_code == 200
    finally:
        eng.store.close()


# ---- P1-3: Clipboard preserves user mid-send copy & macOS NSPasteboard multi-format ----


def test_clipboard_preserves_user_mid_send_copy_and_macos_multiformat_change_count():
    # 1. Windows fallback: user copies "USER_NEW_MID_SEND" during send -> restore MUST NOT overwrite it!
    clip_state = {"val": "ORIG_BEFORE_SEND"}
    copy_history: list[str] = []

    def fake_copy(s: str):
        copy_history.append(s)
        clip_state["val"] = s

    uia_sender = WeChatUIASender(SenderConfig(restore_clipboard=True), _fast_delay())

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_auto = types.SimpleNamespace(UIAutomationInitializerInThread=_Ctx)
    fake_win = mock.MagicMock()
    fake_win.NativeWindowHandle = 0

    def fake_sendkeys(k: str):
        # User copies brand new text right after we paste our message!
        if k == "{Enter}" and clip_state["val"] == "自动回复内容":
            clip_state["val"] = "USER_NEW_MID_SEND"

    fake_win.SendKeys.side_effect = fake_sendkeys
    fake_pyperclip = types.SimpleNamespace(paste=lambda: clip_state["val"], copy=fake_copy)

    with (
        mock.patch.dict(sys.modules, {"uiautomation": fake_auto, "pyperclip": fake_pyperclip}),
        mock.patch.object(uia_sender, "_find_running_processes", return_value=[{"pid": 1, "name": "Weixin.exe", "exe": ""}]),
        mock.patch.object(uia_sender, "_find_wechat_window", return_value=fake_win),
        mock.patch.object(uia_sender, "_restore_and_focus", return_value=(True, False)),
        mock.patch.object(uia_sender, "_verify_active_chat_title", return_value=(True, "Alex")),
        mock.patch.object(uia_sender, "_focus_input_box", return_value=True),
        mock.patch.object(uia_sender, "_read_input_box_text", return_value=""),
    ):
        res = uia_sender.send("Alex", ["自动回复内容"], [])

    assert res.ok is True
    assert clip_state["val"] == "USER_NEW_MID_SEND"
    assert "新复制" in res.clipboard_warning

    # 2. macOS NSPasteboard guard: restores multi-format (PNG + text) when changeCount unchanged, skips when changed!
    guard = mac_sender_mod._MacOSClipboardGuard(enabled=True)
    restored_calls: list[str] = []
    pb_cc = {"count": 10}

    def fake_pb_osascript(script: str, *, lang: str = "JavaScript", timeout: float = 4.0):
        if "base64EncodedStringWithOptions" in script:
            return (
                0,
                json.dumps(
                    {
                        "ok": True,
                        "change_count": pb_cc["count"],
                        "items": [[{"uti": "public.png", "b64": "iVBORw0KGgo="}]],
                        "skipped_large": False,
                    }
                ),
                "",
            )
        if "writeObjects" in script:
            restored_calls.append(script)
            return 0, json.dumps({"ok": True}), ""
        return 0, json.dumps({"ok": True, "change_count": pb_cc["count"]}), ""

    with (
        mock.patch.object(mac_sender_mod, "_run_osascript", side_effect=fake_pb_osascript),
        mock.patch.object(mac_sender_mod, "_pbcopy", side_effect=lambda s: (pb_cc.__setitem__("count", pb_cc["count"] + 1) or True)),
    ):
        guard.snapshot()
        assert guard.write_text("hello") is True
        # No external user copy -> restores PNG pasteboard item
        assert guard.restore() == ""
        assert len(restored_calls) == 1
        assert "public.png" in restored_calls[0]

        # Now simulate external user copy advancing changeCount from 11 -> 12
        restored_calls.clear()
        pb_cc["count"] = 12
        warn = guard.restore()
        assert "新复制" in warn
        assert len(restored_calls) == 0


# ---- P1-4: Tri-state delivery (sent/failed/unknown) & local_db post-send confirmation ----


def test_delivery_unknown_status_and_local_db_readback_confirmation(tmp_path: Path):
    # Case A: local_db readback confirms 0/1 landed even though UI keystroke returned ok=True -> MUST become 'unknown'!
    listener_unconfirmed = _StaticSessionsListener(
        [{"chat_id": "wxid_alex", "name": "Alex", "is_group": False}],
        confirm_result={"supported": True, "confirmed_count": 0, "matched_local_ids": [], "missing_segments": ["你好"]},
    )
    rec = RecordingSender()
    cfg = AppConfig(mode="draft_approval")
    cfg.storage.db_path = str(tmp_path / "unknown.db")
    cfg.llm.provider = "mock_echo"
    cfg.delay.active_hours_enabled = False
    eng = AutoResponderEngine(
        cfg,
        tmp_path / "config.yaml",
        listener=listener_unconfirmed,
        llm_provider=MockEchoProvider(),
        real_sender=rec,
        dry_sender=rec,
        start_background_threads=False,
    )
    try:
        draft = eng.store.create_draft("wxid_alex", "Alex", False, "在吗", "你好", "manual", {})
        eng.approve_draft(draft["id"], send_immediately=True, dry_run_override=False)
        with eng._outbox_cond:
            job = eng._outbox.popleft()
        eng._execute_job(job)

        cur = eng.store.get_draft(draft["id"])
        assert cur is not None
        assert cur["status"] == "unknown"
        assert "未确认" in cur["reason"]
        # Unconfirmed delivery MUST NOT count toward confirmed live quota!
        assert eng.rate_limiter.snapshot()["global_daily"] == 0

        # Blind re-approval of 'unknown' draft MUST be blocked!
        with pytest.raises(ValueError, match="unknown"):
            eng.approve_draft(draft["id"], send_immediately=True)

        # User resolves safely via API route POST /api/drafts/{id}/resolve
        with TestClient(create_app(engine=eng)) as client:
            r_res = client.post(f"/api/drafts/{draft['id']}/resolve", json={"action": "reopen_pending"})
            assert r_res.status_code == 200
            assert r_res.json()["draft"]["status"] == "pending"

        # Case B: local_db confirms message landed with local_id=9001 -> binds exact local_id & marks 'sent'
        listener_confirmed = _StaticSessionsListener(
            [{"chat_id": "wxid_alex", "name": "Alex", "is_group": False}],
            confirm_result={"supported": True, "confirmed_count": 1, "matched_local_ids": [("你好", 9001)], "missing_segments": []},
        )
        eng.listener = listener_confirmed
        eng.approve_draft(draft["id"], send_immediately=True, dry_run_override=False)
        with eng._outbox_cond:
            job2 = eng._outbox.popleft()
        eng._execute_job(job2)

        assert eng.store.get_draft(draft["id"])["status"] == "sent"
        assert eng.rate_limiter.snapshot()["global_daily"] == 1
        # Exact local_id=9001 is bot echo; local_id=9002 with same text triggers takeover!
        r_echo = eng.ingest_message(
            IncomingMessage(chat_id="wxid_alex", chat_title="Alex", sender="我", text="你好", timestamp=time.time(), local_id=9001, is_self=True)
        )
        assert r_echo["reason"] == "识别为机器人刚发出的回显消息"
        r_takeover = eng.ingest_message(
            IncomingMessage(chat_id="wxid_alex", chat_title="Alex", sender="我", text="你好", timestamp=time.time(), local_id=9002, is_self=True)
        )
        assert r_takeover["reason"] == "触发人工接管静音"
    finally:
        eng.store.close()


def test_uia_sender_marks_unknown_when_text_remains_in_input_box_after_enter():
    uia_sender = WeChatUIASender(SenderConfig(strict_title_verify=True, restore_clipboard=False), _fast_delay())

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_auto = types.SimpleNamespace(UIAutomationInitializerInThread=_Ctx)
    fake_pyperclip = types.SimpleNamespace(paste=lambda: "", copy=lambda s: None)
    fake_win = mock.MagicMock()
    fake_win.NativeWindowHandle = 0

    with (
        mock.patch.dict(sys.modules, {"uiautomation": fake_auto, "pyperclip": fake_pyperclip}),
        mock.patch.object(uia_sender, "_find_running_processes", return_value=[{"pid": 1, "name": "Weixin.exe", "exe": ""}]),
        mock.patch.object(uia_sender, "_find_wechat_window", return_value=fake_win),
        mock.patch.object(uia_sender, "_restore_and_focus", return_value=(True, False)),
        mock.patch.object(uia_sender, "_verify_active_chat_title", return_value=(True, "Alex")),
        mock.patch.object(uia_sender, "_focus_input_box", return_value=True),
        # Input box STILL contains the exact message after Enter!
        mock.patch.object(uia_sender, "_read_input_box_text", return_value="没有发出去的消息"),
    ):
        res = uia_sender.send("Alex", ["没有发出去的消息"], [])

    assert res.ok is False
    assert res.status == "unknown"
    assert res.segments_sent == 0
    assert "残留" in res.detail


def test_local_db_confirm_outgoing_messages_reads_back_local_id(tmp_path: Path):
    store = StateStore(tmp_path / "confirm.db")
    try:
        listener = LocalWeChatDBListener(str(tmp_path), store)
        now_ts = int(time.time())

        class _Wx:
            def get_messages(self, chat_id: str, limit: int = 20, include_media: bool = False, transcribe_voice: bool = False):
                return {
                    "messages": [
                        {"timestamp": now_ts, "local_id": 777, "sender": "我", "text": "已落地第一段"},
                    ]
                }

        listener._wx_store = _Wx()
        res = listener.confirm_outgoing_messages(
            "wxid_alex", ["已落地第一段", "未落地第二段"], after_ts=float(now_ts), timeout_sec=0.25
        )
        assert res is not None
        assert res["supported"] is True
        assert res["confirmed_count"] == 1
        assert res["matched_local_ids"] == [("已落地第一段", 777)]
        assert res["missing_segments"] == ["未落地第二段"]
    finally:
        store.close()
