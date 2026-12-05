"""Core orchestration engine connecting Listener -> Filter -> Debounce -> RateLimiter -> LLM -> Draft/Outbox -> Serialized Sender."""

from __future__ import annotations

import itertools
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from app.config import AppConfig, deep_merge_config, save_config
from app.delay_engine import DelayEngine
from app.listeners.base import MessageListener
from app.listeners.local_db_listener import LocalWeChatDBListener
from app.listeners.macos_ax_listener import WeChatMacOSAXListener
from app.listeners.uia_listener import WeChatUIAListener
from app.llm.base import LLMProvider
from app.llm.factory import build_llm_provider
from app.models import IncomingMessage, SendJob
from app.rate_limiter import RateLimiter
from app.sender.base import MessageSender
from app.sender.dry_run import DryRunSender
from app.sender.wechat_macos_sender import WeChatMacOSSender
from app.sender.wechat_uia_sender import WeChatUIASender
from app.storage import StateStore, text_fingerprint

_NON_TEXT_PLACEHOLDERS: tuple[str, ...] = (
    "[图片]",
    "[语音]",
    "[视频]",
    "[文件]",
    "[动画表情]",
    "[表情]",
    "[红包]",
    "[微信红包]",
    "[转账]",
    "[位置]",
    "[名片]",
    "[小程序]",
    "[小程序/链接]",
    "[链接]",
    "[聊天记录]",
    "[合并转发]",
    "[视频号]",
    "[语音通话]",
    "[视频通话]",
    "[语音/视频通话]",
)


