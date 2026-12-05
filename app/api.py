"""FastAPI REST endpoints for the WeChat AI Auto-Responder Web console."""

from __future__ import annotations

import hmac
import os
import threading
import time
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import is_loopback_host
from app.engine import AutoResponderEngine
from app.listeners.macos_ax_listener import diagnose_macos_ax_structure
from app.llm.ollama_local import ollama_manager
from app.models import IncomingMessage


def _enforce_console_security(request: Request) -> None:
    """Unified authentication + Origin CSRF guard applied to EVERY /api/* route."""
    eng: AutoResponderEngine = request.app.state.engine
    expected_token = (os.environ.get("WX_RESPONDER_AUTH_TOKEN") or eng.config.server.auth_token or "").strip()
    host_cfg = (os.environ.get("WX_RESPONDER_HOST") or eng.config.server.host or "127.0.0.1").strip()

    # 1. Require high-strength token whenever configured OR whenever bound to a non-loopback interface
    if expected_token or not is_loopback_host(host_cfg):
        if len(expected_token) < 16:
            raise HTTPException(
                status_code=503,
                detail="控制台部署在非回环地址但未配置 >=16 位访问令牌，所有 API 已安全拦截",
            )
        provided = ""
        auth_header = (request.headers.get("authorization") or "").strip()
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()
        elif request.headers.get("x-auth-token"):
            provided = (request.headers.get("x-auth-token") or "").strip()
        if not provided or not hmac.compare_digest(provided, expected_token):
            raise HTTPException(
                status_code=401,
                detail="未授权访问：请在请求头携带 Authorization: Bearer <token> 或 X-Auth-Token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    # 2. Cross-origin CSRF protection on mutating requests when browser supplies an Origin header
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        origin = (request.headers.get("origin") or "").strip()
        req_host = (request.headers.get("host") or "").strip().lower()
        if origin and req_host:
            parsed = urlparse(origin)
            origin_netloc = (parsed.netloc or "").strip().lower()
            if origin_netloc != req_host:
                raise HTTPException(
                    status_code=403,
                    detail=f"跨站请求已拦截（Origin={origin_netloc} 与 Host={req_host} 不一致）",
                )


router = APIRouter(prefix="/api", dependencies=[Depends(_enforce_console_security)])


class ModePayload(BaseModel):
    mode: Literal["draft_approval", "whitelist_auto", "dry_run"]


class PausePayload(BaseModel):
    reason: str = "控制台手动操作"


class ApproveDraftPayload(BaseModel):
    reply_text: str | None = None
    send_immediately: bool = False
    dry_run_override: bool | None = None


class ResolveDraftPayload(BaseModel):
    action: Literal["mark_sent", "reopen_pending", "reject"]


class WhitelistPayload(BaseModel):
    target: str = Field(..., min_length=1)


class SimulateIncomingPayload(BaseModel):
    chat_id: str = "sim::alex_demo"
    chat_title: str = "Alex(沙盒测试)"
    sender: str = "Alex"
    text: str = Field(..., min_length=1)
    is_group: bool = False
    immediate_flush: bool = False
    custom_debounce_sec: float | None = Field(default=None, ge=0.1, le=30.0)


class SimulateBurstPayload(BaseModel):
    chat_id: str = "sim::alex_demo"
    chat_title: str = "Alex(沙盒测试)"
    sender: str = "Alex"
    messages: list[str] = Field(
        default_factory=lambda: ["在吗", "想咨询一下微信AI方案", "大概怎么部署呀"]
    )
    interval_sec: float = Field(default=1.0, ge=0.1, le=5.0)
    custom_debounce_sec: float = Field(default=3.0, ge=0.3, le=15.0)


class SimulateHumanPayload(BaseModel):
    chat_id: str = "sim::alex_demo"
    chat_title: str = "Alex(沙盒测试)"
    text: str = "我本人来回复啦，AI 先静音休息一下"


class OllamaPullPayload(BaseModel):
    model: str = Field(..., min_length=1)
    base_url: str | None = None


class OllamaStartPayload(BaseModel):
    base_url: str | None = None


class PreviewReplyPayload(BaseModel):
    text: str = Field(..., min_length=1)
    chat_title: str = "好友(试聊预览)"


def _eng(request: Request) -> AutoResponderEngine:
    return request.app.state.engine


@router.get("/status")
def get_status(request: Request, force: bool = False) -> dict[str, Any]:
    return _eng(request).status_snapshot(force_probe=force)


@router.get("/config")
def get_config(request: Request) -> dict[str, Any]:
    return _eng(request).config.masked_dict()


@router.put("/config")
def put_config(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    try:
        updated = _eng(request).update_config(payload)
        return {"ok": True, "config": updated.masked_dict()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/control/pause")
def pause_engine(payload: PausePayload, request: Request) -> dict[str, Any]:
    _eng(request).set_paused(True, reason=payload.reason)
    return {"ok": True, "paused": True}


@router.post("/control/resume")
def resume_engine(request: Request) -> dict[str, Any]:
    _eng(request).set_paused(False, reason="控制台手动恢复")
    return {"ok": True, "paused": False}


@router.post("/control/mode")
def switch_mode(payload: ModePayload, request: Request) -> dict[str, Any]:
    cfg = _eng(request).update_config({"mode": payload.mode})
    return {"ok": True, "mode": cfg.mode}


@router.post("/control/clear-queue")
def clear_queue(request: Request) -> dict[str, Any]:
    cleared = _eng(request).clear_outbox()
    return {"ok": True, "cleared": cleared}


@router.get("/drafts")
def list_drafts(request: Request, status: str = "", limit: int = 50) -> dict[str, Any]:
    drafts = _eng(request).store.list_drafts(status=status, limit=max(1, min(limit, 200)))
    return {"drafts": drafts}


@router.post("/drafts/{draft_id}/approve")
def approve_draft(draft_id: int, payload: ApproveDraftPayload, request: Request) -> dict[str, Any]:
    try:
        res = _eng(request).approve_draft(
            draft_id,
            edited_reply=payload.reply_text,
            send_immediately=payload.send_immediately,
            dry_run_override=payload.dry_run_override,
        )
        return {"ok": True, **res}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/drafts/{draft_id}/reject")
def reject_draft(draft_id: int, request: Request) -> dict[str, Any]:
    try:
        draft = _eng(request).reject_draft(draft_id)
        return {"ok": True, "draft": draft}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/drafts/{draft_id}/resolve")
def resolve_unknown_draft(draft_id: int, payload: ResolveDraftPayload, request: Request) -> dict[str, Any]:
    try:
        draft = _eng(request).resolve_unknown_draft(draft_id, payload.action)
        return {"ok": True, "draft": draft}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/mutes")
def list_mutes(request: Request) -> dict[str, Any]:
    return {"mutes": _eng(request).store.list_active_mutes()}


@router.delete("/mutes/{chat_id:path}")
def clear_mute(chat_id: str, request: Request) -> dict[str, Any]:
    eng = _eng(request)
    cleared = eng.store.clear_mute(chat_id)
    if cleared:
        eng.store.log("info", "breaker", f"控制台已手动解除静音: {chat_id}", chat_id=chat_id)
    return {"ok": True, "cleared": cleared}


@router.get("/sessions")
def list_sessions(request: Request, limit: int = 30, query: str = "") -> dict[str, Any]:
    eng = _eng(request)
    sessions = eng.listener.list_sessions(limit=max(1, min(limit, 100)), query=query)
    return {"sessions": sessions, "listener_mode": eng.listener.name}


@router.post("/whitelist/add")
def add_whitelist(payload: WhitelistPayload, request: Request) -> dict[str, Any]:
    eng = _eng(request)
    target = payload.target.strip()
    wl = list(eng.config.listener.whitelist)
    if target not in wl:
        wl.append(target)
        eng.update_config({"listener": {"whitelist": wl}})
    return {"ok": True, "whitelist": wl}


@router.post("/whitelist/remove")
def remove_whitelist(payload: WhitelistPayload, request: Request) -> dict[str, Any]:
    eng = _eng(request)
    target = payload.target.strip()
    wl = [x for x in eng.config.listener.whitelist if x != target]
    eng.update_config({"listener": {"whitelist": wl}})
    return {"ok": True, "whitelist": wl}


@router.post("/whitelist/migrate-ids")
def migrate_whitelist_ids(request: Request) -> dict[str, Any]:
    return _eng(request).migrate_whitelist_names_to_ids()


@router.post("/health/llm")
def test_llm(request: Request) -> dict[str, Any]:
    return _eng(request).llm.health_check()


@router.get("/ollama/status")
def get_ollama_status(request: Request, base_url: str = "") -> dict[str, Any]:
    url = base_url.strip() or _eng(request).config.llm.ollama_local.base_url
    return ollama_manager.inspect(url)


@router.post("/ollama/start")
def start_ollama(payload: OllamaStartPayload, request: Request) -> dict[str, Any]:
    url = (payload.base_url or "").strip() or _eng(request).config.llm.ollama_local.base_url
    return ollama_manager.start_server(url)


@router.post("/ollama/pull")
def pull_ollama_model(payload: OllamaPullPayload, request: Request) -> dict[str, Any]:
    url = (payload.base_url or "").strip() or _eng(request).config.llm.ollama_local.base_url
    return ollama_manager.start_pull(payload.model, base_url=url)


@router.post("/llm/preview-reply")
def preview_llm_reply(payload: PreviewReplyPayload, request: Request) -> dict[str, Any]:
    try:
        return _eng(request).preview_reply(payload.text, chat_title=payload.chat_title)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/simulate/incoming")
def simulate_incoming(payload: SimulateIncomingPayload, request: Request) -> dict[str, Any]:
    msg = IncomingMessage(
        chat_id=payload.chat_id,
        chat_title=payload.chat_title,
        sender=payload.sender,
        text=payload.text,
        timestamp=time.time(),
        is_group=payload.is_group,
        is_self=False,
        source="simulator",
    )
    return _eng(request).ingest_message(
        msg,
        immediate_flush=payload.immediate_flush,
        custom_debounce_sec=payload.custom_debounce_sec,
    )


@router.post("/simulate/burst")
def simulate_burst(payload: SimulateBurstPayload, request: Request) -> dict[str, Any]:
    """Simulate a user typing 3 consecutive short messages to demonstrate Debounce aggregation."""
    eng = _eng(request)
    msgs = [m.strip() for m in payload.messages if m.strip()]
    if not msgs:
        raise HTTPException(status_code=400, detail="messages 不能为空")

    def _run_burst() -> None:
        for idx, text in enumerate(msgs):
            eng.ingest_message(
                IncomingMessage(
                    chat_id=payload.chat_id,
                    chat_title=payload.chat_title,
                    sender=payload.sender,
                    text=text,
                    timestamp=time.time(),
                    source="simulator",
                ),
                custom_debounce_sec=payload.custom_debounce_sec,
            )
            if idx < len(msgs) - 1:
                time.sleep(payload.interval_sec)

    threading.Thread(target=_run_burst, name="sim-burst", daemon=True).start()
    return {
        "ok": True,
        "scheduled_count": len(msgs),
        "detail": f"已启动连发演练（共 {len(msgs)} 条，间隔 {payload.interval_sec}s，防抖窗口 {payload.custom_debounce_sec}s）",
    }


@router.post("/simulate/human-takeover")
def simulate_human_takeover(payload: SimulateHumanPayload, request: Request) -> dict[str, Any]:
    msg = IncomingMessage(
        chat_id=payload.chat_id,
        chat_title=payload.chat_title,
        sender="我",
        text=payload.text,
        timestamp=time.time(),
        is_self=True,
        source="simulator",
    )
    return _eng(request).ingest_message(msg)


@router.get("/logs")
def get_logs(request: Request, limit: int = 80, category: str = "") -> dict[str, Any]:
    logs = _eng(request).store.list_logs(limit=max(1, min(limit, 300)), category=category)
    return {"logs": logs}


@router.get("/diagnostics/macos-ax")
def get_macos_ax_diagnostics(request: Request) -> dict[str, Any]:
    """Privacy-safe macOS Accessibility tree diagnostic (roles, counts & geometry only; zero chat text)."""
    eng = _eng(request)
    return diagnose_macos_ax_structure(eng.config.sender.process_names)
