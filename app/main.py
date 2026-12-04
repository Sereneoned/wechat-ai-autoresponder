"""FastAPI application entry point and lifecycle management."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from app.api import router as api_router
from app.config import load_config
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


def main() -> None:
    cfg_file = Path(
        os.environ.get("WX_RESPONDER_CONFIG", str(PROJECT_ROOT / "config.yaml"))
    )
    cfg = load_config(cfg_file)
    uvicorn.run(
        "app.main:app",
        host=cfg.server.host,
        port=cfg.server.port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
