"""Abstract message sender interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from app.models import SendResult

ContinueCheck = Callable[[], tuple[bool, str]]


class MessageSender(ABC):
    name: str = "base"

    @abstractmethod
    def send(
        self,
        chat_title: str,
        segments: list[str],
        segment_gaps_sec: list[float],
        *,
        should_continue: ContinueCheck | None = None,
    ) -> SendResult:
        """Send one or more text segments to chat_title with strict title verification."""

    @abstractmethod
    def probe(self) -> dict[str, Any]:
        """Non-intrusively inspect target desktop environment health."""
