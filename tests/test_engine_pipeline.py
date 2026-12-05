"""End-to-end orchestration tests for Debounce, Draft Approval, Whitelist/Group filter, Takeover, and Serialized Sender."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.engine import AutoResponderEngine
from app.listeners.base import MessageListener
from app.llm.factory import MockEchoProvider
from app.models import IncomingMessage, SendResult
from app.sender.base import MessageSender


class NullListener(MessageListener):
    name = "null"

    def initialize(self) -> None:
        pass

    def poll(self) -> list[IncomingMessage]:
        return []

    def list_sessions(self, limit: int = 30, query: str = "") -> list[dict[str, Any]]:
        return [{"chat_id": "wxid_alex", "name": "Alex", "is_group": False, "last_message": "你好"}]

    def health(self) -> dict[str, Any]:
        return {"ok": True, "mode": "null", "detail": "test listener", "tracked_sessions": 1}


class RecordingSender(MessageSender):
    name = "recording"

    def __init__(self, should_fail: bool = False) -> None:
        self.should_fail = should_fail
        self.calls: list[tuple[str, list[str]]] = []
        self._active = 0
        self.max_concurrent = 0
        self._lock = threading.Lock()

    def send(self, chat_title: str, segments: list[str], segment_gaps_sec: list[float]) -> SendResult:
        with self._lock:
            self._active += 1
            self.max_concurrent = max(self.max_concurrent, self._active)
        time.sleep(0.03)
        with self._lock:
            self._active -= 1
            self.calls.append((chat_title, list(segments)))
        if self.should_fail:
            return SendResult(ok=False, detail="窗口标题校验未通过（测试注入）")
        return SendResult(ok=True, detail="ok", verified_title=chat_title, segments_sent=len(segments))

    def probe(self) -> dict[str, Any]:
        return {"ok": True, "sender": self.name, "detail": "recording sender"}


def _make_engine(tmp_path: Path, *, mode: str = "draft_approval", sender: RecordingSender | None = None):
    cfg = AppConfig(mode=mode)
    cfg.storage.db_path = str(tmp_path / "state.db")
    cfg.llm.provider = "mock_echo"
    cfg.listener.whitelist = ["Alex", "测试群"]
    cfg.listener.group_trigger_keywords = ["@我"]
    cfg.delay.active_hours_enabled = False
    cfg.delay.debounce_min_sec = 0.15
    cfg.delay.debounce_max_sec = 0.2
    cfg.delay.debounce_max_total_sec = 0.5
    cfg.delay.think_min_sec = 0.05
    cfg.delay.think_max_sec = 0.5
    cfg.delay.type_min_sec = 0.05
    cfg.delay.type_max_sec = 0.5
    cfg.delay.global_gap_min_sec = 0.05
    cfg.delay.global_gap_max_sec = 0.08
    cfg.rate_limit.per_chat_cooldown_sec = 1

    rec = sender or RecordingSender()
    eng = AutoResponderEngine(
        cfg,
        tmp_path / "config.yaml",
        listener=NullListener(),
        llm_provider=MockEchoProvider(),
        real_sender=rec,
        dry_sender=rec,
        start_background_threads=True,
    )
    return eng, rec


def test_debounce_merges_burst_into_single_draft_and_approval_sends(tmp_path: Path):
    eng, rec = _make_engine(tmp_path, mode="draft_approval")
    try:
        # Three rapid consecutive messages should merge into ONE draft
        for txt in ("在吗", "想问一下", "方案可行吗"):
            r = eng.ingest_message(
                IncomingMessage(
                    chat_id="wxid_alex",
                    chat_title="Alex",
                    sender="Alex",
                    text=txt,
                    timestamp=time.time(),
                    source="local_db",
                ),
                custom_debounce_sec=0.45,
            )
            assert r["accepted"] is True
            time.sleep(0.03)

        # Wait for debounce timer to flush
        deadline = time.time() + 3.0
        drafts = []
        while time.time() < deadline:
            drafts = eng.store.list_drafts(status="pending")
            if drafts:
                break
            time.sleep(0.05)

        assert len(drafts) == 1
        assert "在吗\n想问一下\n方案可行吗" == drafts[0]["incoming_text"]

        # Approve draft with edited reply
        eng.approve_draft(drafts[0]["id"], edited_reply="当然可行，我发你详细说明。", send_immediately=True)

        deadline = time.time() + 3.0
        updated = None
        while time.time() < deadline:
            updated = eng.store.get_draft(drafts[0]["id"])
            if rec.calls and updated and updated["status"] == "sent":
                break
            time.sleep(0.05)

        assert len(rec.calls) == 1
        assert rec.calls[0][0] == "Alex"
        assert rec.calls[0][1] == ["当然可行，我发你详细说明。"]
        assert rec.max_concurrent == 1
        assert updated is not None and updated["status"] == "sent"
    finally:
        eng.stop()
        eng.store.close()


def test_whitelist_group_trigger_and_sensitive_downgrade(tmp_path: Path):
    eng, _ = _make_engine(tmp_path, mode="whitelist_auto")
    try:
        # Non-whitelisted contact ignored
        r_stranger = eng.ingest_message(
            IncomingMessage(chat_id="wxid_stranger", chat_title="陌生人", sender="陌生人", text="hi", timestamp=time.time()),
            immediate_flush=True,
        )
        assert r_stranger["accepted"] is False

        # Group without @ trigger ignored
        r_grp_no = eng.ingest_message(
            IncomingMessage(chat_id="123@chatroom", chat_title="测试群", sender="张三", text="大家好", timestamp=time.time(), is_group=True),
            immediate_flush=True,
        )
        assert r_grp_no["accepted"] is False

        # Group with @ trigger AND sensitive keyword -> downgraded to draft even in whitelist_auto!
        r_grp_sens = eng.ingest_message(
            IncomingMessage(
                chat_id="123@chatroom",
                chat_title="测试群",
                sender="张三",
                text="@我 请问报价和转账账号发一下",
                timestamp=time.time(),
                is_group=True,
            ),
            immediate_flush=True,
        )
        assert r_grp_sens["accepted"] is True
        assert r_grp_sens["outcome"]["status"] == "draft_created"
    finally:
        eng.stop()
        eng.store.close()


def test_human_takeover_mutes_chat_but_bot_echo_does_not(tmp_path: Path):
    eng, _ = _make_engine(tmp_path, mode="whitelist_auto")
    try:
        # Record a real bot send first
        eng.store.record_sent("wxid_alex", "Alex", "这是机器人刚发的消息", dry_run=False)

        # Bot echo observed in local_db must NOT mute
        r_echo = eng.ingest_message(
            IncomingMessage(chat_id="wxid_alex", chat_title="Alex", sender="我", text="这是机器人刚发的消息", timestamp=time.time(), is_self=True)
        )
        assert r_echo["reason"] == "识别为机器人刚发出的回显消息"
        assert eng.store.get_active_mute("wxid_alex") is None

        # Genuine human message MUST trigger takeover mute
        r_human = eng.ingest_message(
            IncomingMessage(chat_id="wxid_alex", chat_title="Alex", sender="我", text="兄弟我亲自回你了", timestamp=time.time(), is_self=True)
        )
        assert r_human["reason"] == "触发人工接管静音"
        assert eng.store.get_active_mute("wxid_alex") is not None
    finally:
        eng.stop()
        eng.store.close()


def test_consecutive_send_failures_trip_global_pause(tmp_path: Path):
    failing_sender = RecordingSender(should_fail=True)
    eng, _ = _make_engine(tmp_path, mode="whitelist_auto", sender=failing_sender)
    try:
        # Enqueue two jobs that will fail title verification
        for i in range(2):
            eng._enqueue_job(
                chat_id=f"c{i}",
                chat_title=f"User{i}",
                is_group=False,
                incoming_text="hi",
                reply_text="hello",
                segments=["hello"],
                segment_gaps_sec=[],
                wait_sec=0.02,
                delay_plan={},
                dry_run=False,
                bypass_rate_limit=True,
            )

        deadline = time.time() + 3.0
        while time.time() < deadline and not eng.config.paused:
            time.sleep(0.05)

        assert eng.config.paused is True
        assert len(failing_sender.calls) == 2
    finally:
        eng.stop()
        eng.store.close()


def test_split_segment_echo_does_not_mute_and_no_hardcoded_username(tmp_path: Path):
    cfg = AppConfig()
    assert "HONOR" not in cfg.listener.readonly_plugin_dir

    eng, _ = _make_engine(tmp_path, mode="whitelist_auto")
    try:
        full_reply = "第一段先把核心思路理清，先讲本地只读与桌面校验。\n第二段再补充具体风控和白名单用法。"
        eng.store.record_sent(
            "wxid_alex",
            "Alex",
            full_reply,
            dry_run=False,
            segments=[
                "第一段先把核心思路理清，先讲本地只读与桌面校验。",
                "第二段再补充具体风控和白名单用法。",
            ],
        )
        assert eng.store.count_sent_since(0.0, chat_id="wxid_alex", include_dry_run=False) == 1

        for seg in ("第一段先把核心思路理清，先讲本地只读与桌面校验。", "第二段再补充具体风控和白名单用法。"):
            r = eng.ingest_message(
                IncomingMessage(
                    chat_id="wxid_alex",
                    chat_title="Alex",
                    sender="我",
                    text=seg,
                    timestamp=time.time(),
                    is_self=True,
                )
            )
            assert r["reason"] == "识别为机器人刚发出的回显消息"
            assert eng.store.get_active_mute("wxid_alex") is None
    finally:
        eng.stop()
        eng.store.close()


def test_double_approve_prevented_and_failed_draft_rolls_back(tmp_path: Path):
    failing_sender = RecordingSender(should_fail=True)
    eng, _ = _make_engine(tmp_path, mode="draft_approval", sender=failing_sender)
    try:
        r = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex",
                chat_title="Alex",
                sender="Alex",
                text="请确认一下细节",
                timestamp=time.time(),
                source="local_db",
            ),
            immediate_flush=True,
        )
        draft_id = r["outcome"]["draft"]["id"]

        # First approve succeeds and transitions status to approved
        eng.approve_draft(draft_id, edited_reply="好的马上核对", send_immediately=True)

        # Second rapid approve must be rejected to prevent duplicate sends
        raised = False
        try:
            eng.approve_draft(draft_id, edited_reply="好的马上核对", send_immediately=True)
        except ValueError:
            raised = True
        assert raised is True

        # Wait for failing sender to run -> draft must roll back to pending with failure reason
        deadline = time.time() + 3.0
        while time.time() < deadline:
            cur = eng.store.get_draft(draft_id)
            if cur and cur["status"] == "pending" and "上次发送失败" in cur["reason"]:
                break
            time.sleep(0.05)

        rolled = eng.store.get_draft(draft_id)
        assert rolled is not None
        assert rolled["status"] == "pending"
        assert "上次发送失败" in rolled["reason"]
    finally:
        eng.stop()
        eng.store.close()


def test_post_llm_takeover_blocks_queueing(tmp_path: Path):
    eng, rec = _make_engine(tmp_path, mode="whitelist_auto")
    try:
        orig_generate = eng.llm.generate

        def slow_generate(**kwargs):
            # Owner manually sends message while LLM is thinking
            eng.rate_limiter.trigger_human_takeover("wxid_alex", "Alex")
            return orig_generate(**kwargs)

        eng.llm.generate = slow_generate  # type: ignore[method-assign]
        res = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex",
                chat_title="Alex",
                sender="Alex",
                text="在吗，方案怎么跑？",
                timestamp=time.time(),
                source="local_db",
            ),
            immediate_flush=True,
        )
        assert res["outcome"]["status"] == "rate_limited"
        assert res["outcome"]["rule"] == "chat_muted"
        assert len(rec.calls) == 0
    finally:
        eng.stop()
        eng.store.close()


def test_multisegment_echo_preregistered_during_send_and_partial_failure_keeps_sent_echo(tmp_path: Path):
    """P0-2: Bot echo hashes must be pre-registered BEFORE sender.send() so mid-send polling never false-mutes."""
    mid_send_results: list[dict[str, Any]] = []
    engine_ref: dict[str, AutoResponderEngine] = {}

    class _SplitRaceSender(MessageSender):
        name = "split_race"

        def __init__(self, fail_second: bool = False) -> None:
            self.fail_second = fail_second

        def send(self, chat_title: str, segments: list[str], segment_gaps_sec: list[float]) -> SendResult:
            # Simulate local_db background poll observing segment 1 while sender is still between seg 1 and seg 2!
            eng = engine_ref["eng"]
            mid_res = eng.ingest_message(
                IncomingMessage(
                    chat_id="wxid_alex",
                    chat_title="Alex",
                    sender="我",
                    text=segments[0],
                    timestamp=time.time(),
                    is_self=True,
                )
            )
            mid_send_results.append(mid_res)
            if self.fail_second:
                return SendResult(ok=False, detail="第2段发送中断", segments_sent=1)
            return SendResult(ok=True, detail="ok", verified_title=chat_title, segments_sent=len(segments))

        def probe(self) -> dict[str, Any]:
            return {"ok": True, "sender": self.name, "detail": "ok"}

    sender = _SplitRaceSender(fail_second=True)
    eng, _ = _make_engine(tmp_path, mode="whitelist_auto", sender=sender)
    engine_ref["eng"] = eng
    try:
        eng._enqueue_job(
            chat_id="wxid_alex",
            chat_title="Alex",
            is_group=False,
            incoming_text="讲讲细节",
            reply_text="第一段正文\n第二段正文",
            segments=["第一段正文", "第二段正文"],
            segment_gaps_sec=[0.05],
            wait_sec=0.02,
            delay_plan={},
            dry_run=False,
            bypass_rate_limit=True,
        )

        deadline = time.time() + 3.0
        while time.time() < deadline and not mid_send_results:
            time.sleep(0.03)
        time.sleep(0.1)

        # Mid-send echo of segment 1 MUST be recognized as bot echo (zero false mute!)
        assert len(mid_send_results) == 1
        assert mid_send_results[0]["reason"] == "识别为机器人刚发出的回显消息"
        assert eng.store.get_active_mute("wxid_alex") is None

        # Even after partial failure (segments_sent=1), segment 1 echo stays recognized while unsent segment 2 is purged
        assert eng.store.is_recent_bot_message("wxid_alex", "第一段正文") is True
        assert eng.store.is_recent_bot_message("wxid_alex", "第二段正文") is False
    finally:
        eng.stop()
        eng.store.close()


def test_approved_draft_blocked_by_pause_and_post_approval_takeover(tmp_path: Path):
    """P0-2: Emergency pause and post-approval human takeover MUST cancel delayed approved drafts."""
    eng, rec = _make_engine(tmp_path, mode="draft_approval")
    try:
        # 1. Pause after approval must cancel execution and roll draft back to pending
        r1 = eng.ingest_message(
            IncomingMessage(chat_id="wxid_alex", chat_title="Alex", sender="Alex", text="测试急停", timestamp=time.time()),
            immediate_flush=True,
        )
        d1 = r1["outcome"]["draft"]["id"]
        eng.store.update_draft(d1, reply_text="准备发出的回复")
        # Give draft a brief wait window, then pause before it fires
        eng.approve_draft(d1, edited_reply="准备发出的回复", send_immediately=False)
        eng.set_paused(True, reason="用户点击紧急暂停")

        # Approving while paused must also be rejected immediately
        r_blocked = eng.store.create_draft("wxid_alex", "Alex", False, "hi", "reply", "manual", {})
        raised_pause = False
        try:
            eng.approve_draft(r_blocked["id"], send_immediately=True)
        except ValueError:
            raised_pause = True
        assert raised_pause is True

        deadline = time.time() + 3.0
        while time.time() < deadline:
            cur = eng.store.get_draft(d1)
            if cur and cur["status"] == "pending" and "紧急暂停" in cur["reason"]:
                break
            time.sleep(0.05)
        cur1 = eng.store.get_draft(d1)
        assert cur1 is not None and cur1["status"] == "pending"
        assert len(rec.calls) == 0

        # Resume and test #2: human takeover after approval purges _outbox and rolls draft back to pending
        eng.set_paused(False, reason="恢复")
        eng.approve_draft(d1, edited_reply="延迟发送中", send_immediately=False)
        # Ensure wait is long enough by pushing ready_at slightly ahead, then simulate owner replying manually
        with eng._outbox_cond:
            for j in eng._outbox:
                if j.draft_id == d1:
                    j.ready_at = time.time() + 10.0

        ht = eng.ingest_message(
            IncomingMessage(chat_id="wxid_alex", chat_title="Alex", sender="我", text="我自己回啦", timestamp=time.time(), is_self=True)
        )
        assert ht["reason"] == "触发人工接管静音"
        assert ht["cancelled_outbox"] >= 1
        cur2 = eng.store.get_draft(d1)
        assert cur2 is not None and cur2["status"] == "pending"
        assert "人工接管" in cur2["reason"]
        assert len(rec.calls) == 0
    finally:
        eng.stop()
        eng.store.close()


def test_group_trigger_empty_fail_closed_and_non_text_media_downgrades_to_draft(tmp_path: Path):
    """P1-3: Empty group_trigger_keywords must Fail-Closed; non-text media must force human draft."""
    eng, rec = _make_engine(tmp_path, mode="whitelist_auto")
    try:
        # Empty group triggers -> Fail-Closed (never auto-reply to group chatter)
        eng.update_config({"listener": {"group_trigger_keywords": []}})
        r_grp = eng.ingest_message(
            IncomingMessage(chat_id="123@chatroom", chat_title="测试群", sender="张三", text="@我 在吗", timestamp=time.time(), is_group=True),
            immediate_flush=True,
        )
        assert r_grp["accepted"] is False

        # Non-text media (image / voice placeholder) -> MUST downgrade to human draft even in whitelist_auto!
        r_img = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex",
                chat_title="Alex",
                sender="Alex",
                text="[图片]",
                timestamp=time.time(),
                msg_type="image",
            ),
            immediate_flush=True,
        )
        assert r_img["accepted"] is True
        assert r_img["outcome"]["status"] == "draft_created"
        assert "非文本" in r_img["outcome"]["draft"]["reason"]

        r_voice = eng.ingest_message(
            IncomingMessage(
                chat_id="wxid_alex",
                chat_title="Alex",
                sender="Alex",
                text="[语音]",
                timestamp=time.time(),
                msg_type="text",
            ),
            immediate_flush=True,
        )
        assert r_voice["accepted"] is True
        assert r_voice["outcome"]["status"] == "draft_created"
        assert len(rec.calls) == 0
    finally:
        eng.stop()
        eng.store.close()


def test_clear_outbox_restart_recovery_reject_guard_and_probe_cache(tmp_path: Path):
    """P1-4 + P1-2 + Extra Bug C: clear_outbox & restart recover approved drafts; reject guards status; probes cached."""
    probe_calls = 0

    class _CountingSender(RecordingSender):
        def probe(self) -> dict[str, Any]:
            nonlocal probe_calls
            probe_calls += 1
            return {"ok": True, "sender": self.name, "window_ready": True, "detail": "ok"}

    eng, _ = _make_engine(tmp_path, mode="draft_approval", sender=_CountingSender())
    try:
        # 1. Probe caching: two consecutive status_snapshot() calls only probe once; force_probe / update_config invalidates
        eng.status_snapshot()
        eng.status_snapshot()
        assert probe_calls == 1
        eng.status_snapshot(force_probe=True)
        assert probe_calls == 2
        eng.update_config({"mode": "draft_approval"})
        eng.status_snapshot()
        assert probe_calls == 3

        # 2. clear_outbox rolls approved draft back to pending
        d = eng.store.create_draft("wxid_alex", "Alex", False, "hello", "reply", "test", {"effective_wait_sec": 30.0})
        eng.approve_draft(d["id"], send_immediately=False)
        assert eng.store.get_draft(d["id"])["status"] == "approved"

        # Extra Bug C: reject_draft MUST reject an already-approved draft with ValueError!
        raised_reject = False
        try:
            eng.reject_draft(d["id"])
        except ValueError:
            raised_reject = True
        assert raised_reject is True

        cleared = eng.clear_outbox()
        assert cleared == 1
        rolled = eng.store.get_draft(d["id"])
        assert rolled is not None and rolled["status"] == "pending"
        assert "清空" in rolled["reason"]

        # 3. Orphaned 'approved' draft in SQLite is recovered back to 'pending' on engine restart
        eng.store.update_draft(d["id"], status="approved")
        eng.stop()
        eng.start()
        recovered = eng.store.get_draft(d["id"])
        assert recovered is not None and recovered["status"] == "pending"
    finally:
        eng.stop()
        eng.store.close()
