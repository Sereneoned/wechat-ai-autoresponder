"""Pydantic configuration models, YAML persistence, and secret masking."""

from __future__ import annotations

import ipaddress
import os
import sys
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, PrivateAttr, model_validator


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1024, le=65535)
    auth_token: str = ""


def is_loopback_host(host: str) -> bool:
    """Return True strictly for loopback addresses (127.0.0.0/8, ::1, localhost)."""
    h = (host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_server_security(host: str, auth_token: str) -> None:
    """Block non-loopback deployment unless a strong console auth token (>=16 chars) is configured."""
    if is_loopback_host(host):
        return
    tok = (auth_token or "").strip()
    if len(tok) < 16:
        raise ValueError(
            f"安全拦截：检测到将控制台绑定到非本机地址 ({host})，但未配置足够强度的访问令牌 "
            "（请在 config.yaml 设置 server.auth_token 或设置环境变量 WX_RESPONDER_AUTH_TOKEN，长度至少 16 位）。"
            "本机使用请保持 127.0.0.1；远程访问强烈推荐配合 SSH 隧道或反向代理认证。"
        )


def default_readonly_plugin_dir() -> str:
    """Resolve standard wechat-readonly plugin directory under current user's home."""
    return str(
        Path.home() / ".gemini" / "config" / "plugins" / "wechat-readonly" / "server"
    )


class ListenerConfig(BaseModel):
    mode: Literal["local_db", "uia"] = "local_db"
    poll_interval_sec: float = Field(default=2.5, ge=0.5, le=60.0)
    readonly_plugin_dir: str = ""
    ignore_history_on_start: bool = True
    group_trigger_keywords: list[str] = Field(default_factory=lambda: ["@我"])
    whitelist: list[str] = Field(default_factory=list)
    blacklist: list[str] = Field(
        default_factory=lambda: ["文件传输助手", "微信团队", "微信支付"]
    )


class DelayConfig(BaseModel):
    debounce_min_sec: float = Field(default=4.0, ge=0.1, le=60.0)
    debounce_max_sec: float = Field(default=9.0, ge=0.1, le=120.0)
    debounce_max_total_sec: float = Field(default=18.0, ge=0.2, le=300.0)

    read_chars_per_sec: float = Field(default=18.0, ge=2.0, le=100.0)
    read_max_sec: float = Field(default=8.0, ge=0.0, le=60.0)

    think_lognorm_mu: float = Field(default=1.2, ge=-2.0, le=4.0)
    think_lognorm_sigma: float = Field(default=0.6, ge=0.05, le=2.0)
    think_min_sec: float = Field(default=2.0, ge=0.0, le=60.0)
    think_max_sec: float = Field(default=18.0, ge=0.5, le=180.0)

    type_cps_min: float = Field(default=4.5, ge=1.0, le=50.0)
    type_cps_max: float = Field(default=8.5, ge=1.0, le=80.0)
    type_min_sec: float = Field(default=1.5, ge=0.0, le=60.0)
    type_max_sec: float = Field(default=20.0, ge=0.5, le=180.0)

    global_gap_min_sec: float = Field(default=8.0, ge=0.0, le=120.0)
    global_gap_max_sec: float = Field(default=20.0, ge=0.0, le=300.0)

    split_threshold_chars: int = Field(default=140, ge=0, le=2000)
    split_gap_min_sec: float = Field(default=1.8, ge=0.1, le=30.0)
    split_gap_max_sec: float = Field(default=4.2, ge=0.1, le=60.0)

    ui_step_min_sec: float = Field(default=0.35, ge=0.05, le=5.0)
    ui_step_max_sec: float = Field(default=0.95, ge=0.05, le=10.0)

    active_hours_enabled: bool = True
    active_start_hour: int = Field(default=8, ge=0, le=23)
    active_end_hour: int = Field(default=23, ge=0, le=23)

    @model_validator(mode="after")
    def _validate_ranges(self) -> "DelayConfig":
        if self.debounce_max_sec < self.debounce_min_sec:
            self.debounce_max_sec = self.debounce_min_sec
        if self.think_max_sec < self.think_min_sec:
            self.think_max_sec = self.think_min_sec
        if self.type_cps_max < self.type_cps_min:
            self.type_cps_max = self.type_cps_min
        if self.type_max_sec < self.type_min_sec:
            self.type_max_sec = self.type_min_sec
        if self.global_gap_max_sec < self.global_gap_min_sec:
            self.global_gap_max_sec = self.global_gap_min_sec
        if self.split_gap_max_sec < self.split_gap_min_sec:
            self.split_gap_max_sec = self.split_gap_min_sec
        if self.ui_step_max_sec < self.ui_step_min_sec:
            self.ui_step_max_sec = self.ui_step_min_sec
        return self


class RateLimitConfig(BaseModel):
    per_chat_cooldown_sec: int = Field(default=20, ge=0, le=3600)
    per_chat_10min_max: int = Field(default=4, ge=1, le=100)
    per_chat_daily_max: int = Field(default=20, ge=1, le=500)

    global_1min_max: int = Field(default=2, ge=1, le=30)
    global_1hour_max: int = Field(default=25, ge=1, le=500)
    global_daily_max: int = Field(default=80, ge=1, le=2000)

    burst_rest_after_count: int = Field(default=8, ge=0, le=100)
    burst_rest_min_sec: int = Field(default=120, ge=0, le=3600)
    burst_rest_max_sec: int = Field(default=240, ge=0, le=7200)

    human_takeover_mute_sec: int = Field(default=1800, ge=30, le=86400)
    pingpong_window_sec: int = Field(default=180, ge=30, le=3600)
    pingpong_max_rounds: int = Field(default=4, ge=2, le=50)
    pingpong_mute_sec: int = Field(default=3600, ge=60, le=86400)

    max_consecutive_send_failures: int = Field(default=2, ge=1, le=20)
    sensitive_keywords: list[str] = Field(
        default_factory=lambda: [
            "转账",
            "收款",
            "打款",
            "银行卡",
            "合同",
            "报价",
            "退款",
            "投诉",
            "密码",
            "验证码",
        ]
    )

    @model_validator(mode="after")
    def _validate_burst(self) -> "RateLimitConfig":
        if self.burst_rest_max_sec < self.burst_rest_min_sec:
            self.burst_rest_max_sec = self.burst_rest_min_sec
        return self


class OpenAICompatConfig(BaseModel):
    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    model: str = "deepseek-chat"
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=512, ge=32, le=4096)


