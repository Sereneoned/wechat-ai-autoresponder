"""4-stage human-like delay modeling: Debounce, Read+Think(LogNormal)+Type, Splitting, UI Micro-Jitter, Active Hours."""

from __future__ import annotations

import datetime as dt
import random
import re

from app.config import DelayConfig
from app.models import DelayBreakdown


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


class DelayEngine:
    def __init__(self, cfg: DelayConfig, rng: random.Random | None = None) -> None:
        self.cfg = cfg
        self.rng = rng or random.Random()

    def update_config(self, cfg: DelayConfig) -> None:
        self.cfg = cfg

    def next_debounce_wait(self, elapsed_since_first: float) -> float:
        """Compute randomized debounce window capped by debounce_max_total_sec."""
        remaining_cap = self.cfg.debounce_max_total_sec - elapsed_since_first
        if remaining_cap <= 0.1:
            return 0.05
        sample = self.rng.uniform(self.cfg.debounce_min_sec, self.cfg.debounce_max_sec)
        return min(sample, remaining_cap)

    def is_within_active_hours(self, now: dt.datetime | None = None) -> bool:
        if not self.cfg.active_hours_enabled:
            return True
        current = now or dt.datetime.now()
        hour = current.hour
        start = self.cfg.active_start_hour
        end = self.cfg.active_end_hour
        if start == end:
            return True
        if start < end:
            # Half-open [start, end): default 8..23 means 08:00-22:59 active, 23:00-07:59 quiet
            return start <= hour < end
        # Cross-midnight window (e.g., 22..6 -> 22:00-05:59 active)
        return hour >= start or hour < end

    def split_reply(self, reply_text: str) -> tuple[list[str], list[float]]:
        """Optionally split long replies into at most 2 natural segments with inter-segment jitter."""
        cleaned = (reply_text or "").strip()
        threshold = self.cfg.split_threshold_chars
        if not cleaned or threshold <= 0 or len(cleaned) <= threshold:
            return ([cleaned] if cleaned else []), []

        # Prefer paragraph split first
        paragraphs = [p.strip() for p in re.split(r"\n{1,}", cleaned) if p.strip()]
        if len(paragraphs) >= 2:
            mid = max(1, len(paragraphs) // 2)
            part1 = "\n".join(paragraphs[:mid]).strip()
            part2 = "\n".join(paragraphs[mid:]).strip()
            if part1 and part2:
                gap = self.rng.uniform(self.cfg.split_gap_min_sec, self.cfg.split_gap_max_sec)
                return [part1, part2], [gap]

        # Fall back to sentence punctuation near midpoint
        target = len(cleaned) // 2
        best_idx = -1
        best_dist = len(cleaned)
        for m in re.finditer(r"[。！？!?]", cleaned):
            pos = m.end()
            if pos < 20 or len(cleaned) - pos < 15:
                continue
            dist = abs(pos - target)
            if dist < best_dist:
                best_dist = dist
                best_idx = pos
        if best_idx > 0:
            part1 = cleaned[:best_idx].strip()
            part2 = cleaned[best_idx:].strip()
            if part1 and part2:
                gap = self.rng.uniform(self.cfg.split_gap_min_sec, self.cfg.split_gap_max_sec)
                return [part1, part2], [gap]

        return [cleaned], []

    def plan_reply_delay(
        self,
        incoming_text: str,
        reply_text: str,
        llm_elapsed_sec: float = 0.0,
        *,
        now: dt.datetime | None = None,
    ) -> DelayBreakdown:
        """Compute right-skewed human-like delay minus actual LLM inference duration."""
        in_len = len((incoming_text or "").strip())
        out_len = len((reply_text or "").strip())

        read_sec = min(in_len / self.cfg.read_chars_per_sec, self.cfg.read_max_sec)
        raw_think = self.rng.lognormvariate(
            self.cfg.think_lognorm_mu, self.cfg.think_lognorm_sigma
        )
        think_sec = _clamp(raw_think, self.cfg.think_min_sec, self.cfg.think_max_sec)

        cps = self.rng.uniform(self.cfg.type_cps_min, self.cfg.type_cps_max)
        type_sec = _clamp(out_len / max(cps, 0.5), self.cfg.type_min_sec, self.cfg.type_max_sec)

        total_target = read_sec + think_sec + type_sec
        effective_wait = max(0.8, total_target - max(0.0, llm_elapsed_sec))

        segments, seg_gaps = self.split_reply(reply_text)
        active_ok = self.is_within_active_hours(now=now)

        return DelayBreakdown(
            read_sec=read_sec,
            think_sec=think_sec,
            type_sec=type_sec,
            llm_elapsed_sec=max(0.0, llm_elapsed_sec),
            effective_wait_sec=effective_wait,
            segments=segments,
            segment_gaps_sec=seg_gaps,
            active_hours_ok=active_ok,
        )

    def sample_global_gap(self) -> float:
        return self.rng.uniform(self.cfg.global_gap_min_sec, self.cfg.global_gap_max_sec)

    def sample_ui_jitter(self) -> float:
        return self.rng.uniform(self.cfg.ui_step_min_sec, self.cfg.ui_step_max_sec)
