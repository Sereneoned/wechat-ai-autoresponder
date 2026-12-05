"""FastAPI application entry point and lifecycle management."""

from __future__ import annotations

import errno
import os
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from app.api import router as api_router
from app.config import load_config, validate_server_security
from app.engine import AutoResponderEngine

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"


def create_app(
    *,
    config_path: Path | None = None,
    engine: AutoResponderEngine | None = None,
    start_background: bool = True,
) -> FastAPI:
    cfg_file = config_path or Path(
        os.environ.get("WX_RESPONDER_CONFIG", str(PROJECT_ROOT / "config.yaml"))
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if engine is not None:
            app.state.engine = engine
            yield
            return
        cfg = load_config(cfg_file)
        effective_host = (os.environ.get("WX_RESPONDER_HOST") or cfg.server.host).strip()
        effective_tok = (os.environ.get("WX_RESPONDER_AUTH_TOKEN") or cfg.server.auth_token).strip()
        validate_server_security(effective_host, effective_tok)
        eng = AutoResponderEngine(
            cfg,
            cfg_file,
            start_background_threads=start_background,
        )
        app.state.engine = eng
        try:
            yield
        finally:
            eng.stop()
            eng.store.close()

    app = FastAPI(
        title="WeChat 4.x AI Auto-Responder",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.include_router(api_router)

    @app.get("/", response_class=HTMLResponse)
    def serve_index() -> HTMLResponse:
        if not WEB_INDEX.exists():
            return HTMLResponse("<h1>Web console not found</h1>", status_code=404)
        return HTMLResponse(WEB_INDEX.read_text(encoding="utf-8"))

    return app


app = create_app()


def _preflight_bind(host: str, port: int) -> None:
    """Verify the target host:port can be bound before starting background engine threads."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, 48, 98, 10048):
            sys.stderr.write(
                f"[Error] 端口 {host}:{port} 已被其他程序占用，已取消启动（未写入监听日志）。\n"
                f"        可修改 config.yaml 中的 server.port，或通过环境变量临时换端口："
                f"WX_RESPONDER_PORT=18766\n"
            )
        elif exc.errno in (errno.EPERM, errno.EACCES, 1, 13):
            sys.stderr.write(
                f"[Error] 无权绑定端口 {host}:{port} ({exc})。若在受限沙盒/代理终端中运行，请在常规终端中启动。\n"
            )
        else:
            sys.stderr.write(f"[Error] 无法绑定端口 {host}:{port}: {exc}\n")
        raise SystemExit(1) from exc
    finally:
        sock.close()


def main() -> None:
    cfg_file = Path(
        os.environ.get("WX_RESPONDER_CONFIG", str(PROJECT_ROOT / "config.yaml"))
    )
    cfg = load_config(cfg_file)
    host = (os.environ.get("WX_RESPONDER_HOST") or cfg.server.host).strip()
    port_raw = (os.environ.get("WX_RESPONDER_PORT") or "").strip()
    port = int(port_raw) if port_raw.isdigit() else cfg.server.port
    auth_token = (os.environ.get("WX_RESPONDER_AUTH_TOKEN") or cfg.server.auth_token).strip()
    try:
        validate_server_security(host, auth_token)
    except ValueError as exc:
        sys.stderr.write(f"[Error] {exc}\n")
        raise SystemExit(1) from exc
    _preflight_bind(host, port)
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
