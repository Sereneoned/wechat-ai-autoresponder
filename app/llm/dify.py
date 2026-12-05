"""Dify Chat-Messages API provider with per-chat conversation_id persistence."""

from __future__ import annotations

import time
from typing import Any

import httpx

from app.config import DifyConfig
from app.llm.base import LLMProvider, LLMReply, sanitize_chat_title, trim_reply
from app.llm.ollama_local import is_local_url
from app.storage import StateStore


class DifyProvider(LLMProvider):
    name = "dify"

    def __init__(
        self,
        cfg: DifyConfig,
        store: StateStore,
        timeout_sec: float = 45.0,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.timeout_sec = timeout_sec

    def _endpoint(self, suffix: str) -> str:
        base = self.cfg.base_url.rstrip("/")
        if base.endswith(suffix):
            return base
        return f"{base}{suffix}"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.api_key}",
            "Content-Type": "application/json",
        }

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
        if not self.cfg.api_key:
            raise RuntimeError("Dify API Key 未配置")

        conv_key = f"dify_conv::{chat_id}"
        conversation_id = self.store.get_kv(conv_key, "") or ""
        payload: dict[str, Any] = {
            "inputs": {"chat_title": sanitize_chat_title(chat_title)},
            "query": incoming_text,
            "response_mode": "blocking",
            "conversation_id": conversation_id,
            "user": f"{self.cfg.user_prefix}{chat_id}",
        }

        t0 = time.perf_counter()
        url = self._endpoint("/chat-messages")
        with httpx.Client(timeout=self.timeout_sec, trust_env=not is_local_url(url)) as client:
            resp = client.post(url, headers=self._headers(), json=payload)
            if resp.status_code == 404 and conversation_id:
                # Stale conversation_id: retry fresh
                payload["conversation_id"] = ""
                resp = client.post(url, headers=self._headers(), json=payload)
            resp.raise_for_status()
            data = resp.json()
        elapsed = time.perf_counter() - t0

        new_conv = data.get("conversation_id")
        if new_conv:
            self.store.set_kv(conv_key, new_conv)

        answer = data.get("answer") or ""
        return LLMReply(
            text=trim_reply(answer, max_reply_chars),
            elapsed_sec=elapsed,
            provider=self.name,
            model="dify-app",
            raw_meta={"conversation_id": new_conv or ""},
        )

    def health_check(self) -> dict[str, Any]:
        if not self.cfg.api_key:
            return {
                "ok": False,
                "provider": self.name,
                "model": "dify-app",
                "detail": "未配置 Dify API Key",
            }
        url = self._endpoint("/parameters")
        try:
            with httpx.Client(timeout=min(10.0, self.timeout_sec), trust_env=not is_local_url(url)) as client:
                resp = client.get(url, headers=self._headers())
            if resp.status_code < 400:
                return {
                    "ok": True,
                    "provider": self.name,
                    "model": "dify-app",
                    "detail": f"Dify 应用连通正常 (HTTP {resp.status_code})",
                }
            return {
                "ok": False,
                "provider": self.name,
                "model": "dify-app",
                "detail": f"Dify 返回状态码 HTTP {resp.status_code}",
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider": self.name,
                "model": "dify-app",
                "detail": f"连接失败: {exc}",
            }
