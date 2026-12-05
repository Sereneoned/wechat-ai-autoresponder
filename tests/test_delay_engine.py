"""Unit tests for the 4-stage human-like DelayEngine."""

from __future__ import annotations

import datetime as dt
import random

from app.config import DelayConfig
from app.delay_engine import DelayEngine


def test_debounce_respects_total_cap():
    cfg = DelayConfig(debounce_min_sec=4.0, debounce_max_sec=9.0, debounce_max_total_sec=18.0)
    eng = DelayEngine(cfg, rng=random.Random(42))

    w0 = eng.next_debounce_wait(0.0)
    assert 4.0 <= w0 <= 9.0

    w_near_cap = eng.next_debounce_wait(16.5)
    assert w_near_cap <= 1.5

    w_over_cap = eng.next_debounce_wait(18.5)
    assert w_over_cap <= 0.1


def test_delay_subtracts_llm_elapsed_and_scales_with_length():
    cfg = DelayConfig(active_hours_enabled=False)
    eng_short = DelayEngine(cfg, rng=random.Random(7))
    eng_long = DelayEngine(cfg, rng=random.Random(7))

    p_short = eng_short.plan_reply_delay("在吗", "在的，什么事？", llm_elapsed_sec=0.0)
    p_long = eng_long.plan_reply_delay(
        "请问你们这个方案怎么部署，需要什么配置，大概多久能用上？" * 4,
        "这套方案是基于本地只读监听加桌面安全发送的，需要一台常驻 Windows 电脑，配置好白名单和接口密钥大概十分钟就能跑通，建议先用草稿模式试用两天再切全自动。" * 2,
        llm_elapsed_sec=0.0,
    )
    assert p_long.read_sec > p_short.read_sec
    assert p_long.type_sec > p_short.type_sec
    assert p_long.effective_wait_sec > p_short.effective_wait_sec

    eng_llm = DelayEngine(cfg, rng=random.Random(7))
    p_fast_subtracted = eng_llm.plan_reply_delay("在吗", "在的，什么事？", llm_elapsed_sec=50.0)
    assert p_fast_subtracted.effective_wait_sec == 0.8


def test_long_reply_splits_into_at_most_two_segments():
    cfg = DelayConfig(split_threshold_chars=60, split_gap_min_sec=1.5, split_gap_max_sec=3.0)
    eng = DelayEngine(cfg, rng=random.Random(123))

    short_segs, short_gaps = eng.split_reply("好的没问题。")
    assert short_segs == ["好的没问题。"]
    assert short_gaps == []

    long_text = (
        "第一段先把你的核心需求拆解一下，主要是本地只读读取加桌面安全发送。\n"
        "第二段关于风控方面，我们内置了四级频控、防抖合并和发送前窗口标题强校验。"
    )
    segs, gaps = eng.split_reply(long_text)
    assert len(segs) == 2
    assert len(gaps) == 1
    assert 1.5 <= gaps[0] <= 3.0


def test_active_hours_normal_and_cross_midnight():
    eng_day = DelayEngine(DelayConfig(active_hours_enabled=True, active_start_hour=8, active_end_hour=23))
    assert eng_day.is_within_active_hours(dt.datetime(2026, 12, 4, 8, 0)) is True
    assert eng_day.is_within_active_hours(dt.datetime(2026, 12, 4, 12, 0)) is True
    assert eng_day.is_within_active_hours(dt.datetime(2026, 12, 4, 22, 59)) is True
    # Half-open [8, 23): 23:00-07:59 is quiet
    assert eng_day.is_within_active_hours(dt.datetime(2026, 12, 4, 23, 0)) is False
    assert eng_day.is_within_active_hours(dt.datetime(2026, 12, 4, 3, 0)) is False

    eng_night = DelayEngine(DelayConfig(active_hours_enabled=True, active_start_hour=22, active_end_hour=6))
    assert eng_night.is_within_active_hours(dt.datetime(2026, 12, 4, 22, 0)) is True
    assert eng_night.is_within_active_hours(dt.datetime(2026, 12, 4, 23, 30)) is True
    assert eng_night.is_within_active_hours(dt.datetime(2026, 12, 4, 5, 59)) is True
    assert eng_night.is_within_active_hours(dt.datetime(2026, 12, 4, 6, 0)) is False
    assert eng_night.is_within_active_hours(dt.datetime(2026, 12, 4, 15, 0)) is False
