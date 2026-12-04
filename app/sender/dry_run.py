"""Dry-Run sender: rehearses full segment timing without touching the desktop UI."""

from __future__ import annotations

import time
from typing import Any

from app.models import SendResult
from app.sender.base import MessageSender


class DryRunSender(MessageSender):
    name = "dry_run"

    def send(
        self,
        chat_title: str,
        segments: list[str],
        segment_gaps_sec: list[float],
    ) -> SendResult:
        t0 = time.perf_counter()
        sent = 0
        for idx, seg in enumerate(segments):
            if not seg.strip():
                continue
            sent += 1
            if idx < len(segment_gaps_sec) and segment_gaps_sec[idx] > 0:
                time.sleep(min(segment_gaps_sec[idx], 0.25))
        return SendResult(
            ok=True,
            detail=f"[Dry-Run 演练] 已完整演练向「{chat_title}」分段发送 ({sent} 段)，未触发真实桌面操作",
            verified_title=chat_title,
            dry_run=True,
            segments_sent=sent,
            elapsed_sec=round(time.perf_counter() - t0, 2),
        )

    def probe(self) -> dict[str, Any]:
        return {
            "ok": True,
            "sender": self.name,
            "detail": "Dry-Run 模拟发送器已就绪（不会操作真实窗口与剪贴板）",
        }