class AutoResponderEngine:
    def __init__(
        self,
        config: AppConfig,
        config_path: Path,
        *,
        store: StateStore | None = None,
        listener: MessageListener | None = None,
        llm_provider: LLMProvider | None = None,
        real_sender: MessageSender | None = None,
        dry_sender: MessageSender | None = None,
        delay_engine: DelayEngine | None = None,
        rate_limiter: RateLimiter | None = None,
        start_background_threads: bool = True,
    ) -> None:
        self.config = config
        self.config_path = config_path

        db_path = Path(config.storage.db_path)
        if not db_path.is_absolute():
            db_path = config_path.parent / db_path
        self.store = store or StateStore(db_path)

        self.delay_engine = delay_engine or DelayEngine(config.delay)
        self.rate_limiter = rate_limiter or RateLimiter(config.rate_limit, self.store)
        self.llm: LLMProvider = llm_provider or build_llm_provider(config.llm, self.store)
        self.real_sender: MessageSender = real_sender or self._build_real_sender(config)
        self.dry_sender: MessageSender = dry_sender or DryRunSender()
        self.listener: MessageListener = listener or self._build_listener(config)

        # Debounce state
        self._lock = threading.RLock()
        self._buf: dict[str, list[IncomingMessage]] = defaultdict(list)
        self._first_ts: dict[str, float] = {}
        self._flush_at: dict[str, float] = {}
        self._timers: dict[str, threading.Timer] = {}

        # Global single-threaded serialized outbox queue
        self._job_seq = itertools.count(1)
        self._outbox: deque[SendJob] = deque()
        self._outbox_cond = threading.Condition()
        self._last_global_send_done = 0.0
        self._next_global_slot_at = 0.0
        self._currently_sending: dict[str, Any] | None = None

        # Lifecycle & status probe TTL cache (avoids hammering desktop AX/UIA on every 2.5s UI poll)
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._sender_thread: threading.Thread | None = None
        self._started_at = time.time()
        self._probe_cache_ttl_sec = 10.0
        self._probe_cache_lock = threading.Lock()
        self._sender_probe_cache: dict[str, Any] | None = None
        self._sender_probe_ts: float = 0.0
        self._listener_health_cache: dict[str, Any] | None = None
        self._listener_health_ts: float = 0.0

        if start_background_threads:
            self.start()

    def _invalidate_probe_cache(self) -> None:
        with self._probe_cache_lock:
            self._sender_probe_cache = None
            self._sender_probe_ts = 0.0
            self._listener_health_cache = None
            self._listener_health_ts = 0.0

    def _build_real_sender(self, cfg: AppConfig) -> MessageSender:
        if sys.platform == "darwin":
            return WeChatMacOSSender(cfg.sender, self.delay_engine)
        return WeChatUIASender(cfg.sender, self.delay_engine)

    def _build_listener(self, cfg: AppConfig) -> MessageListener:
        if cfg.listener.mode == "uia":
            if sys.platform == "darwin":
                return WeChatMacOSAXListener(
                    process_names=cfg.sender.process_names,
                    ignore_history_on_start=cfg.listener.ignore_history_on_start,
                )
            return WeChatUIAListener(
                window_titles=cfg.sender.window_titles,
                process_names=cfg.sender.process_names,
                ignore_history_on_start=cfg.listener.ignore_history_on_start,
            )
        return LocalWeChatDBListener(
            plugin_server_dir=cfg.listener.readonly_plugin_dir,
            state_store=self.store,
            ignore_history_on_start=cfg.listener.ignore_history_on_start,
        )

    def start(self) -> None:
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._stop_event.clear()
        requeued = self.store.requeue_stale_approved_drafts("上次运行中断前尚未发出，已自动退回待审箱")
        if requeued:
            self.store.log("warning", "draft", f"启动自检：已将 {requeued} 条上次重启前未发出的已批准草稿退回待审箱")
        try:
            self.listener.initialize()
        except Exception as exc:
            self.store.log("warning", "listener", f"监听器初始化告警: {exc}")

        self._poll_thread = threading.Thread(
            target=self._poll_loop, name="wx-listener-poll", daemon=True
        )
        self._sender_thread = threading.Thread(
            target=self._sender_loop, name="wx-serial-sender", daemon=True
        )
        self._poll_thread.start()
        self._sender_thread.start()
        self.store.log(
            "info",
            "system",
            f"引擎已启动（模式={self.config.mode}，监听={self.config.listener.mode}，模型={self.config.llm.provider}）",
        )

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            for t in list(self._timers.values()):
                t.cancel()
            self._timers.clear()
        with self._outbox_cond:
            self._outbox_cond.notify_all()
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=3.0)
        if self._sender_thread and self._sender_thread.is_alive():
            self._sender_thread.join(timeout=3.0)
        self.store.log("info", "system", "引擎已安全停止")

    # ---- Hot Config Updates & Emergency Controls ----

    def update_config(self, patch: dict[str, Any]) -> AppConfig:
        with self._lock:
            old_listener_mode = self.config.listener.mode
            old_plugin_dir = self.config.listener.readonly_plugin_dir
            new_cfg = deep_merge_config(self.config, patch)
            self.config = new_cfg
            save_config(self.config_path, new_cfg)

            self.delay_engine.update_config(new_cfg.delay)
            self.rate_limiter.update_config(new_cfg.rate_limit)
            if isinstance(self.real_sender, (WeChatUIASender, WeChatMacOSSender)):
                self.real_sender.update_config(new_cfg.sender)
            self.llm = build_llm_provider(new_cfg.llm, self.store)

            if (
                new_cfg.listener.mode != old_listener_mode
                or new_cfg.listener.readonly_plugin_dir != old_plugin_dir
            ):
                self.listener = self._build_listener(new_cfg)
                self.listener.initialize()

            self._invalidate_probe_cache()
            self.store.log(
                "info",
                "config",
                f"配置已热更新（模式={new_cfg.mode}，监听={new_cfg.listener.mode}，模型={new_cfg.llm.provider}）",
            )
            return new_cfg

    def set_paused(self, paused: bool, reason: str = "") -> None:
        with self._lock:
            self.config.paused = paused
            save_config(self.config_path, self.config)
            if not paused:
                self.rate_limiter.reset_failures()
            self._invalidate_probe_cache()
            msg = f"系统已{'紧急暂停（熔断只读）' if paused else '恢复运行'}"
            if reason:
                msg += f"：{reason}"
            self.store.log("warning" if paused else "info", "control", msg)

    def clear_outbox(self) -> int:
        with self._outbox_cond:
            dropped = list(self._outbox)
            self._outbox.clear()
        requeued = 0
        for job in dropped:
            if job.draft_id is not None:
                self.store.update_draft(
                    job.draft_id,
                    status="pending",
                    reason="待发队列已被清空，已自动退回待审箱",
                )
                requeued += 1
        n = len(dropped)
        if n:
            extra = f"（其中 {requeued} 条草稿已退回待审箱）" if requeued else ""
            self.store.log("warning", "queue", f"已清空 {n} 条待发队列任务{extra}")
        return n

    # ---- Admission Filters ----

    def _is_blacklisted(self, chat_id: str, chat_title: str) -> bool:
        bl = {x.strip().lower() for x in self.config.listener.blacklist if x.strip()}
        return chat_id.strip().lower() in bl or chat_title.strip().lower() in bl

    def _is_whitelisted(self, chat_id: str, chat_title: str, source: str) -> bool:
        if source == "simulator":
            return True
        wl = [x.strip().lower() for x in self.config.listener.whitelist if x.strip()]
        if not wl:
            return False
        cid = chat_id.strip().lower()
        ctitle = chat_title.strip().lower()
        return any(w == cid or w == ctitle for w in wl)

    def _matches_group_trigger(self, text: str) -> bool:
        triggers = [k.strip().lower() for k in self.config.listener.group_trigger_keywords if k.strip()]
        if not triggers:
            # Fail-Closed: empty trigger list never auto-replies to every message in a group
            return False
        tl = (text or "").lower()
        return any(k in tl for k in triggers)

    @staticmethod
    def _detect_non_text_media(msgs: list[IncomingMessage]) -> str:
        """Return a short human-readable media descriptor if any message in the batch is non-text media."""
        hits: list[str] = []
        for m in msgs:
            mtype = (m.msg_type or "text").strip().lower()
            if mtype not in ("", "text"):
                label = m.text.strip() if m.text.strip().startswith("[") else f"[{mtype}]"
                if label not in hits:
                    hits.append(label)
            txt = (m.text or "").strip()
            for token in _NON_TEXT_PLACEHOLDERS:
                if token in txt and token not in hits:
                    hits.append(token)
        return "、".join(hits[:3])

    # ---- Message Ingestion (Live Listener & Simulator) ----

    def ingest_message(
        self,
        msg: IncomingMessage,
        *,
        immediate_flush: bool = False,
        custom_debounce_sec: float | None = None,
    ) -> dict[str, Any]:
        """Entry point for both live polled messages and sandbox simulator events."""
        if not msg.text.strip():
            return {"accepted": False, "reason": "空消息已忽略"}

        # 1. Human takeover detection: owner manually sent a message in this chat!
        if msg.is_self:
            if self.store.is_recent_bot_message(msg.chat_id, msg.text):
                return {"accepted": False, "reason": "识别为机器人刚发出的回显消息"}
            until = self.rate_limiter.trigger_human_takeover(msg.chat_id, msg.chat_title)
            with self._lock:
                if msg.chat_id in self._timers:
                    self._timers.pop(msg.chat_id).cancel()
                self._buf.pop(msg.chat_id, None)
                self._first_ts.pop(msg.chat_id, None)
                self._flush_at.pop(msg.chat_id, None)
            dropped_jobs: list[SendJob] = []
            with self._outbox_cond:
                kept = deque()
                for job in self._outbox:
                    if job.chat_id == msg.chat_id:
                        dropped_jobs.append(job)
                    else:
                        kept.append(job)
                self._outbox = kept
            for job in dropped_jobs:
                if job.draft_id is not None:
                    self.store.update_draft(
                        job.draft_id,
                        status="pending",
                        reason="检测到主人亲自回复（人工接管），已取消队列中的待发草稿并退回待审",
                    )
            self.store.append_turn(msg.chat_id, "assistant", msg.text, sender="我")
            extra_drop = f"并取消 {len(dropped_jobs)} 条排队待发任务" if dropped_jobs else "并取消待发聚合"
            self.store.log(
                "warning",
                "breaker",
                f"检测到主人手动发消息，已对该会话静音 {self.config.rate_limit.human_takeover_mute_sec} 秒{extra_drop}",
                chat_id=msg.chat_id,
                chat_title=msg.chat_title,
                meta={"muted_until": until, "cancelled_outbox": len(dropped_jobs)},
            )
            return {
                "accepted": False,
                "reason": "触发人工接管静音",
                "muted_until": until,
                "cancelled_outbox": len(dropped_jobs),
            }

        # 2. Blacklist & Pause checks
        if self._is_blacklisted(msg.chat_id, msg.chat_title):
            return {"accepted": False, "reason": "命中黑名单已忽略"}

        if self.config.paused:
            self.store.log(
                "info",
                "filter",
                "系统处于暂停状态，已跳过新消息",
                chat_id=msg.chat_id,
                chat_title=msg.chat_title,
            )
            return {"accepted": False, "reason": "系统已暂停"}

        # 3. Whitelist & Group @ trigger
        if not self._is_whitelisted(msg.chat_id, msg.chat_title, msg.source):
            return {"accepted": False, "reason": "不在白名单内，已静默忽略"}

        if msg.is_group and not self._matches_group_trigger(msg.text):
            return {"accepted": False, "reason": "群聊消息未命中触发词/@，已忽略"}

        # 4. Mute check before buffering
        active_mute = self.store.get_active_mute(msg.chat_id)
        if active_mute:
            rem = int(max(1.0, active_mute["muted_until"] - time.time()))
            self.store.log(
                "info",
                "breaker",
                f"会话静音中（{active_mute['reason']}，剩余 {rem}s），忽略来信",
                chat_id=msg.chat_id,
                chat_title=msg.chat_title,
            )
            return {"accepted": False, "reason": f"会话静音中（剩余 {rem}s）"}

        # 5. Ping-Pong bot loop check (strictly bucketed by live vs dry-run)
        is_dry_event = (self.config.mode == "dry_run") or (msg.source == "simulator")
        if self.rate_limiter.record_incoming_and_check_pingpong(
            msg.chat_id, msg.chat_title, is_dry_run=is_dry_event
        ):
            self.store.log(
                "warning",
                "breaker",
                "触发 Ping-Pong 机器人互轰熔断，已自动静音该会话",
                chat_id=msg.chat_id,
                chat_title=msg.chat_title,
            )
            return {"accepted": False, "reason": "触发 Ping-Pong 互轰熔断"}

        # 6. Debounce aggregation
        now = time.time()
        with self._lock:
            self._buf[msg.chat_id].append(msg)
            self._first_ts.setdefault(msg.chat_id, now)
            elapsed = now - self._first_ts[msg.chat_id]
            buffered_count = len(self._buf[msg.chat_id])

            if msg.chat_id in self._timers:
                self._timers.pop(msg.chat_id).cancel()

            if immediate_flush:
                self._flush_at.pop(msg.chat_id, None)
            else:
                wait = (
                    custom_debounce_sec
                    if custom_debounce_sec is not None
                    else self.delay_engine.next_debounce_wait(elapsed)
                )
                self._flush_at[msg.chat_id] = now + wait
                timer = threading.Timer(wait, self._flush_chat, args=(msg.chat_id,))
                timer.daemon = True
                self._timers[msg.chat_id] = timer
                timer.start()
                self.store.log(
                    "info",
                    "debounce",
                    f"已收进防抖缓冲（第 {buffered_count} 条），将在 {wait:.1f}s 后合并触发 AI",
                    chat_id=msg.chat_id,
                    chat_title=msg.chat_title,
                    meta={"text": msg.text[:100], "debounce_sec": round(wait, 2)},
                )
                return {
                    "accepted": True,
                    "buffered_count": buffered_count,
                    "debounce_sec": round(wait, 2),
                }

        # Immediate synchronous flush path (primarily for deterministic testing / API trigger)
        outcome = self._flush_chat(msg.chat_id)
        return {"accepted": True, "flushed": True, "outcome": outcome}

    # ---- Debounce Flush -> Rate Limit -> LLM -> Draft or Outbox ----

    def _flush_chat(self, chat_id: str) -> dict[str, Any]:
        with self._lock:
            msgs = self._buf.pop(chat_id, [])
            self._first_ts.pop(chat_id, None)
            self._flush_at.pop(chat_id, None)
            self._timers.pop(chat_id, None)

        if not msgs or self.config.paused:
            return {"status": "skipped", "reason": "empty_or_paused"}

        chat_title = msgs[-1].chat_title
        is_group = msgs[-1].is_group
        source = msgs[-1].source
        is_dry_run = (self.config.mode == "dry_run") or (source == "simulator")
        merged_text = "\n".join(m.text.strip() for m in msgs if m.text.strip())

        # Record user turn into conversation memory
        self.store.append_turn(chat_id, "user", merged_text, sender=msgs[-1].sender)

        # Pre-LLM rate limit check (saves LLM tokens when chat is throttled/muted)
        pre_decision = self.rate_limiter.check_allowed(
            chat_id, chat_title, incoming_text=merged_text, is_dry_run=is_dry_run
        )
        if not pre_decision.allowed:
            if pre_decision.triggered_pause and not is_dry_run:
                self.set_paused(True, reason=pre_decision.reason)
            self.store.log(
                "warning",
                "rate_limit",
                f"频控拦截：{pre_decision.reason}",
                chat_id=chat_id,
                chat_title=chat_title,
                meta={"rule": pre_decision.rule, "retry_after_sec": pre_decision.retry_after_sec},
            )
            return {"status": "rate_limited", "rule": pre_decision.rule, "reason": pre_decision.reason}

        # Non-text / media messages (image, voice, video, file, red packet, etc.) -> force human draft, never auto-hallucinate
        media_hint = self._detect_non_text_media(msgs)
        if media_hint:
            safe_reply = f"刚看到你发了{media_hint}，我稍后亲自看下再回复你~"
            delay_plan = self.delay_engine.plan_reply_delay(merged_text, safe_reply, 0.0)
            draft_reason = f"检测到非文本/媒体消息（{media_hint}），已自动降级为人工草稿避免答非所问"
            draft = self.store.create_draft(
                chat_id=chat_id,
                chat_title=chat_title,
                is_group=is_group,
                incoming_text=merged_text,
                reply_text=safe_reply,
                reason=draft_reason,
                delay_plan=delay_plan.to_dict(),
            )
            self.store.log(
                "info",
                "draft",
                f"非文本消息已转待审草稿 #{draft['id']}（{media_hint}）",
                chat_id=chat_id,
                chat_title=chat_title,
                meta={"draft_id": draft["id"], "media_hint": media_hint},
            )
            return {"status": "draft_created", "draft": draft}

        # Generate AI reply
        history = self.store.get_recent_turns(
            chat_id, limit=self.config.llm.context_window_messages
        )
        # Drop the just-appended final user message from history so we don't duplicate it in prompt
        if history and history[-1]["role"] == "user" and history[-1]["content"] == merged_text:
            history = history[:-1]

        try:
            active_llm = self.llm
            if source == "simulator":
                if (
                    self.config.llm.provider == "openai_compat"
                    and not self.config.llm.openai_compat.api_key
                    and "127.0.0.1" not in self.config.llm.openai_compat.base_url
                    and "localhost" not in self.config.llm.openai_compat.base_url
                ) or (
                    self.config.llm.provider == "dify"
                    and not self.config.llm.dify.api_key
                ):
                    from app.llm.factory import MockEchoProvider

                    active_llm = MockEchoProvider()
                    self.store.log(
                        "info",
                        "llm",
                        "尚未配置外部 API Key，沙盒演练自动回退到本地模拟模型（填入 Key 后自动切换真实大模型）",
                        chat_id=chat_id,
                        chat_title=chat_title,
                    )

            llm_res = active_llm.generate(
                chat_id=chat_id,
                chat_title=chat_title,
                incoming_text=merged_text,
                history=history,
                system_prompt=self.config.llm.system_prompt,
                max_reply_chars=self.config.llm.max_reply_chars,
            )
        except Exception as exc:
            self.store.log(
                "error",
                "llm",
                f"AI 生成回复失败: {exc}",
                chat_id=chat_id,
                chat_title=chat_title,
            )
            return {"status": "llm_error", "error": str(exc)}

        if not llm_res.text:
            return {"status": "empty_reply"}

        # Plan human-like delay & segmentation
        delay_plan = self.delay_engine.plan_reply_delay(
            merged_text, llm_res.text, llm_res.elapsed_sec
        )

        # Post-LLM check (guards against human takeover or rate-limit hit during LLM inference + checks sensitive keywords)
        post_decision = self.rate_limiter.check_allowed(
            chat_id,
            chat_title,
            incoming_text=merged_text,
            reply_text=llm_res.text,
            is_dry_run=is_dry_run,
        )
        if not post_decision.allowed:
            if post_decision.triggered_pause and not is_dry_run:
                self.set_paused(True, reason=post_decision.reason)
            self.store.log(
                "warning",
                "rate_limit",
                f"LLM 生成后复检拦截：{post_decision.reason}",
                chat_id=chat_id,
                chat_title=chat_title,
                meta={"rule": post_decision.rule},
            )
            return {"status": "rate_limited", "rule": post_decision.rule, "reason": post_decision.reason}

        # Decide Draft Approval vs Auto-Queue vs Dry-Run
        must_draft = False
        draft_reason = ""
        if self.config.mode == "draft_approval":
            must_draft = True
            draft_reason = "当前处于半自动草稿审批模式"
        elif post_decision.force_draft:
            must_draft = True
            draft_reason = post_decision.reason
        elif not delay_plan.active_hours_ok:
            must_draft = True
            draft_reason = (
                f"当前不在作息活跃时段（{self.config.delay.active_start_hour}:00–"
                f"{self.config.delay.active_end_hour}:00），已自动转人工草稿"
            )

        if must_draft:
            draft = self.store.create_draft(
                chat_id=chat_id,
                chat_title=chat_title,
                is_group=is_group,
                incoming_text=merged_text,
                reply_text=llm_res.text,
                reason=draft_reason,
                delay_plan=delay_plan.to_dict(),
            )
            self.store.log(
                "info",
                "draft",
                f"已生成待审草稿 #{draft['id']}（{draft_reason}；拟人预计延迟 {delay_plan.effective_wait_sec:.1f}s）",
                chat_id=chat_id,
                chat_title=chat_title,
                meta={"draft_id": draft["id"], "delay_plan": delay_plan.to_dict()},
            )
            return {"status": "draft_created", "draft": draft}

        # Auto-enqueue into serialized outbox
        use_dry = (self.config.mode == "dry_run") or (source == "simulator")
        job = self._enqueue_job(
            chat_id=chat_id,
            chat_title=chat_title,
            is_group=is_group,
            incoming_text=merged_text,
            reply_text=llm_res.text,
            segments=delay_plan.segments,
            segment_gaps_sec=delay_plan.segment_gaps_sec,
            wait_sec=delay_plan.effective_wait_sec,
            delay_plan=delay_plan.to_dict(),
            dry_run=use_dry,
        )
        return {"status": "queued", "job_id": job.job_id, "ready_at": job.ready_at}

    def _enqueue_job(
        self,
        *,
        chat_id: str,
        chat_title: str,
        is_group: bool,
        incoming_text: str,
        reply_text: str,
        segments: list[str],
        segment_gaps_sec: list[float],
        wait_sec: float,
        delay_plan: dict[str, Any],
        draft_id: int | None = None,
        dry_run: bool = False,
        bypass_rate_limit: bool = False,
    ) -> SendJob:
        now = time.time()
        job = SendJob(
            job_id=next(self._job_seq),
            chat_id=chat_id,
            chat_title=chat_title,
            is_group=is_group,
            incoming_text=incoming_text,
            reply_text=reply_text,
            segments=segments or [reply_text],
            segment_gaps_sec=segment_gaps_sec,
            ready_at=now + max(0.0, wait_sec),
            delay_plan=delay_plan,
            draft_id=draft_id,
            dry_run=dry_run,
            bypass_rate_limit=bypass_rate_limit,
            created_at=now,
        )
        with self._outbox_cond:
            self._outbox.append(job)
            self._outbox_cond.notify()
        self.store.log(
            "info",
            "queue",
            f"任务 #{job.job_id} 已入队（预计等待 {wait_sec:.1f}s，分段={len(job.segments)}，{'Dry-Run' if dry_run else '真实发送'}）",
            chat_id=chat_id,
            chat_title=chat_title,
            meta={"job_id": job.job_id, "delay_plan": delay_plan},
        )
        return job

    # ---- Draft Approval Actions ----

    def approve_draft(
        self,
        draft_id: int,
        *,
        edited_reply: str | None = None,
        send_immediately: bool = False,
        dry_run_override: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self.config.paused:
                raise ValueError("系统当前处于紧急暂停状态，请先恢复运行后再批准发送")
            draft = self.store.get_draft(draft_id)
            if not draft:
                raise KeyError(f"草稿 #{draft_id} 不存在")
            if draft["status"] != "pending":
                raise ValueError(f"草稿 #{draft_id} 当前状态为 {draft['status']}，不可重复批准")

            final_reply = (edited_reply if edited_reply is not None else draft["reply_text"]).strip()
            if not final_reply:
                raise ValueError("回复内容不能为空")

            updated = self.store.update_draft(draft_id, status="approved", reply_text=final_reply)

        segments, seg_gaps = self.delay_engine.split_reply(final_reply)
        wait_sec = 0.5 if send_immediately else float(draft["delay_plan"].get("effective_wait_sec", 2.0))
        use_dry = (
            dry_run_override
            if dry_run_override is not None
            else (self.config.mode == "dry_run" or str(draft["chat_id"]).startswith("sim::"))
        )
        job = self._enqueue_job(
            chat_id=draft["chat_id"],
            chat_title=draft["chat_title"],
            is_group=bool(draft["is_group"]),
            incoming_text=draft["incoming_text"],
            reply_text=final_reply,
            segments=segments,
            segment_gaps_sec=seg_gaps,
            wait_sec=wait_sec,
            delay_plan=draft["delay_plan"],
            draft_id=draft_id,
            dry_run=use_dry,
            bypass_rate_limit=True,  # Human explicitly approved sending this draft
        )
        return {"draft": updated, "job_id": job.job_id, "dry_run": use_dry}

    def reject_draft(self, draft_id: int) -> dict[str, Any]:
        with self._lock:
            draft = self.store.get_draft(draft_id)
            if not draft:
                raise KeyError(f"草稿 #{draft_id} 不存在")
            if draft["status"] != "pending":
                raise ValueError(f"草稿 #{draft_id} 当前状态为 {draft['status']}，仅待审草稿可忽略/拒绝")
            updated = self.store.update_draft(draft_id, status="rejected")
        self.store.log(
            "info",
            "draft",
            f"已忽略/拒绝草稿 #{draft_id}",
            chat_id=draft["chat_id"],
            chat_title=draft["chat_title"],
        )
        return updated  # type: ignore[return-value]

    # ---- Background Loops ----

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                events = self.listener.poll()
                for ev in events:
                    self.ingest_message(ev)
            except Exception as exc:
                self.store.log("error", "listener", f"轮询消息异常: {exc}")
            self._stop_event.wait(timeout=self.config.listener.poll_interval_sec)

    def _sender_loop(self) -> None:
        while not self._stop_event.is_set():
            job: SendJob | None = None
            with self._outbox_cond:
                while not self._outbox and not self._stop_event.is_set():
                    self._outbox_cond.wait(timeout=1.0)
                if self._stop_event.is_set():
                    break
                if self._outbox:
                    # Pick earliest ready_at job while maintaining strict serialization
                    earliest_idx = min(range(len(self._outbox)), key=lambda i: self._outbox[i].ready_at)
                    earliest = self._outbox[earliest_idx]
                    target_time = max(earliest.ready_at, self._next_global_slot_at)
                    now = time.time()
                    if target_time > now:
                        self._outbox_cond.wait(timeout=min(1.0, target_time - now))
                        continue
                    del self._outbox[earliest_idx]
                    job = earliest

            if job is None:
                continue

            self._execute_job(job)

    def _execute_job(self, job: SendJob) -> None:
        # Emergency pause MUST unconditionally stop ALL sends (including already-approved drafts waiting in outbox)
        if self.config.paused:
            if job.draft_id is not None:
                self.store.update_draft(
                    job.draft_id,
                    status="pending",
                    reason="系统已紧急暂停，已取消本次发送并退回待审箱",
                )
            self.store.log(
                "warning",
                "queue",
                f"任务 #{job.job_id} 因系统暂停已拦截取消",
                chat_id=job.chat_id,
                chat_title=job.chat_title,
            )
            return

        # Secondary check right before desktop interaction (guards against mid-wait human takeover!)
        if job.bypass_rate_limit:
            # Even for human-approved drafts, abort if a new human-takeover/mute fired AFTER approval
            active_mute = self.store.get_active_mute(job.chat_id)
            if active_mute and float(active_mute.get("updated_at") or 0.0) > job.created_at:
                if job.draft_id is not None:
                    self.store.update_draft(
                        job.draft_id,
                        status="pending",
                        reason=f"批准后触发会话避让（{active_mute['reason']}），已自动取消并退回待审箱",
                    )
                self.store.log(
                    "warning",
                    "breaker",
                    f"发送前检测到批准后新增人工接管/静音，已取消任务 #{job.job_id}",
                    chat_id=job.chat_id,
                    chat_title=job.chat_title,
                )
                return
        else:
            decision = self.rate_limiter.check_allowed(
                job.chat_id,
                job.chat_title,
                incoming_text=job.incoming_text,
                reply_text=job.reply_text,
                is_dry_run=job.dry_run,
            )
            if not decision.allowed:
                if decision.triggered_pause and not job.dry_run:
                    self.set_paused(True, reason=decision.reason)
                self.store.log(
                    "warning",
                    "rate_limit",
                    f"发送前二次复检拦截任务 #{job.job_id}：{decision.reason}",
                    chat_id=job.chat_id,
                    chat_title=job.chat_title,
                )
                return

        # Pre-register bot echo hashes BEFORE desktop send starts to close the multi-segment polling race window!
        preregistered_echo: list[tuple[int, str]] = []
        if not job.dry_run:
            preregistered_echo = self.store.preregister_bot_echo(
                job.chat_id, job.reply_text, segments=job.segments
            )

        self._currently_sending = {
            "job_id": job.job_id,
            "chat_id": job.chat_id,
            "chat_title": job.chat_title,
            "dry_run": job.dry_run,
            "started_at": time.time(),
        }
        try:
            sender = self.dry_sender if job.dry_run else self.real_sender
            res = sender.send(job.chat_title, job.segments, job.segment_gaps_sec)
        finally:
            self._currently_sending = None

        # Reconcile pre-registered echo hashes based on exact send outcome (preserving hashes for partially sent segments!)
        if preregistered_echo:
            if res.ok:
                self.store.refresh_bot_echo_ids([rid for rid, _ in preregistered_echo])
            elif res.segments_sent <= 0:
                self.store.remove_bot_echo_ids([rid for rid, _ in preregistered_echo])
                preregistered_echo = []
            else:
                sent_hashes = {
                    text_fingerprint(job.chat_id, seg)
                    for seg in job.segments[: res.segments_sent]
                    if seg and seg.strip()
                }
                remove_ids = [rid for rid, eh in preregistered_echo if eh not in sent_hashes]
                keep_ids = [rid for rid, eh in preregistered_echo if eh in sent_hashes]
                if remove_ids:
                    self.store.remove_bot_echo_ids(remove_ids)
                if keep_ids:
                    self.store.refresh_bot_echo_ids(keep_ids)

        effective_dry_run = bool(job.dry_run or res.dry_run)
        if not effective_dry_run:
            self._invalidate_probe_cache()

        outcome = self.rate_limiter.record_send_outcome(
            job.chat_id,
            job.chat_title,
            job.reply_text,
            ok=res.ok,
            dry_run=effective_dry_run,
            segments=job.segments,
            record_echo=not bool(preregistered_echo),
        )

        if res.ok:
            if job.draft_id is not None:
                self.store.update_draft(job.draft_id, status="sent")
            self.store.append_turn(job.chat_id, "assistant", job.reply_text, sender="我")
            gap = self.delay_engine.sample_global_gap()
            self._last_global_send_done = time.time()
            self._next_global_slot_at = self._last_global_send_done + gap
            extra = (
                f"；触发连续发送强休 {outcome['burst_rest_sec']}s"
                if outcome["burst_rest_sec"] > 0
                else f"；全局冷却 {gap:.1f}s"
            )
            self.store.log(
                "info",
                "sender",
                f"任务 #{job.job_id} 发送成功：{res.detail}{extra}",
                chat_id=job.chat_id,
                chat_title=job.chat_title,
                meta={"verified_title": res.verified_title, "dry_run": effective_dry_run},
            )
        else:
            if job.draft_id is not None:
                self.store.update_draft(
                    job.draft_id,
                    status="pending",
                    reason=f"上次发送失败（{res.detail[:60]}），已退回待审可重试",
                )
            self.store.log(
                "error",
                "sender",
                f"任务 #{job.job_id} 发送失败（连败 {outcome['consecutive_failures']} 次）：{res.detail}",
                chat_id=job.chat_id,
                chat_title=job.chat_title,
            )
            if outcome["tripped_pause"] and not job.dry_run:
                self.set_paused(
                    True,
                    reason=f"桌面发送连续失败 {outcome['consecutive_failures']} 次，防串台熔断已自动暂停",
                )

    # ---- Telemetry Snapshot for Web Console ----

    def _cached_listener_health(self, now: float, *, force: bool = False) -> dict[str, Any]:
        with self._probe_cache_lock:
            if (
                not force
                and self._listener_health_cache is not None
                and (now - self._listener_health_ts) < self._probe_cache_ttl_sec
            ):
                return self._listener_health_cache
        val = self.listener.health()
        with self._probe_cache_lock:
            self._listener_health_cache = val
            self._listener_health_ts = now
        return val

    def _cached_sender_probe(self, now: float, *, force: bool = False) -> dict[str, Any]:
        with self._probe_cache_lock:
            if (
                not force
                and self._sender_probe_cache is not None
                and (now - self._sender_probe_ts) < self._probe_cache_ttl_sec
            ):
                return self._sender_probe_cache
        val = self.real_sender.probe()
        with self._probe_cache_lock:
            self._sender_probe_cache = val
            self._sender_probe_ts = now
        return val

    def status_snapshot(self, *, force_probe: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            debouncing = [
                {
                    "chat_id": cid,
                    "chat_title": msgs[-1].chat_title if msgs else cid,
                    "buffered_count": len(msgs),
                    "remaining_sec": max(0.0, round(self._flush_at.get(cid, now) - now, 1)),
                    "preview": " / ".join(m.text[:30] for m in msgs[-3:]),
                }
                for cid, msgs in self._buf.items()
                if msgs
            ]

        with self._outbox_cond:
            queued = [
                {
                    "job_id": j.job_id,
                    "chat_id": j.chat_id,
                    "chat_title": j.chat_title,
                    "reply_preview": j.reply_text[:100],
                    "segments": len(j.segments),
                    "dry_run": j.dry_run,
                    "wait_remaining_sec": max(
                        0.0, round(max(j.ready_at, self._next_global_slot_at) - now, 1)
                    ),
                    "delay_plan": j.delay_plan,
                }
                for j in self._outbox
            ]

        llm_cfg = self.config.llm
        if llm_cfg.provider == "ollama_local":
            llm_model = llm_cfg.ollama_local.model
        elif llm_cfg.provider == "openai_compat":
            llm_model = llm_cfg.openai_compat.model
        elif llm_cfg.provider == "dify":
            llm_model = "dify-app"
        elif llm_cfg.provider == "mock_echo":
            llm_model = "mock-sandbox-v1"
        else:
            llm_model = (
                getattr(self.llm, "model", None)
                or getattr(getattr(self.llm, "cfg", None), "model", None)
                or llm_cfg.provider
            )

        return {
            "platform": sys.platform,
            "platform_label": "macOS" if sys.platform == "darwin" else ("Windows" if sys.platform == "win32" else sys.platform),
            "uptime_sec": int(now - self._started_at),
            "mode": self.config.mode,
            "paused": self.config.paused,
            "active_hours_ok": self.delay_engine.is_within_active_hours(),
            "listener": self._cached_listener_health(now, force=force_probe),
            "sender": self._cached_sender_probe(now, force=force_probe),
            "llm_provider": llm_cfg.provider,
            "llm_model": llm_model,
            "rate_limit": self.rate_limiter.snapshot(now=now),
            "debouncing": debouncing,
            "outbox": queued,
            "currently_sending": self._currently_sending,
            "pending_drafts_count": len(self.store.list_drafts(status="pending", limit=200)),
            "recent_sent": self.store.recent_sent_events(limit=15),
        }

    def preview_reply(self, text: str, chat_title: str = "试聊好友") -> dict[str, Any]:
        """Run a one-shot safe preview reply using the active LLM without touching WeChat or drafts."""
        reply = self.llm.generate(
            chat_id="preview::sandbox",
            chat_title=chat_title,
            incoming_text=text.strip(),
            history=[],
            system_prompt=self.config.llm.system_prompt,
            max_reply_chars=self.config.llm.max_reply_chars,
        )
        return {
            "ok": True,
            "reply": reply.text,
            "elapsed_sec": round(reply.elapsed_sec, 2),
            "provider": reply.provider,
            "model": reply.model,
        }
