"""Core domain data models for the WeChat AI Auto-Responder."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(slots=True)
class IncomingMessage:
    chat_id: str
    chat_title: str
    sender: str
    text: str
    timestamp: float
    local_id: int = 0
    is_group: bool = False
    is_self: bool = False
    msg_type: str = "text"
    source: str = "local_db"  # "local_db" | "uia" | "simulator"


@dataclass(slots=True)
class DelayBreakdown:
    read_sec: float
    think_sec: float
    type_sec: float
    llm_elapsed_sec: float
    effective_wait_sec: float
    segments: list[str] = field(default_factory=list)
    segment_gaps_sec: list[float] = field(default_factory=list)
    active_hours_ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "read_sec": round(self.read_sec, 2),
            "think_sec": round(self.think_sec, 2),
            "type_sec": round(self.type_sec, 2),
            "llm_elapsed_sec": round(self.llm_elapsed_sec, 2),
            "effective_wait_sec": round(self.effective_wait_sec, 2),
            "segment_count": len(self.segments),
            "segment_gaps_sec": [round(x, 2) for x in self.segment_gaps_sec],
            "active_hours_ok": self.active_hours_ok,
        }


@dataclass(slots=True)
class RateLimitDecision:
    allowed: bool
    reason: str
    rule: str = "ok"
    retry_after_sec: float = 0.0
    force_draft: bool = False
    triggered_pause: bool = False
    triggered_mute_sec: int = 0


@dataclass(slots=True)
class DraftRecord:
    id: int
    chat_id: str
    chat_title: str
    is_group: bool
    incoming_text: str
    reply_text: str
    reason: str
    status: Literal["pending", "approved", "rejected", "sent", "unknown"]
    delay_plan: dict[str, Any]
    created_at: float
    updated_at: float


@dataclass(slots=True)
class SendJob:
    job_id: int
    chat_id: str
    chat_title: str
    is_group: bool
    incoming_text: str
    reply_text: str
    segments: list[str]
    segment_gaps_sec: list[float]
    ready_at: float
    delay_plan: dict[str, Any]
    draft_id: int | None = None
    dry_run: bool = False
    bypass_rate_limit: bool = False
    created_at: float = 0.0


@dataclass(slots=True)
class SendResult:
    ok: bool
    detail: str
    verified_title: str = ""
    dry_run: bool = False
    segments_sent: int = 0
    elapsed_sec: float = 0.0
    status: Literal["sent", "failed", "unknown", ""] = ""
    segment_results: list[dict[str, Any]] = field(default_factory=list)
    clipboard_warning: str = ""
    cancelled: bool = False

    def __post_init__(self) -> None:
        if not self.status:
            self.status = "sent" if self.ok else "failed"
