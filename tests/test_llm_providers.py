"""Unit tests for OpenAI-compatible & Dify LLM providers and config secret masking."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

import pytest

from app.config import (
    AppConfig,
    DifyConfig,
    OllamaLocalConfig,
    OpenAICompatConfig,
    deep_merge_config,
)
from app.llm.base import strip_thinking_tags, trim_reply
from app.llm.dify import DifyProvider
from app.llm.ollama_local import OllamaLocalProvider, ollama_manager
from app.llm.openai_compat import OpenAICompatProvider
from app.storage import StateStore


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url: str, headers: dict[str, str] | None = None, json: dict[str, Any] | None = None):
        return self._handler("POST", url, headers or {}, json)

    def get(self, url: str, headers: dict[str, str] | None = None):
        return self._handler("GET", url, headers or {}, None)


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

    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: _FakeClient(handler))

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

    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: _FakeClient(handler))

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


def test_strip_thinking_tags_and_truncated_blocks():
    assert strip_thinking_tags("<think>先分析一下对方意图</think>\n好呀，下午三点见！") == "好呀，下午三点见！"
    assert strip_thinking_tags("<|think|>internal thoughts<|/think|>收到啦~") == "收到啦~"
    # Truncated unclosed think block must never leak into WeChat
    assert strip_thinking_tags("好的没问题<think>这里被截断了一半...") == "好的没问题"
    assert strip_thinking_tags("<think>只有思考过程没有正文") == ""
    # Normal Chinese reply stays intact
    assert trim_reply("没问题，明天上午十点我发你。", 100) == "没问题，明天上午十点我发你。"


def test_ollama_local_provider_disables_thinking_and_bypasses_proxy(monkeypatch):
    seen_payloads: list[dict[str, Any]] = []
    seen_trust_env: list[bool] = []

    def handler(method, url, headers, body):
        seen_payloads.append(body)
        # First request with "think": false returns 400 (simulating older Ollama / non-thinking model)
        if len(seen_payloads) == 1 and "think" in body:
            return httpx.Response(400, text="model does not support think", request=httpx.Request(method, url))
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "<think>我想一下</think>没问题，周末见！"}},
            request=httpx.Request(method, url),
        )

    def fake_client(*a, **kw):
        seen_trust_env.append(kw.get("trust_env", True))
        return _FakeClient(handler)

    monkeypatch.setattr(httpx, "Client", fake_client)

    prov = OllamaLocalProvider(
        OllamaLocalConfig(base_url="http://127.0.0.1:11434", model="qwen3.5:4b", disable_thinking=True)
    )
    res = prov.generate(
        chat_id="wxid_demo",
        chat_title="Alex",
        incoming_text="周末方便吗？",
        history=[],
        system_prompt="自然口语回复",
        max_reply_chars=120,
    )
    assert seen_trust_env == [False]  # Localhost MUST bypass Clash/system HTTP proxy
    assert len(seen_payloads) == 2
    assert seen_payloads[0]["think"] is False
    assert "think" not in seen_payloads[1]
    assert res.text == "没问题，周末见！"
    assert res.provider == "ollama_local"


def test_ollama_local_rejects_think_only_empty_output(monkeypatch):
    def handler(method, url, headers, body):
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "<think>只顾着想了没写正文"}},
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: _FakeClient(handler))
    prov = OllamaLocalProvider(OllamaLocalConfig(model="qwen3.5:4b"))
    with pytest.raises(RuntimeError, match="仅输出了思考过程"):
        prov.generate(
            chat_id="wxid_demo",
            chat_title="Alex",
            incoming_text="在吗",
            history=[],
            system_prompt="",
            max_reply_chars=100,
        )


def test_ollama_health_check_states(monkeypatch):
    prov = OllamaLocalProvider(OllamaLocalConfig(model="qwen3.5:4b"))

    monkeypatch.setattr(
        ollama_manager,
        "inspect",
        lambda base: {
            "installed": True,
            "running": True,
            "version": "0.40.19",
            "installed_models": [{"name": "qwen3.5:4b", "size_gb": 3.0}],
            "recommended_models": [],
            "pull_state": {},
        },
    )
    assert prov.health_check()["ok"] is True

    monkeypatch.setattr(
        ollama_manager,
        "inspect",
        lambda base: {
            "installed": True,
            "running": True,
            "version": "0.40.19",
            "installed_models": [],
            "recommended_models": [],
            "pull_state": {},
        },
    )
    hc_missing = prov.health_check()
    assert hc_missing["ok"] is False
    assert "尚未下载" in hc_missing["detail"]

    monkeypatch.setattr(
        ollama_manager,
        "inspect",
        lambda base: {
            "installed": True,
            "running": False,
            "version": "",
            "installed_models": [],
            "recommended_models": [],
            "pull_state": {},
        },
    )
    hc_stopped = prov.health_check()
    assert hc_stopped["ok"] is False
    assert "一键启动" in hc_stopped["detail"]
