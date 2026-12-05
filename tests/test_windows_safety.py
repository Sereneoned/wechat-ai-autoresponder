"""Regression tests for Windows UIA sender/listener safety and LocalWeChatDBListener cursor resilience."""

from __future__ import annotations

import sys
import time
import types
from pathlib import Path
from unittest import mock

from app.config import DelayConfig, SenderConfig
from app.delay_engine import DelayEngine
from app.listeners.local_db_listener import LocalWeChatDBListener
from app.listeners.uia_listener import WeChatUIAListener
from app.sender.wechat_uia_sender import WeChatUIASender, _title_matches
from app.storage import StateStore


class _Rect:
    def __init__(self, left: int, top: int, width: int, height: int) -> None:
        self.left = left
        self.top = top
        self._w = width
        self._h = height

    def width(self) -> int:
        return self._w

    def height(self) -> int:
        return self._h


class _FakeCtrl:
    def __init__(
        self,
        name: str,
        ctype: str,
        rect: _Rect | None = None,
        *,
        cls: str = "",
        pid: int = 0,
        children: list["_FakeCtrl"] | None = None,
        broken_rect: bool = False,
    ) -> None:
        self.Name = name
        self.ControlTypeName = ctype
        self.ClassName = cls
        self.ProcessId = pid
        self._rect = rect or _Rect(0, 0, 900, 800)
        self._children = children or []
        self._broken_rect = broken_rect

    @property
    def BoundingRectangle(self):
        if self._broken_rect:
            raise RuntimeError("broken rect")
        return self._rect

    def GetChildren(self):
        return list(self._children)


def test_uia_sender_strict_title_matching_excludes_inputs_and_fails_closed():
    assert _title_matches("张三", "张三") is True
    assert _title_matches("张三 (12)", "张三") is True
    assert _title_matches("张三（8）", "张三") is True
    assert _title_matches("张三丰", "张三") is False
    assert _title_matches("张三项目群", "张三") is False
    assert _title_matches("和张三聊天", "张三") is False

    sender = WeChatUIASender(SenderConfig(), DelayEngine(DelayConfig()))

    # 1. EditControl in header & TextControl below 90px header band MUST be rejected
    win_spoofed = _FakeCtrl(
        "微信",
        "WindowControl",
        _Rect(0, 0, 1000, 800),
        children=[
            # Input box in header area carrying target name -> MUST be ignored
            _FakeCtrl("张三", "EditControl", _Rect(350, 20, 200, 30)),
            # Chat bubble text at y=160 (outside <=90px title bar) -> MUST be ignored
            _FakeCtrl("张三", "TextControl", _Rect(350, 160, 200, 30)),
            # Real header says "张三丰" -> MUST NOT match "张三"
            _FakeCtrl("张三丰", "TextControl", _Rect(350, 30, 120, 28)),
        ],
    )
    ok_spoof, obs_spoof = sender._verify_active_chat_title(win_spoofed, "张三")
    assert ok_spoof is False
    assert obs_spoof == "张三丰"

    # 2. Broken BoundingRectangle MUST Fail-Closed (never fall back to full-window scan)
    win_broken = _FakeCtrl(
        "微信",
        "WindowControl",
        broken_rect=True,
        children=[_FakeCtrl("张三", "TextControl", _Rect(350, 30, 120, 28))],
    )
    ok_broken, _ = sender._verify_active_chat_title(win_broken, "张三")
    assert ok_broken is False

    # 3. Valid header TextControl inside top 90px band passes
    win_good = _FakeCtrl(
        "微信",
        "WindowControl",
        _Rect(0, 0, 1000, 800),
        children=[_FakeCtrl("张三 (3)", "TextControl", _Rect(350, 35, 140, 28))],
    )
    ok_good, obs_good = sender._verify_active_chat_title(win_good, "张三")
    assert ok_good is True
    assert obs_good == "张三 (3)"


def test_uia_sender_preserves_segments_sent_on_mid_send_exception():
    cfg = SenderConfig(strict_title_verify=True, restore_clipboard=True)
    delay = DelayEngine(DelayConfig(ui_step_min_sec=0.05, ui_step_max_sec=0.05, split_gap_min_sec=0.1, split_gap_max_sec=0.1))
    sender = WeChatUIASender(cfg, delay)

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_auto = types.SimpleNamespace(UIAutomationInitializerInThread=_Ctx)
    copy_calls: list[str] = []

    def flaky_copy(text: str):
        copy_calls.append(text)
        if text == "第二段":
            raise RuntimeError("clipboard locked on segment 2")

    fake_pyperclip = types.SimpleNamespace(paste=lambda: "ORIG_CLIP", copy=flaky_copy)

    fake_win = mock.MagicMock()
    fake_win.NativeWindowHandle = 0

    with (
        mock.patch.dict(sys.modules, {"uiautomation": fake_auto, "pyperclip": fake_pyperclip}),
        mock.patch.object(sender, "_find_running_processes", return_value=[{"pid": 123, "name": "Weixin.exe", "exe": ""}]),
        mock.patch.object(sender, "_find_wechat_window", return_value=fake_win),
        mock.patch.object(sender, "_restore_and_focus", return_value=(True, False)),
        mock.patch.object(sender, "_verify_active_chat_title", return_value=(True, "Alex")),
        mock.patch.object(sender, "_focus_input_box", return_value=True),
    ):
        res = sender.send("Alex", ["第一段", "第二段"], [0.05])

    assert res.ok is False
    assert res.segments_sent == 1
    assert copy_calls[-1] == "ORIG_CLIP"