class OllamaLocalConfig(BaseModel):
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3.5:4b"
    disable_thinking: bool = True
    keep_alive: str = "10m"
    num_ctx: int = Field(default=4096, ge=512, le=32768)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=256, ge=32, le=4096)


class DifyConfig(BaseModel):
    base_url: str = "https://api.dify.ai/v1"
    api_key: str = ""
    user_prefix: str = "wx_"


class LLMConfig(BaseModel):
    provider: Literal["openai_compat", "ollama_local", "dify", "mock_echo"] = "openai_compat"
    timeout_sec: float = Field(default=45.0, ge=5.0, le=180.0)
    context_window_messages: int = Field(default=10, ge=1, le=40)
    max_reply_chars: int = Field(default=280, ge=20, le=2000)
    system_prompt: str = (
        "你是主人的个人微信智能助理，请用自然、简洁、真诚的中文口语回复对方，"
        "不要自称人工智能，不要使用冗长的列表或客服套话。"
        "如果对方涉及价格承诺、转账付款、重要决策或你无法确定的信息，请委婉告知“我稍后确认一下再回复你”。"
    )
    openai_compat: OpenAICompatConfig = Field(default_factory=OpenAICompatConfig)
    ollama_local: OllamaLocalConfig = Field(default_factory=OllamaLocalConfig)
    dify: DifyConfig = Field(default_factory=DifyConfig)


def default_process_names() -> list[str]:
    if sys.platform == "darwin":
        return ["WeChat", "Weixin"]
    return ["Weixin.exe", "WeChat.exe"]


class SenderConfig(BaseModel):
    process_names: list[str] = Field(default_factory=default_process_names)
    window_titles: list[str] = Field(default_factory=lambda: ["微信", "WeChat"])
    strict_title_verify: bool = True
    restore_clipboard: bool = True
    restore_minimized_after_send: bool = False
    park_after_send_chat: str = ""


