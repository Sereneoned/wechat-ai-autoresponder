"""Unit tests for OpenAI-compatible & Dify LLM providers and config secret masking."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from app.config import AppConfig, DifyConfig, OpenAICompatConfig, deep_merge_config
from app.llm.base import trim_reply
from app.llm.dify import DifyProvider
from app.llm.openai_compat import OpenAICompatProvider
from app.storage import StateStore


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
        return self._handler("POST", url, headers, json)

    def get(self, url: str, headers: dict[str, str]):
        return self._handler("GET", url, headers, None)


def test_openai_compat_provider_request_and_trimming(monkeypatch):
    captured: dict[str, Any] = {}

    def handler(method, url, headers, body):
        captured["url"] = url
        captured["auth"] = headers.get("Authorization")
        captured["body"] = body
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "你好呀！有什么可以帮到你？"}}], "usage": {"total_tokens": 25}},
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(httpx, "Client", lambda timeout=30.0: _FakeClient(handler))

    prov = OpenAICompatProvider(
        OpenAICompatConfig(base_url="https://api.deepseek.com/v1", api_key="sk-secret1234", model="deepseek-chat")
    )
    res = prov.generate(
        chat_id="wxid_1",
        chat_title="Alex",
        incoming_text="在吗？",
        history=[{"role": "user", "content": "嗨"}, {"role": "assistant", "content": "哈喽"}],
        system_prompt="你是简洁助理",
        max_reply_chars=120,
    )
    assert captured["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-secret1234"
    assert len(captured["body"]["messages"]) == 4
    assert res.text == "你好呀！有什么可以帮到你？"


def test_dify_provider_persists_conversation_id(monkeypatch, tmp_path: Path):
    store = StateStore(tmp_path / "dify.db")
    seen_convs: list[str] = []

    def handler(method, url, headers, body):
        seen_convs.append(body.get("conversation_id", ""))
        return httpx.Response(
            200,
            json={"answer": "这是来自 Dify 知识库的回答。", "conversation_id": "conv_abc_999"},
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(httpx, "Client", lambda timeout=30.0: _FakeClient(handler))

    prov = DifyProvider(DifyConfig(base_url="https://api.dify.ai/v1", api_key="app-testkey"), store=store)
    r1 = prov.generate(
        chat_id="wxid_alex",
        chat_title="Alex",
        incoming_text="第一句",
        history=[],
        system_prompt="",
        max_reply_chars=200,
    )
    r2 = prov.generate(
        chat_id="wxid_alex",
        chat_title="Alex",
        incoming_text="第二句",
        history=[],
        system_prompt="",
        max_reply_chars=200,
    )
    assert r1.text == "这是来自 Dify 知识库的回答。"
    assert seen_convs == ["", "conv_abc_999"]
    assert r2.raw_meta["conversation_id"] == "conv_abc_999"
    store.close()


def test_secret_masking_preserved_on_config_merge():
    cfg = AppConfig()
    cfg.llm.openai_compat.api_key = "sk-live-1234567890abcdef"
    masked = cfg.masked_dict()
    assert "****" in masked["llm"]["openai_compat"]["api_key"]
    assert masked["llm"]["openai_compat"]["api_key_configured"] is True

    # Sending masked dict back in PUT /api/config must NOT overwrite the real key!
    merged = deep_merge_config(cfg, {"llm": {"openai_compat": {"api_key": masked["llm"]["openai_compat"]["api_key"], "model": "gpt-4o-mini"}}})
    assert merged.llm.openai_compat.api_key == "sk-live-1234567890abcdef"
    assert merged.llm.openai_compat.model == "gpt-4o-mini"

    # Short keys (<=8 chars) masked as "***" must also be preserved
    cfg_short = AppConfig()
    cfg_short.llm.dify.api_key = "abc"
    masked_short = cfg_short.masked_dict()
    assert masked_short["llm"]["dify"]["api_key"] == "***"
    merged_short = deep_merge_config(cfg_short, {"llm": {"dify": {"api_key": "***"}}})
    assert merged_short.llm.dify.api_key == "abc"

    assert trim_reply("第一句结束。第二句也很长很长很长很长", 10) == "第一句结束。"
