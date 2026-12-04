"""Factory for LLM providers plus a local deterministic MockEchoProvider for sandbox testing."""

from __future__ import annotations

import time
from typing import Any

from app.config import LLMConfig
from app.llm.base import LLMProvider, LLMReply, trim_reply
from app.llm.dify import DifyProvider
from app.llm.ollama_local import OllamaLocalProvider
from app.llm.openai_compat import OpenAICompatProvider
from app.storage import StateStore


class MockEchoProvider(LLMProvider):
    """Zero-cost local provider for end-to-end pipeline rehearsal without an external API key."""

    name = "mock_echo"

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
        t0 = time.perf_counter()
        time.sleep(0.05)
        preview = incoming_text.replace("\n", " / ")
        reply = f"收到啦，关于「{preview[:80]}」我这边先记下来，稍后核对完马上给你具体回复~"
        return LLMReply(
            text=trim_reply(reply, max_reply_chars),
            elapsed_sec=time.perf_counter() - t0,
            provider=self.name,
            model="mock-sandbox-v1",
            raw_meta={"turns_used": len(history)},
        )

    def health_check(self) -> dict[str, Any]:
        return {
            "ok": True,
            "provider": self.name,
            "model": "mock-sandbox-v1",
            "detail": "本地沙盒模拟模型已就绪（无需外部 API Key，适合演练延迟与频控链路）",
        }


def build_llm_provider(cfg: LLMConfig, store: StateStore) -> LLMProvider:
    if cfg.provider == "ollama_local":
        return OllamaLocalProvider(cfg.ollama_local, timeout_sec=cfg.timeout_sec)
    if cfg.provider == "dify":
        return DifyProvider(cfg.dify, store=store, timeout_sec=cfg.timeout_sec)
    if cfg.provider == "mock_echo":
        return MockEchoProvider()
    return OpenAICompatProvider(cfg.openai_compat, timeout_sec=cfg.timeout_sec)
