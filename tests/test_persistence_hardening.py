from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from agentorchestrator.api.server import create_app
from agentorchestrator.config import AppConfig, MockSettings, StorageSettings
from agentorchestrator.messaging.schema import RunPhase, RunStatus
from agentorchestrator.orchestrator.engine import Conversation
from agentorchestrator.permissions import PermissionBroker, QuestionBroker
from agentorchestrator.storage.database import Store

from conftest import run


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        agents={
            "planner": MockSettings(role="planner"),
            "worker": MockSettings(role="worker"),
        },
        storage=StorageSettings(path=str(tmp_path / "persist.db")),
    )


def test_foreign_keys_and_atomic_patch_run_metadata(tmp_path: Path) -> None:
    store = Store(tmp_path / "patch.db")
    assert store._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    run_model = store.create_run("原子元数据")
    store.patch_run_metadata(run_model.run_id, {
        "other": "keep",
        "reviewer_mode": "independent_agent",
        "nested": {"a": 1},
    })
    store.patch_run_metadata(run_model.run_id, {"nested": {"b": 2}})

    conversation = Conversation(
        store, {"worker": MockSettings(role="worker")}, run_id=run_model.run_id,
    )
    conversation.save_workflow({"stage": "work", "round": 1})
    stored = store.get_run(run_model.run_id)
    assert stored is not None
    assert stored.metadata["other"] == "keep"
    assert stored.metadata["reviewer_mode"] == "independent_agent"
    assert stored.metadata["nested"] == {"a": 1, "b": 2}
    assert stored.metadata["workflow"] == {"stage": "work", "round": 1}
    store.close()


def test_pending_requests_persist_and_expire_on_startup(tmp_path: Path) -> None:
    store = Store(tmp_path / "pending.db")
    running = store.create_run("僵尸 running")
    store.transition_run(
        running.run_id, phase=RunPhase.ANALYZING, event_type="start",
    )
    now = datetime.now(timezone.utc)
    store.save_pending_request(
        "perm_expired", kind="permission", run_id=running.run_id, agent="worker",
        payload={"tool": "bash"}, expires_at=now - timedelta(seconds=1),
    )
    store.save_pending_request(
        "question_future", kind="question", run_id=running.run_id, agent="worker",
        payload={"questions": []}, expires_at=now + timedelta(minutes=5),
    )

    partial = store.reconcile_on_startup(now=now, expire_all_pending=False)
    assert partial["expired_pending_requests"] == ["perm_expired"]
    statuses = {
        item["request_id"]: item["status"]
        for item in store.list_pending_requests()
    }
    assert statuses["perm_expired"] == "expired"
    assert statuses["question_future"] == "pending"
    recovered = store.get_run(running.run_id)
    assert recovered is not None
    assert recovered.phase is RunPhase.RECOVERING
    assert recovered.metadata["recovery_needed"] is True
    assert any(
        event.event_type == "run_startup_reconciled"
        for event in store.list_events(running.run_id)
    )

    full = store.reconcile_on_startup(now=now)
    assert "question_future" in full["expired_pending_requests"]
    assert store.list_pending_requests(status="pending") == []
    store.close()


def test_create_app_reconciles_stale_running_and_orphan_pending(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    stale = store.create_run("服务重启前运行中")
    store.transition_run(stale.run_id, phase=RunPhase.EXECUTING, event_type="start")
    store.save_pending_request(
        "perm_orphan", kind="permission", run_id=stale.run_id, agent="worker",
        payload={}, expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    app = create_app(config, store)
    assert "perm_orphan" in app.state.startup_reconcile["expired_pending_requests"]
    stored = store.get_run(stale.run_id)
    assert stored is not None
    assert stored.phase is RunPhase.RECOVERING
    assert stored.metadata["recovery_reason"] == "startup_reconcile"
    assert store.list_pending_requests(status="pending") == []

    with TestClient(app) as client:
        detail = client.get(f"/api/runs/{stale.run_id}").json()
        assert detail["run"]["phase"] == "recovering"
        assert detail["run"]["metadata"]["recovery_needed"] is True
        assert detail["active"] is False
    store.close()


def test_brokers_persist_request_lifecycle(tmp_path: Path) -> None:
    store = Store(tmp_path / "brokers.db")

    async def scenario() -> None:
        permission = PermissionBroker(timeout=5, store=store)
        message = {"params": {"toolCall": {"name": "Write"}, "options": [
            {"optionId": "once", "kind": "allow_once", "name": "Once"},
        ]}}
        task = __import__("asyncio").create_task(
            permission.request("run-p", "worker", message)
        )
        await __import__("asyncio").sleep(0.01)
        pending = store.list_pending_requests(status="pending")
        assert len(pending) == 1 and pending[0]["kind"] == "permission"
        permission.resolve(pending[0]["request_id"], decision="deny")
        await task
        assert store.list_pending_requests()[0]["status"] == "resolved"

        question = QuestionBroker(timeout=0.02, store=store)
        result = await question.request("run-q", "worker", [{"question": "Q?", "options": []}])
        assert result is None
        rows = store.list_pending_requests(run_id="run-q")
        assert rows and rows[0]["kind"] == "question"
        assert rows[0]["status"] == "expired"

    run(scenario())
    store.close()


def test_update_run_status_goes_through_transition_run(tmp_path: Path) -> None:
    store = Store(tmp_path / "transition.db")
    run_model = store.create_run("状态入口")
    original = store.transition_run
    calls: list[dict] = []

    def spy(run_id: str, **kwargs):
        calls.append(kwargs)
        return original(run_id, **kwargs)

    store.transition_run = spy  # type: ignore[method-assign]
    store.update_run(
        run_model.run_id, status=RunStatus.COMPLETED, phase=RunPhase.COMPLETED,
        metadata={"approved": True},
    )
    loaded = store.get_run(run_model.run_id)
    assert loaded is not None
    assert loaded.status is RunStatus.COMPLETED
    assert loaded.metadata["approved"] is True
    assert calls and calls[0]["status"] is RunStatus.COMPLETED
    store.close()
