from __future__ import annotations

import asyncio
import time
from pathlib import Path

from fastapi.testclient import TestClient

from agentorchestrator.adapters.base import (
    AgentAdapter,
    AgentReply,
    HealthStatus,
    MessageRef,
)
from agentorchestrator.api.server import create_app
from agentorchestrator.config import AppConfig, MockSettings, StorageSettings
from agentorchestrator.messaging.schema import (
    Message,
    MessageStatus,
    RunPhase,
    RunStatus,
    SessionBinding,
)
from agentorchestrator.storage.database import Store


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        agents={
            "planner": MockSettings(role="planner"),
            "worker": MockSettings(role="worker"),
        },
        storage=StorageSettings(path=str(tmp_path / "ui.db")),
    )


def test_ui_page_and_mock_run(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            page = client.get("/")
            assert page.status_code == 200
            assert "WorkBuddy" in page.text
            assert "开始协作" in page.text
            assert "取消运行" in page.text
            assert "需要工具授权" in page.text
            assert "继续等待" in page.text
            assert "额外允许的外部目录" in page.text
            assert "继承同工作区上一次的 md 交付物" in page.text
            assert "WorkBuddy 模型（Planner / Reviewer）" in page.text
            assert "双 Agent 讨论" in page.text
            assert "最少讨论轮数" in page.text
            assert "最少审查轮数" in page.text
            assert page.text.count('id="discussionEnabled"') == 1
            assert page.text.count('id="discussionPanel"') == 1
            assert 'id="discussion"' not in page.text
            assert "讨论进行中" in page.text
            assert "讨论未收敛，执行已阻断" in page.text
            assert "仍有未确认消息" in page.text
            assert "自治级别" in page.text
            assert "Agent 提问策略" in page.text
            assert "必须产生代码改动" in page.text
            assert client.get("/api/permissions").json() == []
            assert client.post(
                "/api/permissions/not-found", json={"decision": "deny"}
            ).status_code == 404

            agents = client.get("/api/agents").json()
            assert {item["name"] for item in agents} == {"planner", "worker"}
            # 没有 opencode agent 时，模型列表接口应返回 400，而不是 500
            assert client.get("/api/opencode/models").status_code == 400

            health = client.get("/api/health").json()
            assert all(item["ok"] for item in health)

            response = client.post("/api/runs", json={
                "goal": "只输出 OK",
                "planner": "planner",
                "worker": "worker",
                "max_rounds": 1,
                "timeout": 10,
                "workbuddy_model": "hy4std",
                "external_directory_allow": ["F:/PyProjects/saltline"],
            })
            assert response.status_code == 200
            run_id = response.json()["run_id"]

            data = {}
            for _ in range(200):
                data = client.get(f"/api/runs/{run_id}").json()
                if not data["active"]:
                    break
                time.sleep(0.05)

            assert data["run"]["status"] == "completed"
            assert data["run"]["phase"] == "completed"
            assert data["run"]["metadata"]["approved"] is True
            assert data["run"]["metadata"]["external_directory_allow"] == [
                "F:/PyProjects/saltline"
            ]
            assert data["run"]["metadata"]["workbuddy_model"] == "hy4std"
            deliverable = data["run"]["metadata"].get("deliverable_path")
            assert deliverable and Path(deliverable).is_file()
            user_deliverable = data["run"]["metadata"].get("user_deliverable_path")
            assert user_deliverable and Path(user_deliverable).is_file()
            assert data.get("user_summary")
            assert "执行完成" in data["final_output"]
            assert any(message["from_agent"] == "worker" for message in data["messages"])
            assert data["steps"] and all(step["state"] == "completed" for step in data["steps"])

            runs = client.get("/api/runs").json()
            assert runs and runs[0]["run_id"] == run_id
            assert client.get("/api/pending").json() == []
            assert client.get("/api/runs/does-not-exist").status_code == 404
            assert client.post(f"/api/runs/{run_id}/cancel", json={}).status_code == 409
            assert client.post(f"/api/runs/{run_id}/wait", json={}).status_code == 404
            assert client.post(f"/api/runs/{run_id}/abort").status_code == 200
    finally:
        store.close()

def test_ui_requires_token_when_configured(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    app = create_app(config, store, auth_token="s3cret")
    try:
        with TestClient(app) as client:
            assert client.get("/").status_code == 401
            assert client.get("/api/agents").status_code == 401
            assert client.get("/api/docs").status_code == 401
            assert client.get("/api/agents", auth=("orchestrator", "s3cret")).status_code == 200
            assert client.get(
                "/api/agents", headers={"Authorization": "Bearer s3cret"}
            ).status_code == 200
            assert client.get("/api/agents", auth=("orchestrator", "wrong")).status_code == 401
    finally:
        store.close()


def test_loopback_host_detection() -> None:
    from agentorchestrator.api.server import is_loopback_host
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("localhost")
    assert is_loopback_host("::1")
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("192.168.1.10")

def test_apply_opencode_overrides() -> None:
    from agentorchestrator.api.server import _apply_opencode_overrides
    from agentorchestrator.config import OpencodeSettings

    class Dummy:
        kind = "opencode"

        def __init__(self) -> None:
            self.settings = OpencodeSettings()

    dummy = Dummy()
    _apply_opencode_overrides({"oc": dummy}, "p/m", "F:/repo", "plan")
    assert dummy.settings.provider_id == "p"
    assert dummy.settings.model_id == "m"
    assert dummy.settings.directory == "F:/repo"
    assert dummy.settings.agent == "plan"


def test_start_rejects_missing_opencode_directory(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            missing = str(tmp_path / "not-a-repo")
            response = client.post("/api/runs", json={
                "goal": "检查代码",
                "planner": "planner",
                "worker": "worker",
                "opencode_directory": missing,
            })
            assert response.status_code == 400
            assert "工作目录不存在" in response.json()["detail"]
    finally:
        store.close()

def test_continue_from_workflow_checkpoint(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    parent = store.create_run("检查代码")
    store.update_run(
        parent.run_id, status=RunStatus.FAILED, phase=RunPhase.FAILED,
        metadata={
            "planner": "planner", "worker": "worker", "reviewer": "planner",
            "max_rounds": 2,
            "workflow": {
                "goal": "检查代码", "planner": "planner", "worker": "worker",
                "reviewer": "planner", "max_rounds": 2, "workspace": None,
                "stage": "review", "round": 1, "plan": "任务方案",
                "work": "执行完成", "issues": "", "notes": "",
                "review": "", "review_result": None,
            },
        },
    )
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            response = client.post(f"/api/runs/{parent.run_id}/continue", json={})
            assert response.status_code == 200
            child_id = response.json()["run_id"]
            assert response.json()["parent_run_id"] == parent.run_id

            data = {}
            for _ in range(200):
                data = client.get(f"/api/runs/{child_id}").json()
                if not data["active"]:
                    break
                time.sleep(0.05)

            assert data["run"]["status"] == "completed"
            assert data["run"]["metadata"]["approved"] is True
            assert data["run"]["metadata"]["parent_run_id"] == parent.run_id
            assert data["run"]["metadata"]["workflow"]["stage"] == "done"
            assert [step["role"] for step in data["steps"]] == ["reviewer"]
    finally:
        store.close()


def test_continue_unknown_work_requires_confirmation(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    parent = store.create_run("检查代码")
    store.update_run(
        parent.run_id, status=RunStatus.FAILED, phase=RunPhase.FAILED,
        metadata={
            "planner": "planner", "worker": "worker", "reviewer": "planner",
            "max_rounds": 2,
            "workflow": {
                "goal": "检查代码", "planner": "planner", "worker": "worker",
                "reviewer": "planner", "max_rounds": 2, "workspace": None,
                "stage": "work", "round": 1, "plan": "任务方案",
                "work": "", "issues": "", "notes": "",
                "review": "", "review_result": None,
            },
        },
    )
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            blocked = client.post(f"/api/runs/{parent.run_id}/continue", json={})
            assert blocked.status_code == 409
            assert "retry_unknown" in blocked.json()["detail"]

            response = client.post(
                f"/api/runs/{parent.run_id}/continue",
                json={"retry_unknown": True},
            )
            assert response.status_code == 200
            data = {}
            for _ in range(200):
                data = client.get(f"/api/runs/{response.json()['run_id']}").json()
                if not data["active"]:
                    break
                time.sleep(0.05)
            assert data["run"]["status"] == "completed"
            assert data["run"]["metadata"]["workflow"]["stage"] == "done"
    finally:
        store.close()

def test_continue_without_planner_does_not_create_run(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    parent = store.create_run("检查代码")
    store.update_run(
        parent.run_id, status=RunStatus.FAILED, phase=RunPhase.FAILED,
        metadata={
            "workflow": {
                "stage": "review", "round": 1, "plan": "方案",
                "work": "执行完成", "issues": "", "notes": "",
                "review": "", "review_result": None, "max_rounds": 2,
            },
        },
    )
    before = len(store.list_runs(100))
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            response = client.post(f"/api/runs/{parent.run_id}/continue", json={})
            assert response.status_code == 409
            assert len(store.list_runs(100)) == before
    finally:
        store.close()

class _QuickAdapter(AgentAdapter):
    kind = "test"

    def __init__(self, name: str, reply: str = "", *, block: bool = False) -> None:
        super().__init__(name)
        self.reply = reply
        self.block = block

    async def health_check(self):
        return HealthStatus(True)

    async def create_session(self, run_id: str, config=None) -> str:
        return f"test-{self.name}"

    async def send_message(self, session_id: str, text: str, *, timeout=None) -> MessageRef:
        return MessageRef(session_id=session_id, message_id=f"{self.name}-msg")

    async def wait_response(self, ref: MessageRef, *, timeout=None) -> AgentReply:
        if self.block:
            await asyncio.Event().wait()
        return AgentReply(session_id=ref.session_id, text=self.reply, stop_reason="end_turn")

    async def cancel(self, session_id: str) -> None:
        return None


class _TrackingQuickAdapter(_QuickAdapter):
    def __init__(self, name: str, reply: str = "", *, block: bool = False) -> None:
        super().__init__(name, reply, block=block)
        self.calls: list[str] = []

    async def send_message(self, session_id: str, text: str, *, timeout=None) -> MessageRef:
        self.calls.append(text)
        return await super().send_message(session_id, text, timeout=timeout)


class _RecoveringQuickAdapter(_TrackingQuickAdapter):
    async def recover_reply(self, session_id: str, ref: MessageRef) -> AgentReply | None:
        return AgentReply(
            session_id=session_id, text=self.reply,
            provider_message_id="remote-recovered-reply",
        )


def test_unknown_resume_then_continue_reuses_recovered_discussion_reply(
    tmp_path: Path, monkeypatch,
) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    parent = store.create_run("讨论恢复任务")
    outgoing = Message(
        run_id=parent.run_id, from_agent="orchestrator", to_agent="discussant",
        content="原始讨论质疑请求", status=MessageStatus.UNKNOWN, provider="opencode",
        provider_session_id="ses-discuss", provider_message_id="remote-discussion-1",
        dedupe_key="discussion-pending",
    )
    store.save_message(outgoing)
    store.upsert_binding(SessionBinding(
        run_id=parent.run_id, agent="discussant", provider="opencode",
        provider_session_id="ses-discuss",
    ))
    store.update_run(
        parent.run_id, status=RunStatus.FAILED, phase=RunPhase.FAILED,
        metadata={
            "planner": "planner", "worker": "worker", "reviewer": "reviewer",
            "max_rounds": 1, "discussion": True, "discussant": "discussant",
            "min_discussion_rounds": 1, "max_discussion_rounds": 1,
            "analysis_only": False, "opencode_agent": "build", "read_only": False,
            "workflow": {
                "goal": "讨论恢复任务", "planner": "planner", "worker": "worker",
                "reviewer": "reviewer", "max_rounds": 1, "min_rounds": 1,
                "workspace": None, "stage": "plan", "round": 0, "plan": "",
                "work": "", "issues": "", "notes": "", "review": "",
                "review_result": None, "read_only": False, "verification": None,
                "analysis_only": False, "requirements": {},
                "discussion": {
                    "enabled": True, "rounds": 0, "converged": None,
                    "awaiting": "critique", "pending_round": 1,
                    "pending_proposal": "已保存的初始方案",
                    "pending_proposal_message_id": "msg-a",
                    "pending_kind": "critique",
                    "pending_agent": "discussant",
                    "pending_message_id": outgoing.message_id,
                    "history": [],
                },
            },
        },
    )

    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    discussant = _RecoveringQuickAdapter(
        "discussant", "恢复的质疑：保留回滚策略。\nCONSENSUS: YES",
    )
    planner = _TrackingQuickAdapter("planner", "最终实施契约")
    worker = _TrackingQuickAdapter("worker", "执行完成")
    reviewer = _TrackingQuickAdapter("reviewer", approved)
    adapters = {
        "discussant": discussant, "planner": planner,
        "worker": worker, "reviewer": reviewer,
    }
    monkeypatch.setattr(
        "agentorchestrator.api.server.build_adapters", lambda _cfg: adapters,
    )
    monkeypatch.setattr(
        "agentorchestrator.api.server._attach_discussant",
        lambda _adapters, _worker: "discussant",
    )
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            resumed = client.post(f"/api/runs/{parent.run_id}/resume", json={})
            assert resumed.status_code == 200
            assert resumed.json()["results"][0]["action"] == "recovered"

            parent_data = client.get(f"/api/runs/{parent.run_id}").json()
            assert parent_data["unfinished_messages"] == []
            recovered = parent_data["workflow"]["discussion"]
            assert recovered["pending_reply_status"] == "completed"
            assert "恢复的质疑" in recovered["pending_reply_text"]

            response = client.post(f"/api/runs/{parent.run_id}/continue", json={})
            assert response.status_code == 200
            child_id = response.json()["run_id"]
            child = {}
            for _ in range(200):
                child = client.get(f"/api/runs/{child_id}").json()
                if not child["active"]:
                    break
                time.sleep(0.05)

            assert child["run"]["status"] == "completed"
            assert child["run"]["metadata"]["approved"] is True
            assert discussant.calls == []
            assert all(
                message.to_agent != "discussant"
                for message in store.list_messages(child_id)
            )
            discussion = child["workflow"]["discussion"]
            assert discussion["history"][0]["critique"] == (
                "恢复的质疑：保留回滚策略。\nCONSENSUS: YES"
            )
            assert "恢复的质疑" in planner.calls[0]
    finally:
        store.close()


def test_min_rounds_cannot_exceed_max_rounds(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            response = client.post("/api/runs", json={
                "goal": "检查代码", "planner": "planner", "worker": "worker",
                "min_rounds": 3, "max_rounds": 2,
            })
            assert response.status_code == 400
            assert "最少审查轮数" in response.json()["detail"]
    finally:
        store.close()


def test_discussion_request_validation(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            invalid_rounds = client.post("/api/runs", json={
                "goal": "讨论验证", "planner": "planner", "worker": "worker",
                "discussion": True, "min_discussion_rounds": 3,
                "max_discussion_rounds": 2,
            })
            assert invalid_rounds.status_code == 400
            assert "最少讨论轮数" in invalid_rounds.json()["detail"]

            unsupported = client.post("/api/runs", json={
                "goal": "讨论验证", "planner": "planner", "worker": "worker",
                "discussion": True, "min_discussion_rounds": 1,
                "max_discussion_rounds": 2,
            })
            assert unsupported.status_code == 400
            assert "OpenCode" in unsupported.json()["detail"]
    finally:
        store.close()


def test_continue_does_not_resend_unknown_discussion_message(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    parent = store.create_run("讨论任务")
    store.update_run(
        parent.run_id, status=RunStatus.FAILED, phase=RunPhase.FAILED,
        metadata={
            "planner": "planner", "worker": "worker", "reviewer": "planner",
            "max_rounds": 1, "discussion": True, "discussant": "discussant",
            "min_discussion_rounds": 1, "max_discussion_rounds": 2,
            "workflow": {
                "goal": "讨论任务", "planner": "planner", "worker": "worker",
                "reviewer": "planner", "max_rounds": 1, "workspace": None,
                "stage": "plan", "round": 0, "plan": "", "work": "",
                "issues": "", "notes": "", "review": "", "review_result": None,
                "discussion": {
                    "enabled": True, "rounds": 0, "converged": None,
                    "awaiting": "critique", "pending_round": 1,
                    "pending_proposal": "已保存的初始方案",
                    "pending_kind": "critique",
                    "pending_agent": "discussant",
                },
            },
        },
    )
    pending = Message(
        run_id=parent.run_id, from_agent="orchestrator", to_agent="discussant",
        content="原始讨论质疑请求", status=MessageStatus.UNKNOWN, provider="opencode",
        provider_message_id="remote-discussion-1", dedupe_key="discussion-pending",
    )
    store.save_message(pending)
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            detail = client.get(f"/api/runs/{parent.run_id}").json()
            assert [item["message_id"] for item in detail["unfinished_messages"]] == [
                pending.message_id
            ]
            before_runs = len(store.list_runs(100))
            before_messages = len(store.list_messages(parent.run_id))

            response = client.post(f"/api/runs/{parent.run_id}/continue", json={})
            assert response.status_code == 409
            assert "未确认消息" in response.json()["detail"]
            assert len(store.list_runs(100)) == before_runs
            assert len(store.list_messages(parent.run_id)) == before_messages
    finally:
        store.close()


def test_cancel_active_run(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.path)
    adapters = {
        "planner": _QuickAdapter("planner", "任务方案"),
        "worker": _QuickAdapter("worker", block=True),
    }
    monkeypatch.setattr(
        "agentorchestrator.api.server.build_adapters", lambda _cfg: adapters,
    )
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            response = client.post("/api/runs", json={
                "goal": "检查代码", "planner": "planner", "worker": "worker",
                "max_rounds": 1, "timeout": 30,
            })
            assert response.status_code == 200
            run_id = response.json()["run_id"]
            for _ in range(100):
                data = client.get(f"/api/runs/{run_id}").json()
                if data["active"] and any(
                    step["role"] == "worker" and step["state"] == "running"
                    for step in data["steps"]
                ):
                    break
                time.sleep(0.02)

            cancel = client.post(f"/api/runs/{run_id}/cancel", json={})
            assert cancel.status_code == 200
            for _ in range(100):
                data = client.get(f"/api/runs/{run_id}").json()
                if not data["active"]:
                    break
                time.sleep(0.02)

            assert data["run"]["status"] == "cancelled"
            assert data["run"]["phase"] == "cancelled"
            assert data["permissions"] == []
            worker_messages = [m for m in data["messages"] if m["to_agent"] == "worker"]
            assert worker_messages and worker_messages[0]["status"] == "cancelled"
            worker_steps = [s for s in data["steps"] if s["role"] == "worker"]
            assert worker_steps and worker_steps[0]["state"] == "cancelled"
    finally:
        store.close()