class StorageConfig(BaseModel):
    db_path: str = "data/state.db"


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    mode: Literal["draft_approval", "whitelist_auto", "dry_run"] = "draft_approval"
    paused: bool = False
    listener: ListenerConfig = Field(default_factory=ListenerConfig)
    delay: DelayConfig = Field(default_factory=DelayConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    sender: SenderConfig = Field(default_factory=SenderConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    # Tracks secret fields sourced from environment variables so save_config() never writes them to disk.
    _env_secret_sections: set[str] = PrivateAttr(default_factory=set)

    def masked_dict(self) -> dict[str, Any]:
        """Return config dict with API keys & server auth token masked for safe UI display."""
        data = self.model_dump()
        for section in ("openai_compat", "dify"):
            key = data["llm"][section].get("api_key", "")
            data["llm"][section]["api_key_configured"] = bool(key)
            data["llm"][section]["api_key_source"] = (
                "env" if section in self._env_secret_sections else ("config" if key else "none")
            )
            data["llm"][section]["api_key"] = _mask_secret(key)
        tok = data["server"].get("auth_token", "")
        data["server"]["auth_token_configured"] = bool(tok)
        data["server"]["auth_token_source"] = (
            "env" if "server.auth_token" in self._env_secret_sections else ("config" if tok else "none")
        )
        data["server"]["auth_token"] = _mask_secret(tok)
        return data


def _mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 8:
        return "*" * len(secret)
    # Always emit at least 4 asterisks so _is_masked() recognizes 9-11 char keys cleanly
    return f"{secret[:4]}****{secret[-4:]}"


def _is_masked(val: str) -> bool:
    return bool(val) and ("****" in val or set(val) == {"*"})


def _apply_env_secrets(cfg: AppConfig) -> AppConfig:
    """Populate empty API keys & console auth token from environment variables without persisting them to disk."""
    env_oai = os.environ.get("WX_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if env_oai and not cfg.llm.openai_compat.api_key:
        cfg.llm.openai_compat.api_key = env_oai
        cfg._env_secret_sections.add("openai_compat")
    env_dify = os.environ.get("WX_DIFY_API_KEY") or os.environ.get("DIFY_API_KEY")
    if env_dify and not cfg.llm.dify.api_key:
        cfg.llm.dify.api_key = env_dify
        cfg._env_secret_sections.add("dify")
    env_tok = os.environ.get("WX_RESPONDER_AUTH_TOKEN")
    if env_tok and not cfg.server.auth_token:
        cfg.server.auth_token = env_tok.strip()
        cfg._env_secret_sections.add("server.auth_token")
    return cfg


def deep_merge_config(current: AppConfig, patch: dict[str, Any]) -> AppConfig:
    """Merge a partial update dictionary into AppConfig, preserving masked & env-sourced keys."""
    base = current.model_dump()
    env_sections = set(current._env_secret_sections)

    def _merge(dst: dict[str, Any], src: dict[str, Any], parent_key: str = "") -> None:
        for k, v in src.items():
            if k in ("api_key_configured", "api_key_source", "auth_token_configured", "auth_token_source"):
                continue
            if k == "api_key" and isinstance(v, str):
                if _is_masked(v):
                    # Keep existing unmasked key and its env-source provenance if frontend sent back masked placeholder
                    continue
                if parent_key in ("openai_compat", "dify"):
                    # User explicitly entered or cleared a key -> no longer env-only
                    env_sections.discard(parent_key)
                dst[k] = v
                continue
            if k == "auth_token" and parent_key == "server" and isinstance(v, str):
                if _is_masked(v):
                    continue
                env_sections.discard("server.auth_token")
                dst[k] = v
                continue
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                _merge(dst[k], v, parent_key=k)
            else:
                dst[k] = v

    _merge(base, patch)
    merged = AppConfig.model_validate(base)
    merged._env_secret_sections = env_sections
    return merged


def load_config(config_path: Path) -> AppConfig:
    if not config_path.exists():
        cfg = AppConfig()
        save_config(config_path, cfg)
    else:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        cfg = AppConfig.model_validate(raw)

    # Always apply env var overrides (including on first launch when config.yaml was just created)
    return _apply_env_secrets(cfg)


def save_config(config_path: Path, cfg: AppConfig) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = config_path.with_suffix(".yaml.tmp")
    data = cfg.model_dump()
    for section in cfg._env_secret_sections:
        if section == "server.auth_token":
            if isinstance(data.get("server"), dict):
                data["server"]["auth_token"] = ""
            continue
        sec_obj = data.get("llm", {}).get(section)
        if isinstance(sec_obj, dict):
            sec_obj["api_key"] = ""
    text = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    tmp_path.write_text(text, encoding="utf-8")
    tmp_path.replace(config_path)
