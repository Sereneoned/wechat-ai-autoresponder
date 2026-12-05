"""Abstract message listener interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from app.models import IncomingMessage


class MessageListener(ABC):
    name: str = "base"

    @abstractmethod
    def initialize(self) -> None:
        """Prepare listener and record initial watermark so historical messages are never replayed."""

    @abstractmethod
    def poll(self) -> list[IncomingMessage]:
        """Return newly arrived messages since last poll in chronological order."""

    @abstractmethod
    def list_sessions(self, limit: int = 30, query: str = "") -> list[dict[str, Any]]:
        """List recent chats for whitelist selection in the Web console."""

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """Return listener health/connectivity summary."""

    def confirm_outgoing_messages(
        self,
        chat_id: str,
        expected_segments: list[str],
        *,
        after_ts: float,
        timeout_sec: float = 1.8,
    ) -> dict[str, Any] | None:
        """Optionally verify sent segments landed in WeChat DB and return matched local_ids (None if unsupported)."""
        return None
