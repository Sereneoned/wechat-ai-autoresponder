"""Unit tests for the 4-tier sliding-window RateLimiter and all 4 circuit breakers."""

from __future__ import annotations

import random
from pathlib import Path

from app.config import RateLimitConfig
from app.rate_limiter import RateLimiter
from app.storage import StateStore


def test_four_tier_rate_limits_and_sqlite_persistence(tmp_path: Path):
    db = tmp_path / "state.db"
    store = StateStore(db)
    cfg = RateLimitConfig(
        per_chat_cooldown_sec=20,
        per_chat_10min_max=2,
        per_chat_daily_max=10,
        global_1min_max=3,
        global_1hour_max=5,
        global_daily_max=6,
        burst_rest_after_count=0,
    )
    rl = RateLimiter(cfg, store, rng=random.Random(1))
    t0 = 1_700_000_000.0

    # First send allowed
    assert rl.check_allowed("c1", "Alice", now=t0).allowed is True
    rl.record_send_outcome("c1", "Alice", "hi 1", ok=True, now=t0)

    # L1: Per-chat cooldown blocks within 20s
    d_l1 = rl.check_allowed("c1", "Alice", now=t0 + 10)
    assert d_l1.allowed is False
    assert d_l1.rule == "L1_chat_cooldown"

    # After 25s allowed again
    assert rl.check_allowed("c1", "Alice", now=t0 + 25).allowed is True
    rl.record_send_outcome("c1", "Alice", "hi 2", ok=True, now=t0 + 25)

    # L2: Per-chat 10min max (=2) triggers auto-mute
    d_l2 = rl.check_allowed("c1", "Alice", now=t0 + 60)
    assert d_l2.allowed is False
    assert d_l2.rule == "L2_chat_10min"
    assert store.get_active_mute("c1", now=t0 + 61) is not None

    # Verify SQLite persistence across restart!
    store.close()
    store2 = StateStore(db)
    rl2 = RateLimiter(cfg, store2, rng=random.Random(1))
    d_persisted = rl2.check_allowed("c1", "Alice", now=t0 + 65)
    assert d_persisted.allowed is False
    assert d_persisted.rule == "chat_muted"

    # L3 & L4 across other chats
    for idx in range(4):
        ts = t0 + 100 + idx * 70
        rl2.record_send_outcome(f"other_{idx}", f"User{idx}", f"reply {idx}", ok=True, now=ts)

    d_l4 = rl2.check_allowed("fresh_chat", "Fresh", now=t0 + 400)
    assert d_l4.allowed is False
    assert d_l4.rule == "L4_global_daily_cap"
    assert d_l4.triggered_pause is True
    store2.close()


def test_burst_rest_and_all_four_circuit_breakers(tmp_path: Path):
    store = StateStore(tmp_path / "breakers.db")
    cfg = RateLimitConfig(
        burst_rest_after_count=2,
        burst_rest_min_sec=120,
        burst_rest_max_sec=120,
        human_takeover_mute_sec=900,
        pingpong_window_sec=180,
        pingpong_max_rounds=3,
        pingpong_mute_sec=600,
        max_consecutive_send_failures=2,
        sensitive_keywords=["报价", "转账"],
    )
    rl = RateLimiter(cfg, store, rng=random.Random(9))
    t0 = 1_700_001_000.0

    # Breaker 4: Sensitive keyword forces draft approval
    d_sens = rl.check_allowed("c_sens", "Bob", incoming_text="给我个报价顺便发转账账号", now=t0)
    assert d_sens.allowed is True
    assert d_sens.force_draft is True
    assert d_sens.rule == "sensitive_keyword_draft"

    # Breaker 1: Human takeover mute
    rl.trigger_human_takeover("c_human", "Carol", now=t0)
    d_h = rl.check_allowed("c_human", "Carol", now=t0 + 10)
    assert d_h.allowed is False
    assert d_h.rule == "chat_muted"

    # Burst rest after 2 consecutive sends
    r1 = rl.record_send_outcome("b1", "B1", "m1", ok=True, now=t0)
    assert r1["burst_rest_sec"] == 0.0
    r2 = rl.record_send_outcome("b2", "B2", "m2", ok=True, now=t0 + 1)
    assert r2["burst_rest_sec"] == 120.0
    d_rest = rl.check_allowed("b3", "B3", now=t0 + 10)
    assert d_rest.allowed is False
    assert d_rest.rule == "burst_rest"

    # Breaker 2: Ping-Pong loop detection
    for i in range(3):
        store.record_sent("pp_chat", "BotPeer", f"auto {i}", sent_at=t0 + 500 + i * 5)
    assert rl.record_incoming_and_check_pingpong("pp_chat", "BotPeer", now=t0 + 501) is False
    assert rl.record_incoming_and_check_pingpong("pp_chat", "BotPeer", now=t0 + 506) is False
    assert rl.record_incoming_and_check_pingpong("pp_chat", "BotPeer", now=t0 + 511) is True
    assert store.get_active_mute("pp_chat", now=t0 + 512) is not None

    # Breaker 3: Consecutive send failure circuit breaker
    f1 = rl.record_send_outcome("x1", "X1", "r1", ok=False, now=t0 + 700)
    assert f1["tripped_pause"] is False
    f2 = rl.record_send_outcome("x1", "X1", "r2", ok=False, now=t0 + 705)
    assert f2["tripped_pause"] is True
    store.close()


