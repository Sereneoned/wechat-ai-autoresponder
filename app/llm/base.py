"""Base interface for LLM reply providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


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


def trim_reply(text: str, max_chars: int) -> str:
    cleaned = (text or "").strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        # Try to cut cleanly at sentence punctuation
        cut = cleaned[:max_chars]
        for sep in ("。", "！", "？", "\n", ".", "!", "?"):
            idx = cut.rfind(sep)
            if idx >= max_chars // 2:
                return cut[: idx + 1].strip()
        return cut.rstrip() + "…"
    return cleaned
