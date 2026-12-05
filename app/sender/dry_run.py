"""Dry-Run sender: rehearses full segment timing without touching the desktop UI."""

from __future__ import annotations

import time
from typing import Any

from app.models import SendResult
from app.sender.base import ContinueCheck, MessageSender


class DryRunSender(MessageSender):
    name = "dry_run"

    def send(
        self,
        chat_title: str,
        segments: list[str],
        segment_gaps_sec: list[float],
        *,
        should_continue: ContinueCheck | None = None,
    ) -> SendResult:
        t0 = time.perf_counter()
        sent = 0
        seg_results: list[dict[str, Any]] = []
        for idx, seg in enumerate(segments):
            if not seg.strip():
                continue
            if should_continue is not None:
                ok_cont, reason = should_continue()
                if not ok_cont:
                    seg_results.append({"index": idx, "status": "cancelled", "detail": reason})
                    return SendResult(
                        ok=False,
                        status="failed",
                        cancelled=True,
                        detail=f"[Dry-Run 演练] 已中止后续段落（{reason}）",
                        verified_title=chat_title,
                        dry_run=True,
                        segments_sent=sent,
                        segment_results=seg_results,
                        elapsed_sec=round(time.perf_counter() - t0, 2),
                    )
            sent += 1
            seg_results.append({"index": idx, "status": "sent", "detail": "dry_run"})
            if idx < len(segment_gaps_sec) and segment_gaps_sec[idx] > 0:
                rem = min(segment_gaps_sec[idx], 0.25)
                deadline = time.perf_counter() + rem
                while time.perf_counter() < deadline:
                    if should_continue is not None:
                        ok_cont, reason = should_continue()
                        if not ok_cont:
                            return SendResult(
                                ok=False,
                                status="failed",
                                cancelled=True,
                                detail=f"[Dry-Run 演练] 段间等待被中止（{reason}），已停止后续段落",
                                verified_title=chat_title,
                                dry_run=True,
                                segments_sent=sent,
                                segment_results=seg_results,
                                elapsed_sec=round(time.perf_counter() - t0, 2),
                            )
                    time.sleep(min(0.03, max(0.0, deadline - time.perf_counter())))
        return SendResult(
            ok=True,
            status="sent",
            detail=f"[Dry-Run 演练] 已完整演练向「{chat_title}」分段发送 ({sent} 段)，未触发真实桌面操作",
            verified_title=chat_title,
            dry_run=True,
            segments_sent=sent,
            segment_results=seg_results,
            elapsed_sec=round(time.perf_counter() - t0, 2),
        )

    def probe(self) -> dict[str, Any]:
        return {
            "ok": True,
            "sender": self.name,
            "detail": "Dry-Run 模拟发送器已就绪（不会操作真实窗口与剪贴板）",
        }
