"""Base interface for LLM reply providers and universal safety/cleaning helpers."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

# Strip internal reasoning blocks emitted by thinking-capable models
# (Qwen3 / Qwen3.5 / Gemma4 / DeepSeek-R1 / etc.) so inner monologue never leaks into WeChat.
_CLOSED_THINK_RE = re.compile(
    r"(?:<think>.*?</think>|<\|think\|>.*?<\|/think\|>|<thought>.*?</thought>|<reasoning>.*?</reasoning>)",
    flags=re.IGNORECASE | re.DOTALL,
)
_UNCLOSED_THINK_RE = re.compile(
    r"(?:<think>|<\|think\|>|<thought>|<reasoning>).*$",
    flags=re.IGNORECASE | re.DOTALL,
)
_STRAY_THINK_TAG_RE = re.compile(
    r"</?(?:think|\|think\||thought|reasoning)>",
    flags=re.IGNORECASE,
)


@dataclass(slots=True)
class LLMReply:
    text: str
    elapsed_sec: float
    provider: str
    model: str = ""
    raw_meta: dict[str, Any] | None = None


class LLMProvider(ABC):
    name: str = "base"

    @abstractmethod
    def generate(
        self,
        *,
        chat_id: str,
        chat_title: str,
        incoming_text: str,
        history: list[dict[str, str]],
        system_prompt: str,
        max_reply_chars: int,
    ) -> LLMReply:
        """Generate a reply for the given chat context."""

    @abstractmethod
    def health_check(self) -> dict[str, Any]:
        """Verify provider configuration / connectivity."""


def strip_thinking_tags(text: str) -> str:
    """Remove model chain-of-thought tags (both closed and truncated unclosed blocks)."""
    cleaned = text or ""
    cleaned = _CLOSED_THINK_RE.sub("", cleaned)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    cleaned = _STRAY_THINK_TAG_RE.sub("", cleaned)
    # Collapse excessive leading/blank lines left behind after stripping think blocks
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def sanitize_chat_title(chat_title: str, max_len: int = 40) -> str:
    """Strip newlines/control chars and bound length so untrusted group names cannot inject system instructions."""
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", chat_title or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.replace("```", "").replace("「", "").replace("」", "")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip() + "…"
    return cleaned or "好友"


def trim_reply(text: str, max_chars: int) -> str:
    cleaned = strip_thinking_tags(text)
    if max_chars > 0 and len(cleaned) > max_chars:
        # Try to cut cleanly at sentence punctuation
        cut = cleaned[:max_chars]
        for sep in ("。", "！", "？", "\n", ".", "!", "?"):
            idx = cut.rfind(sep)
            if idx >= max_chars // 2:
                return cut[: idx + 1].strip()
        return cut.rstrip() + "…"
    return cleaned
