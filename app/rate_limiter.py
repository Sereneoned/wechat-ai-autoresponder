"""4-tier sliding-window rate limiter + 4 safety circuit breakers backed by SQLite."""

from __future__ import annotations

import random
import threading
import time
from collections import defaultdict, deque
from typing import Any

from app.config import RateLimitConfig
from app.models import RateLimitDecision
from app.storage import StateStore


class RateLimiter:
    def __init__(
        self,
        cfg: RateLimitConfig,
        store: StateStore,
        rng: random.Random | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.rng = rng or random.Random()
        self._lock = threading.RLock()

        # In-memory short-horizon guard state (strictly dual-bucket isolated: live vs dry-run)
        self._incoming_rounds: dict[str, deque[float]] = defaultdict(deque)
        self._consecutive_failures = 0
        self._burst_counter = 0
        self._global_rest_until = 0.0

        self._dry_incoming_rounds: dict[str, deque[float]] = defaultdict(deque)
        self._dry_consecutive_failures = 0
        self._dry_burst_counter = 0
        self._dry_global_rest_until = 0.0

    def update_config(self, cfg: RateLimitConfig) -> None:
        with self._lock:
            self.cfg = cfg

    # ---- Breaker 4: Sensitive Keyword Guard ----

    def match_sensitive_keywords(self, text: str) -> list[str]:
        t = (text or "").lower()
        hits = [kw for kw in self.cfg.sensitive_keywords if kw and kw.lower() in t]
        return hits

    # ---- Breaker 1: Human Takeover Detection ----

    def trigger_human_takeover(
        self, chat_id: str, chat_title: str, *, now: float | None = None
    ) -> float:
        until = self.store.set_mute(
            chat_id,
            chat_title,
            reason="检测到主人手动发消息（人工接管静音）",
            duration_sec=float(self.cfg.human_takeover_mute_sec),
            now=now,
        )
        return until

    # ---- Breaker 2: Ping-Pong Bot Loop Detection ----

    def record_incoming_and_check_pingpong(
        self,
        chat_id: str,
        chat_title: str,
        *,
        now: float | None = None,
        is_dry_run: bool = False,
    ) -> bool:
        """Returns True if ping-pong bot loop circuit breaker trips."""
        t = now if now is not None else time.time()
        with self._lock:
            rounds_map = self._dry_incoming_rounds if is_dry_run else self._incoming_rounds
            q = rounds_map[chat_id]
            q.append(t)
            window = float(self.cfg.pingpong_window_sec)
            while q and (t - q[0]) > window:
                q.popleft()

            recent_bot_sent = self.store.count_sent_since(
                t - window,
                chat_id=chat_id,
                include_dry_run=is_dry_run,
                dry_run_only=is_dry_run,
            )
            # Only trip when BOTH sides exchanged >= pingpong_max_rounds inside the window
            if len(q) >= self.cfg.pingpong_max_rounds and recent_bot_sent >= self.cfg.pingpong_max_rounds:
                self.store.set_mute(
                    chat_id,
                    chat_title,
                    reason=f"疑似机器人互轰熔断（{int(window)}s 内高频互回 ≥ {self.cfg.pingpong_max_rounds} 轮）",
                    duration_sec=float(self.cfg.pingpong_mute_sec),
                    now=t,
                )
                q.clear()
                return True
            return False

    # ---- Core 4-Tier Sliding Window Evaluation ----

    def check_allowed(
        self,
        chat_id: str,
        chat_title: str,
        *,
        incoming_text: str = "",
        reply_text: str = "",
        now: float | None = None,
        count_dry_run: bool | None = None,
        is_dry_run: bool = False,
    ) -> RateLimitDecision:
        t = now if now is not None else time.time()
        dry_only = bool(is_dry_run)
        inc_dry = True if dry_only else (False if count_dry_run is None else bool(count_dry_run))
        with self._lock:
            # Check active chat mute first (human takeover / ping-pong / chat limit)
            mute = self.store.get_active_mute(chat_id, now=t)
            if mute:
                rem = max(1.0, mute["muted_until"] - t)
                return RateLimitDecision(
                    allowed=False,
                    reason=f"会话静音中：{mute['reason']}（剩余 {int(rem)} 秒）",
                    rule="chat_muted",
                    retry_after_sec=rem,
                )

            # Check global burst rest cooldown (isolated per live vs dry-run bucket)
            rest_until = self._dry_global_rest_until if dry_only else self._global_rest_until
            if t < rest_until:
                rem = max(1.0, rest_until - t)
                return RateLimitDecision(
                    allowed=False,
                    reason=f"{'演练' if dry_only else '全局'}连续发送强制休息中（剩余 {int(rem)} 秒）",
                    rule="burst_rest",
                    retry_after_sec=rem,
                )

            # L4: Global daily hard cap -> trigger global pause only for live sends!
            day_ago = t - 86400.0
            global_day = self.store.count_sent_since(
                day_ago, include_dry_run=inc_dry, dry_run_only=dry_only
            )
            if global_day >= self.cfg.global_daily_max:
                return RateLimitDecision(
                    allowed=False,
                    reason=(
                        f"触达 L4 演练每日上限 ({global_day}/{self.cfg.global_daily_max})（演练桶独立计数，不影响真实额度）"
                        if dry_only
                        else f"触达 L4 每日发送硬封顶 ({global_day}/{self.cfg.global_daily_max})，已触发全局熔断暂停"
                    ),
                    rule="L4_global_daily_cap",
                    triggered_pause=not dry_only,
                )

            # L3: Global 1-hour & 1-minute sliding windows
            global_hour = self.store.count_sent_since(
                t - 3600.0, include_dry_run=inc_dry, dry_run_only=dry_only
            )
            if global_hour >= self.cfg.global_1hour_max:
                return RateLimitDecision(
                    allowed=False,
                    reason=f"触达 L3 {'演练' if dry_only else '全局'}每小时上限 ({global_hour}/{self.cfg.global_1hour_max})",
                    rule="L3_global_1hour",
                    retry_after_sec=120.0,
                )

            global_min = self.store.count_sent_since(
                t - 60.0, include_dry_run=inc_dry, dry_run_only=dry_only
            )
            if global_min >= self.cfg.global_1min_max:
                return RateLimitDecision(
                    allowed=False,
                    reason=f"触达 L3 {'演练' if dry_only else '全局'}每分钟速率上限 ({global_min}/{self.cfg.global_1min_max})",
                    rule="L3_global_1min",
                    retry_after_sec=30.0,
                )

            # L1: Per-chat minimum cooldown
            last_chat_sent = self.store.last_sent_at(
                chat_id=chat_id, include_dry_run=inc_dry, dry_run_only=dry_only
            )
            if last_chat_sent is not None and (t - last_chat_sent) < self.cfg.per_chat_cooldown_sec:
                rem = self.cfg.per_chat_cooldown_sec - (t - last_chat_sent)
                return RateLimitDecision(
                    allowed=False,
                    reason=f"触达 L1 单聊冷却间隔（需再等 {int(rem) + 1} 秒）",
                    rule="L1_chat_cooldown",
                    retry_after_sec=rem,
                )

            # L2: Per-chat 10-minute & daily caps (auto-mute chat when exceeded)
            chat_10m = self.store.count_sent_since(
                t - 600.0, chat_id=chat_id, include_dry_run=inc_dry, dry_run_only=dry_only
            )
            if chat_10m >= self.cfg.per_chat_10min_max:
                mute_sec = min(1800, self.cfg.human_takeover_mute_sec)
                self.store.set_mute(
                    chat_id,
                    chat_title,
                    reason=f"触发 L2 单聊 10 分钟上限 ({chat_10m}/{self.cfg.per_chat_10min_max})",
                    duration_sec=float(mute_sec),
                    now=t,
                )
                return RateLimitDecision(
                    allowed=False,
                    reason=f"触发 L2 单聊 10 分钟上限 ({chat_10m}/{self.cfg.per_chat_10min_max})，已自动静音该会话",
                    rule="L2_chat_10min",
                    retry_after_sec=float(mute_sec),
                    triggered_mute_sec=mute_sec,
                )

            chat_day = self.store.count_sent_since(
                day_ago, chat_id=chat_id, include_dry_run=inc_dry, dry_run_only=dry_only
            )
            if chat_day >= self.cfg.per_chat_daily_max:
                self.store.set_mute(
                    chat_id,
                    chat_title,
                    reason=f"触发 L2 单聊单日上限 ({chat_day}/{self.cfg.per_chat_daily_max})",
                    duration_sec=3600.0,
                    now=t,
                )
                return RateLimitDecision(
                    allowed=False,
                    reason=f"触发 L2 单聊单日上限 ({chat_day}/{self.cfg.per_chat_daily_max})，已静音转人工",
                    rule="L2_chat_daily",
                    retry_after_sec=3600.0,
                    triggered_mute_sec=3600,
                )

            # Breaker 4: Sensitive keywords force downgrade to human draft approval
            hits = self.match_sensitive_keywords(f"{incoming_text}\n{reply_text}")
            if hits:
                return RateLimitDecision(
                    allowed=True,
                    reason=f"命中敏感词 {hits}，已自动降级为人工草稿审批",
                    rule="sensitive_keyword_draft",
                    force_draft=True,
                )

            return RateLimitDecision(allowed=True, reason="通过所有频控与熔断校验", rule="ok")

    # ---- Post-Send Recording & Breaker 3 (Consecutive Failure Circuit Breaker) ----

    def record_send_outcome(
        self,
        chat_id: str,
        chat_title: str,
        reply_text: str,
        *,
        ok: bool,
        dry_run: bool = False,
        segments: list[str] | None = None,
        now: float | None = None,
        record_echo: bool = True,
    ) -> dict[str, Any]:
        t = now if now is not None else time.time()
        with self._lock:
            if ok:
                self.store.record_sent(
                    chat_id,
                    chat_title,
                    reply_text,
                    dry_run=dry_run,
                    sent_at=t,
                    segments=segments,
                    record_echo=record_echo,
                )
                burst_rest_sec = 0.0
                if dry_run:
                    self._dry_consecutive_failures = 0
                    self._dry_burst_counter += 1
                    if (
                        self.cfg.burst_rest_after_count > 0
                        and self._dry_burst_counter >= self.cfg.burst_rest_after_count
                    ):
                        self._dry_burst_counter = 0
                        burst_rest_sec = self.rng.uniform(
                            self.cfg.burst_rest_min_sec, self.cfg.burst_rest_max_sec
                        )
                        self._dry_global_rest_until = t + burst_rest_sec
                else:
                    self._consecutive_failures = 0
                    self._burst_counter += 1
                    if (
                        self.cfg.burst_rest_after_count > 0
                        and self._burst_counter >= self.cfg.burst_rest_after_count
                    ):
                        self._burst_counter = 0
                        burst_rest_sec = self.rng.uniform(
                            self.cfg.burst_rest_min_sec, self.cfg.burst_rest_max_sec
                        )
                        self._global_rest_until = t + burst_rest_sec
                return {
                    "tripped_pause": False,
                    "consecutive_failures": 0 if not dry_run else self._dry_consecutive_failures,
                    "burst_rest_sec": round(burst_rest_sec, 1),
                }

            if dry_run:
                self._dry_consecutive_failures += 1
                return {
                    "tripped_pause": False,
                    "consecutive_failures": self._dry_consecutive_failures,
                    "burst_rest_sec": 0.0,
                }

            self._consecutive_failures += 1
            tripped = self._consecutive_failures >= self.cfg.max_consecutive_send_failures
            return {
                "tripped_pause": tripped,
                "consecutive_failures": self._consecutive_failures,
                "burst_rest_sec": 0.0,
            }

    def reset_failures(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._global_rest_until = 0.0
            self._dry_consecutive_failures = 0
            self._dry_global_rest_until = 0.0

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        t = now if now is not None else time.time()
        with self._lock:
            return {
                "global_1min": self.store.count_sent_since(t - 60.0, include_dry_run=False),
                "global_1min_max": self.cfg.global_1min_max,
                "global_1hour": self.store.count_sent_since(t - 3600.0, include_dry_run=False),
                "global_1hour_max": self.cfg.global_1hour_max,
                "global_daily": self.store.count_sent_since(t - 86400.0, include_dry_run=False),
                "global_daily_max": self.cfg.global_daily_max,
                "dry_run_daily": self.store.count_sent_since(t - 86400.0, dry_run_only=True),
                "burst_counter": self._burst_counter,
                "burst_rest_after_count": self.cfg.burst_rest_after_count,
                "global_rest_remaining_sec": max(0.0, round(self._global_rest_until - t, 1)),
                "consecutive_failures": self._consecutive_failures,
                "max_consecutive_send_failures": self.cfg.max_consecutive_send_failures,
                "active_mutes": self.store.list_active_mutes(now=t),
            }
