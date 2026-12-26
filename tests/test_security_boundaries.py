from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from agentorchestrator.api.server import create_app
from agentorchestrator.config import AppConfig, MockSettings, StorageSettings
from agentorchestrator.storage.database import Store


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        agents={
            "planner": MockSettings(role="planner"),
            "worker": MockSettings(role="worker"),
        },
        storage=StorageSettings(path=str(tmp_path / "security.db")),
    )


def test_csrf_origin_content_type_and_host_validation(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    app = create_app(config, store, allowed_hosts=["192.168.1.10"])
    payload = {
        "goal": "只输出 OK", "planner": "planner", "worker": "worker",
        "max_rounds": 1, "timeout": 10,
    }
    try:
        with TestClient(app) as client:
            evil_origin = client.post(
                "/api/runs", json=payload, headers={"Origin": "https://evil.example"},
            )
            assert evil_origin.status_code == 403
            assert "Cross-site" in evil_origin.json()["detail"]

            evil_referer = client.post(
                "/api/runs", json=payload,
                headers={"Referer": "https://evil.example/attack"},
            )
            assert evil_referer.status_code == 403

            wrong_type = client.post(
                "/api/runs", content='{"goal":"x"}',
                headers={"Content-Type": "text/plain"},
            )
            assert wrong_type.status_code == 415

            no_type = client.post("/api/runs/unknown/abort")
            assert no_type.status_code == 415

            evil_host = client.get("/api/agents", headers={"Host": "evil.example"})
            assert evil_host.status_code == 403
            assert "Invalid Host" in evil_host.json()["detail"]

            allowed_host = client.get("/api/agents", headers={"Host": "192.168.1.10:8765"})
            assert allowed_host.status_code == 200

            loopback_origin = client.post(
                "/api/runs", json=payload,
                headers={"Origin": "http://127.0.0.1:8765"},
            )
            assert loopback_origin.status_code == 200
            run_id = loopback_origin.json()["run_id"]
            for _ in range(200):
                data = client.get(f"/api/runs/{run_id}").json()
                if not data["active"]:
                    break
                time.sleep(0.05)
            assert data["run"]["status"] == "completed"
    finally:
        store.close()


def test_lan_host_requires_configured_allowlist(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            assert client.get("/api/agents", headers={"Host": "localhost:8765"}).status_code == 200
            assert client.get("/api/agents", headers={"Host": "127.0.0.1:8765"}).status_code == 200
            assert client.get("/api/agents", headers={"Host": "10.0.0.8:8765"}).status_code == 403
    finally:
        store.close()
