"""Integration tests for FastAPI routes and Web console delivery."""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppConfig
from app.engine import AutoResponderEngine
from app.llm.factory import MockEchoProvider
from app.main import create_app
from tests.test_engine_pipeline import NullListener, RecordingSender


def test_full_api_lifecycle(tmp_path: Path):
    cfg = AppConfig(mode="draft_approval")
    cfg.storage.db_path = str(tmp_path / "api.db")
    cfg.llm.provider = "mock_echo"
    cfg.delay.active_hours_enabled = False
    cfg.delay.global_gap_min_sec = 0.05
    cfg.delay.global_gap_max_sec = 0.08
    rec = RecordingSender()
    eng = AutoResponderEngine(
        cfg,
        tmp_path / "config.yaml",
        listener=NullListener(),
        llm_provider=MockEchoProvider(),
        real_sender=rec,
        dry_sender=rec,
        start_background_threads=True,
    )
    app = create_app(engine=eng)

    try:
        with TestClient(app) as client:
            # 1. Web Console HTML loads cleanly
            r_home = client.get("/")
            assert r_home.status_code == 200
            assert "WeChat 4.x AI 智能回复控制台" in r_home.text

            # 2. Status & Config
            r_status = client.get("/api/status")
            assert r_status.status_code == 200
            assert r_status.json()["mode"] == "draft_approval"

            # 3. Whitelist add / remove
            r_wl = client.post("/api/whitelist/add", json={"target": "Alex"})
            assert r_wl.status_code == 200
            assert "Alex" in r_wl.json()["whitelist"]

            # 4. Simulate incoming -> creates pending draft
            r_sim = client.post(
                "/api/simulate/incoming",
                json={
                    "chat_id": "sim::alex",
                    "chat_title": "Alex(沙盒)",
                    "text": "你好，请问这套方案怎么部署？",
                    "immediate_flush": True,
                },
            )
            assert r_sim.status_code == 200
            assert r_sim.json()["outcome"]["status"] == "draft_created"
            draft_id = r_sim.json()["outcome"]["draft"]["id"]

            # 5. Approve draft and confirm queued send executes
            r_app = client.post(
                f"/api/drafts/{draft_id}/approve",
                json={"reply_text": "已核对，这是修改后的回复", "send_immediately": True},
            )
            assert r_app.status_code == 200
            deadline = time.time() + 3.0
            while time.time() < deadline and not rec.calls:
                time.sleep(0.05)
            assert len(rec.calls) == 1
            assert rec.calls[0][1] == ["已核对，这是修改后的回复"]

            # 5b. Attempting to reject an already-sent draft must fail cleanly with HTTP 400
            deadline = time.time() + 3.0
            while time.time() < deadline:
                cur_d = eng.store.get_draft(draft_id)
                if cur_d and cur_d["status"] == "sent":
                    break
                time.sleep(0.05)
            r_rej_sent = client.post(f"/api/drafts/{draft_id}/reject")
            assert r_rej_sent.status_code == 400
            assert client.get("/api/status?force=true").status_code == 200

            # 6. Simulate human takeover -> mute -> clear mute
            r_ht = client.post("/api/simulate/human-takeover", json={"chat_id": "sim::alex", "chat_title": "Alex(沙盒)"})
            assert r_ht.status_code == 200
            assert len(client.get("/api/mutes").json()["mutes"]) == 1
            r_clr = client.delete("/api/mutes/sim::alex")
            assert r_clr.json()["cleared"] is True

            # 7. Pause / Resume / Mode Switch / LLM Health / Preview Reply / Ollama Status / Logs
            assert client.post("/api/control/pause", json={"reason": "test"}).json()["paused"] is True
            assert client.post("/api/control/resume").json()["paused"] is False
            assert client.post("/api/control/mode", json={"mode": "dry_run"}).json()["mode"] == "dry_run"
            assert client.post("/api/health/llm").json()["ok"] is True
            r_prev = client.post("/api/llm/preview-reply", json={"text": "在吗，周末方便聊聊吗？"})
            assert r_prev.status_code == 200
            assert r_prev.json()["ok"] is True
            assert "在吗" in r_prev.json()["reply"]
            r_ol = client.get("/api/ollama/status")
            assert r_ol.status_code == 200
            assert r_ol.json()["download_url"] == "https://ollama.com/download"
            assert len(r_ol.json()["recommended_models"]) >= 3
            assert len(client.get("/api/logs").json()["logs"]) > 0
    finally:
        eng.stop()
        eng.store.close()
