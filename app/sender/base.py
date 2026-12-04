"""Abstract message sender interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from app.models import SendResult


class MessageSender(ABC):
    name: str = "base"

    @abstractmethod
    def send(
        self,
        chat_title: str,
        segments: list[str],
        segment_gaps_sec: list[float],
    ) -> SendResult:
        """Send one or more text segments to chat_title with strict title verification."""

    @abstractmethod
    def probe(self) -> dict[str, Any]:
        """Non-intrusively inspect target desktop environment health."""