def test_dry_run_and_live_dual_bucket_isolation(tmp_path: Path):
    store = StateStore(tmp_path / "dual_bucket.db")
    cfg = RateLimitConfig(
        per_chat_cooldown_sec=20,
        per_chat_10min_max=10,
        per_chat_daily_max=10,
        global_1min_max=10,
        global_1hour_max=10,
        global_daily_max=3,
        burst_rest_after_count=2,
        burst_rest_min_sec=120,
        burst_rest_max_sec=120,
        max_consecutive_send_failures=2,
    )
    rl = RateLimiter(cfg, store, rng=random.Random(3))
    t0 = 1_700_002_000.0

    # 1. Record 1 real live failure -> consecutive_failures == 1
    rl.record_send_outcome("live_c", "Live", "fail", ok=False, dry_run=False, now=t0)
    assert rl.snapshot(now=t0)["consecutive_failures"] == 1

    # 2. Dry-run sends trigger dry-run burst rest & dry-run daily cap (3/3) without polluting live!
    r_d1 = rl.record_send_outcome("sim::1", "Sim1", "d1", ok=True, dry_run=True, now=t0 + 1)
    assert r_d1["burst_rest_sec"] == 0.0
    r_d2 = rl.record_send_outcome("sim::2", "Sim2", "d2", ok=True, dry_run=True, now=t0 + 2)
    assert r_d2["burst_rest_sec"] == 120.0
    r_d3 = rl.record_send_outcome("sim::3", "Sim3", "d3", ok=True, dry_run=True, now=t0 + 3)
    assert r_d3["tripped_pause"] is False

    # Dry-run bucket is resting and hits daily cap (with triggered_pause=False!)
    d_dry_rest = rl.check_allowed("sim::4", "Sim4", now=t0 + 10, is_dry_run=True)
    assert d_dry_rest.allowed is False
    assert d_dry_rest.rule == "burst_rest"
    d_dry_cap = rl.check_allowed("sim::4", "Sim4", now=t0 + 200, is_dry_run=True)
    assert d_dry_cap.allowed is False
    assert d_dry_cap.rule == "L4_global_daily_cap"
    assert d_dry_cap.triggered_pause is False

    # Live bucket MUST be completely unaffected: 0 live sends, 0 rest, and real failure count STILL 1!
    snap = rl.snapshot(now=t0 + 10)
    assert snap["global_daily"] == 0
    assert snap["global_1hour"] == 0
    assert snap["global_1min"] == 0
    assert snap["dry_run_daily"] == 3
    assert snap["burst_counter"] == 0
    assert snap["global_rest_remaining_sec"] == 0.0
    assert snap["consecutive_failures"] == 1

    d_live = rl.check_allowed("live_c", "Live", now=t0 + 10, is_dry_run=False)
    assert d_live.allowed is True

    # Dry-run failures also NEVER trip global pause
    rl.record_send_outcome("sim::f1", "SimF", "x", ok=False, dry_run=True, now=t0 + 20)
    f_dry = rl.record_send_outcome("sim::f2", "SimF", "x", ok=False, dry_run=True, now=t0 + 21)
    assert f_dry["tripped_pause"] is False
    store.close()