def test_uia_listener_uses_com_init_guards_empty_pids_and_emits_offscreen_unread():
    com_entries = 0

    class _ComCtx:
        def __enter__(self):
            nonlocal com_entries
            com_entries += 1
            return self

        def __exit__(self, *args):
            return False

    # Fake window titled "微信" owned by unrelated PID 999
    unrelated_win = _FakeCtrl("微信", "WindowControl", _Rect(0, 0, 900, 700), pid=999)
    real_win_state = {
        "children": [
            _FakeCtrl("Alex\n昨天的旧消息", "ListItemControl", _Rect(10, 80, 240, 50)),
        ]
    }

    def _make_real_win():
        return _FakeCtrl("微信", "WindowControl", _Rect(0, 0, 900, 700), pid=4321, children=real_win_state["children"])

    root_holder = {"children": [unrelated_win]}
    fake_auto = types.SimpleNamespace(
        UIAutomationInitializerInThread=_ComCtx,
        GetRootControl=lambda: _FakeCtrl("Desktop", "PaneControl", children=root_holder["children"]),
    )

    listener = WeChatUIAListener(ignore_history_on_start=True)

    with mock.patch.dict(sys.modules, {"uiautomation": fake_auto}):
        # 1. When WeChat is NOT running (_wechat_pids() is empty), MUST NOT match unrelated window named "微信"!
        with mock.patch.object(listener, "_wechat_pids", return_value=set()):
            h_none = listener.health()
            assert h_none["ok"] is False
            listener.initialize()
            assert listener._initialized is False
            assert com_entries >= 2  # Both health() and _scan_session_items() initialized COM!

        # 2. Once WeChat is running (PID 4321), initialize captures baseline without replaying old messages
        root_holder["children"] = [unrelated_win, _make_real_win()]
        with mock.patch.object(listener, "_wechat_pids", return_value={4321}):
            assert listener.poll() == []
            assert listener._initialized is True
            assert listener.health()["ok"] is True

            # 3. Off-screen contact pops to top with unread > 0 -> MUST emit (not swallowed!)
            real_win_state["children"] = [
                _FakeCtrl("Bob\n1条新消息\n在吗？刚加你白名单", "ListItemControl", _Rect(10, 80, 240, 50)),
                _FakeCtrl("Alex\n昨天的旧消息", "ListItemControl", _Rect(10, 140, 240, 50)),
            ]
            root_holder["children"] = [_make_real_win()]
            events = listener.poll()
            assert len(events) == 1
            assert events[0].chat_title == "Bob"
            assert "刚加你白名单" in events[0].text


def test_local_db_listener_empty_startup_transient_error_same_second_burst_and_media(tmp_path: Path):
    store = StateStore(tmp_path / "ldb.db")
    try:
        listener = LocalWeChatDBListener(str(tmp_path), store, ignore_history_on_start=True)
        now_ts = int(time.time())

        class _FakeWxStore:
            def __init__(self) -> None:
                self.sessions: list[dict] = []
                self.messages: dict[str, list[dict]] = {}
                self.fail_next_get = False

            def list_sessions(self, limit: int = 50, query: str = ""):
                return {"sessions": list(self.sessions)}

            def get_messages(self, chat_id: str, limit: int = 15, include_media: bool = False, transcribe_voice: bool = False):
                if self.fail_next_get:
                    self.fail_next_get = False
                    raise RuntimeError("SQLite database is locked")
                return {"messages": list(self.messages.get(chat_id, []))}

        wx = _FakeWxStore()
        listener._wx_store = wx

        # 1. Empty startup scan MUST NOT mark _initialized=True
        listener.initialize()
        assert listener._initialized is False

        # 2. Sessions appear -> first poll establishes watermark without replaying historical message
        wx.sessions = [{"chat_id": "wxid_a", "name": "Alice", "is_group": False, "last_timestamp": now_ts - 10, "last_message": "old"}]
        wx.messages["wxid_a"] = [{"timestamp": now_ts - 10, "local_id": 100, "type": "text", "sender": "Alice", "text": "old"}]
        assert listener.poll() == []
        assert listener._initialized is True

        # 3. New message arrives, but get_messages throws transient lock error -> must NOT lose message on next poll!
        msg_ts = now_ts + 1
        wx.sessions = [{"chat_id": "wxid_a", "name": "Alice", "is_group": False, "last_timestamp": msg_ts, "last_message": "第一条"}]
        wx.messages["wxid_a"] = [
            {"timestamp": msg_ts, "local_id": 101, "type": "text", "sender": "Alice", "text": "第一条"},
        ]
        wx.fail_next_get = True
        assert listener.poll() == []

        # Retry poll succeeds and yields the message
        ev1 = listener.poll()
        assert len(ev1) == 1
        assert ev1[0].text == "第一条"

        # 4. Second message arrives in the EXACT SAME SECOND (msg_ts) with higher local_id + media message with empty text!
        wx.sessions = [{"chat_id": "wxid_a", "name": "Alice", "is_group": False, "last_timestamp": msg_ts, "last_message": "[图片]"}]
        wx.messages["wxid_a"] = [
            {"timestamp": msg_ts, "local_id": 101, "type": "text", "sender": "Alice", "text": "第一条"},
            {"timestamp": msg_ts, "local_id": 102, "type": "text", "sender": "Alice", "text": "同秒第二条"},
            {"timestamp": msg_ts, "local_id": 103, "type": "image", "sender": "Alice", "text": ""},
        ]
        ev2 = listener.poll()
        assert len(ev2) == 2
        assert ev2[0].text == "同秒第二条"
        assert ev2[1].msg_type == "image"
        assert ev2[1].text == "[图片]"

        # Next poll with unchanged messages produces zero duplicates
        assert listener.poll() == []
    finally:
        store.close()
