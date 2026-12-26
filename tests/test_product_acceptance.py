from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agentorchestrator.adapters.base import (
    AgentAdapter,
    AgentReply,
    HealthStatus,
    MessageRef,
)
from agentorchestrator.config import EvaluationSettings
from agentorchestrator.evaluation import EvaluationCommandSettings
from agentorchestrator.messaging.schema import RunStatus
from agentorchestrator.orchestrator.engine import Conversation, run_collaboration
from agentorchestrator.storage.database import Store

from conftest import run


class ScriptedAdapter(AgentAdapter):
    kind = "scripted"

    def __init__(self, name: str, replies: list[str]) -> None:
        super().__init__(name)
        self.replies = list(replies)
        self.calls: list[str] = []

    async def health_check(self) -> HealthStatus:
        return HealthStatus(True, "scripted")

    async def create_session(self, run_id: str, config=None) -> str:
        return f"script:{self.name}"

    async def send_message(self, session_id: str, text: str, *, timeout=None) -> MessageRef:
        self.calls.append(text)
        index = min(len(self.calls) - 1, len(self.replies) - 1)
        self._last = self.replies[index]
        return MessageRef(session_id=session_id, message_id=f"{self.name}-{len(self.calls)}")

    async def wait_response(self, ref: MessageRef, *, timeout=None) -> AgentReply:
        return AgentReply(session_id=ref.session_id, text=self._last, stop_reason="end_turn")

    async def cancel(self, session_id: str) -> None:
        return None


APPROVED_CITED = json.dumps({
    "decision": "approved",
    "summary": "产品实测证据充分",
    "findings": [],
    "evidence": ["visual_quality：game-shot.png 与 trace.json 已由协调器实测报告核验"],
    "citations": [
        {"type": "criterion", "id": "visual_quality", "passed": True},
        {"type": "command", "id": "capture", "passed": True},
    ],
    "confidence": 0.92,
}, ensure_ascii=False)

APPROVED_UNCITED = json.dumps({
    "decision": "approved",
    "summary": "看起来不错",
    "findings": [],
    "evidence": ["代码风格良好"],
    "confidence": 0.9,
}, ensure_ascii=False)


def _write_script(workspace: Path) -> None:
    script = """import pathlib, sys
out = pathlib.Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
state = out.parent.parent / "counter.txt"
n = int(state.read_text(encoding="utf-8")) if state.exists() else 0
n += 1
state.write_text(str(n), encoding="utf-8")
if n < 2:
    sys.exit(4)
(out / "game-shot.png").write_bytes(b"fake-png")
(out / "trace.json").write_text('{"frames": 10}', encoding="utf-8")
"""
    (workspace / "game_eval.py").write_text(script, encoding="utf-8")


def _settings(tmp_path: Path) -> EvaluationSettings:
    command = EvaluationCommandSettings(
        id="capture",
        label="游戏画面/回放/性能实测",
        command=[sys.executable, "game_eval.py", "{artifact_dir}"],
        criteria=[
            "runtime_stability", "visual_quality", "interaction_flow",
            "performance", "gameplay_flow",
        ],
        artifacts=["game-shot.png", "trace.json"],
        timeout=20,
    )
    return EvaluationSettings(
        project_type="game",
        artifact_dir=str(tmp_path / "evaluations"),
        commands=[command],
    )


def test_product_evaluation_failure_loops_back_to_worker_then_approves(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_script(workspace)
    store = Store(tmp_path / "eval.db")
    planner = ScriptedAdapter("planner", ["实施产品方案"])
    worker = ScriptedAdapter("worker", ["第一轮执行完成", "第二轮修复并完成"])
    reviewer = ScriptedAdapter("reviewer", [APPROVED_CITED])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="改进游戏画面并验证",
    )

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation,
                planner="planner", worker="worker", reviewer="reviewer",
                max_rounds=3, goal="改进游戏画面并验证",
                workspace=str(workspace),
                requirements={"require_product_evidence": True},
                evaluation=_settings(tmp_path),
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is True
    assert len(worker.calls) == 2
    assert "产品实测验收未通过" in worker.calls[1]
    assert "visual_quality" in worker.calls[1]
    assert len(reviewer.calls) == 1
    assert "产品实测报告" in reviewer.calls[0]
    assert "game-shot.png" in reviewer.calls[0]
    assert "独立质量审查者" in reviewer.calls[0]
    workflow = conversation.get_workflow()
    assert workflow["evaluation"]["status"] == "passed"
    assert workflow["evaluation"]["round"] == 2
    assert Path(workflow["evaluation"]["manifest_path"]).is_file()
    assert workflow["evaluation"]["commands"][0]["exit_code"] == 0
    assert workflow["evaluation_round"] == 2
    assert result["evaluation"]["status"] == "passed"
    stored = store.get_run(conversation.run_id)
    assert stored.status is RunStatus.COMPLETED
    store.close()


def test_failed_evaluation_exhausts_rounds_without_calling_reviewer(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "fail_eval.py").write_text(
        "import sys\nprint('fatal render failure')\nsys.exit(9)\n",
        encoding="utf-8",
    )
    command = EvaluationCommandSettings(
        id="capture",
        command=[sys.executable, "fail_eval.py"],
        criteria=[
            "runtime_stability", "visual_quality", "interaction_flow",
            "performance", "gameplay_flow",
        ],
        artifacts=["missing.png"],
    )
    settings = EvaluationSettings(
        project_type="game",
        artifact_dir=str(tmp_path / "evaluations"),
        commands=[command],
    )
    store = Store(tmp_path / "eval_fail.db")
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["第一次", "第二次"])
    reviewer = ScriptedAdapter("reviewer", [APPROVED_CITED])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="画面失败门禁",
    )

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation,
                planner="planner", worker="worker", reviewer="reviewer",
                max_rounds=2, goal="画面失败门禁", workspace=str(workspace),
                evaluation=settings,
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is False
    assert "产品实测验收未通过" in result["error"]
    assert len(worker.calls) == 2
    assert reviewer.calls == []
    workflow = conversation.get_workflow()
    assert workflow["evaluation"]["status"] == "failed"
    assert workflow["stage"] == "failed"
    store.close()


def test_approved_review_must_cite_evaluation_report(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_script(workspace)
    # 让首轮即成功，避免重试循环。
    (tmp_path / "evaluations").mkdir()
    (tmp_path / "evaluations" / "counter.txt").write_text("1", encoding="utf-8")
    store = Store(tmp_path / "eval_uncited.db")
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", [APPROVED_UNCITED])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="证据引用门禁",
    )

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation,
                planner="planner", worker="worker", reviewer="reviewer",
                max_rounds=1, goal="证据引用门禁", workspace=str(workspace),
                evaluation=_settings(tmp_path),
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is False
    assert "未引用" in result["error"]
    assert reviewer.calls and "产品实测报告" in reviewer.calls[0]
    workflow = conversation.get_workflow()
    assert workflow["evaluation"]["status"] == "passed"
    assert workflow["error"] == "review_evidence_uncited"
    assert workflow["stage"] == "failed"
    assert result["review_result"]["decision"] == "approved"
    store.close()


def test_required_product_evidence_without_commands_fails_closed(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = Store(tmp_path / "eval_missing.db")
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", [APPROVED_CITED])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="要求实测但未配置",
    )

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation,
                planner="planner", worker="worker", reviewer="reviewer",
                max_rounds=1, goal="要求实测但未配置", workspace=str(workspace),
                requirements={"require_product_evidence": True},
                evaluation=EvaluationSettings(project_type="game", commands=[]),
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is False
    assert "产品实测评估器无法执行" in result["error"]
    assert reviewer.calls == []
    workflow = conversation.get_workflow()
    assert workflow["error"] == "evaluation_unavailable"
    assert workflow["evaluation"]["status"] == "unavailable"
    store.close()


def test_explicit_reviewer_cannot_be_planner(tmp_path: Path) -> None:
    store = Store(tmp_path / "independence.db")
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["完成"])
    conversation = Conversation(
        store, {"planner": planner, "worker": worker}, goal="独立性",
    )

    async def scenario() -> None:
        try:
            with pytest.raises(ValueError, match="Reviewer 不能与 Planner"):
                await run_collaboration(
                    conversation,
                    planner="planner", worker="worker", reviewer="planner",
                    max_rounds=1, goal="独立性",
                )
        finally:
            await conversation.close()

    run(scenario())
    assert planner.calls == []
    assert worker.calls == []
    store.close()


def test_reviewer_uses_isolated_session_and_dedupe_key(tmp_path: Path) -> None:
    store = Store(tmp_path / "isolation.db")
    approved = json.dumps({
        "decision": "approved", "summary": "ok", "findings": [],
        "evidence": ["worker 报告"], "confidence": 0.9,
    }, ensure_ascii=False)
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["执行完成", approved])
    conversation = Conversation(
        store, {"planner": planner, "worker": worker}, goal="会话隔离",
    )

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation,
                planner="planner", worker="worker", reviewer="worker",
                max_rounds=1, goal="会话隔离",
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is True
    assert len(worker.calls) == 2
    worker_binding = store.get_binding(conversation.run_id, "worker")
    reviewer_binding = store.get_binding(conversation.run_id, "worker:reviewer")
    assert worker_binding is not None
    assert reviewer_binding is not None
    assert worker_binding.session_id != reviewer_binding.session_id
    roles = [step.role for step in store.list_steps(conversation.run_id)]
    assert roles == ["planner", "worker", "reviewer"]
    store.close()


def test_api_product_evidence_fails_closed_and_rejects_planner_reviewer(tmp_path: Path) -> None:
    import time

    from fastapi.testclient import TestClient

    from agentorchestrator.api.server import create_app
    from agentorchestrator.config import (
        AppConfig,
        MockSettings,
        StorageSettings,
    )

    config = AppConfig(
        agents={
            "planner": MockSettings(role="planner"),
            "worker": MockSettings(role="worker"),
        },
        storage=StorageSettings(path=str(tmp_path / "api.db")),
        evaluation=EvaluationSettings(project_type="game", commands=[]),
    )
    store = Store(config.storage.path)
    app = create_app(config, store)
    try:
        with TestClient(app) as client:
            rejected = client.post("/api/runs", json={
                "goal": "不能自审", "planner": "planner", "worker": "worker",
                "reviewer": "planner", "max_rounds": 1,
            })
            assert rejected.status_code == 400
            assert "Reviewer" in rejected.json()["detail"]

            response = client.post("/api/runs", json={
                "goal": "需要真实产品证据", "planner": "planner", "worker": "worker",
                "max_rounds": 1, "require_product_evidence": True,
            })
            assert response.status_code == 200
            run_id = response.json()["run_id"]
            data = {}
            for _ in range(200):
                data = client.get(f"/api/runs/{run_id}").json()
                if not data["active"]:
                    break
                time.sleep(0.05)
            assert data["run"]["status"] == "failed"
            assert data["run"]["metadata"]["requirements"]["require_product_evidence"] is True
            assert data["workflow"]["error"] == "evaluation_unavailable"
            assert data["workflow"]["evaluation"]["status"] == "unavailable"
            assert not any(step["role"] == "reviewer" for step in data["steps"])
    finally:
        store.close()


def test_reviewer_json_format_retry_once_then_succeeds(tmp_path: Path) -> None:
    approved = json.dumps({
        "decision": "approved", "summary": "ok", "findings": [],
        "evidence": ["worker 报告"], "confidence": 0.9,
    }, ensure_ascii=False)
    store = Store(tmp_path / "retry.db")
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", ["这不是 JSON", approved])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="格式纠错一次",
    )

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation, planner="planner", worker="worker", reviewer="reviewer",
                max_rounds=1, goal="格式纠错一次",
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is True
    assert len(reviewer.calls) == 2
    assert "ValidationError" in reviewer.calls[1]
    assert "JSON 结构校验" in reviewer.calls[1]
    messages = store.list_messages(conversation.run_id)
    invalid_reply = next(message for message in messages if message.content == "这不是 JSON")
    assert "review_parse_error" in invalid_reply.metadata
    workflow = conversation.get_workflow()
    assert workflow["reviewer_mode"] == "independent_agent"
    store.close()


def test_two_agent_fallback_marks_isolated_same_model_reviewer_mode(tmp_path: Path) -> None:
    approved = json.dumps({
        "decision": "approved", "summary": "ok", "findings": [],
        "evidence": ["worker 报告"], "confidence": 0.9,
    }, ensure_ascii=False)
    store = Store(tmp_path / "fallback.db")
    planner = ScriptedAdapter("planner", ["方案", approved])
    worker = ScriptedAdapter("worker", ["完成"])
    conversation = Conversation(store, {"planner": planner, "worker": worker}, goal="回退隔离")

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation, planner="planner", worker="worker",
                reviewer=None, max_rounds=1, goal="回退隔离",
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is True
    workflow = conversation.get_workflow()
    assert workflow["reviewer_mode"] == "same_model_isolated_session"
    assert workflow["reviewer"] == "planner"
    assert store.get_binding(conversation.run_id, "planner:reviewer") is not None
    assert "当前 reviewer_mode=same_model_isolated_session" in planner.calls[1]
    store.close()


def test_same_model_reviewer_requires_product_evidence_for_game_workspace(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "game-workspace"
    workspace.mkdir()
    (workspace / "package.json").write_text(
        '{"dependencies": {"three": "0.180.0"}}', encoding="utf-8",
    )
    approved = json.dumps({
        "decision": "approved", "summary": "ok", "findings": [],
        "evidence": ["worker 报告"], "confidence": 0.9,
    }, ensure_ascii=False)
    store = Store(tmp_path / "same_model_game.db")
    planner = ScriptedAdapter("planner", ["方案", approved])
    worker = ScriptedAdapter("worker", ["完成"])
    conversation = Conversation(store, {"planner": planner, "worker": worker}, goal="游戏")

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation, planner="planner", worker="worker",
                reviewer=None, max_rounds=1, goal="游戏",
                workspace=str(workspace),
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is False
    assert "same_model_isolated_session" in result["error"]
    assert conversation.get_workflow()["error"] == (
        "same_model_reviewer_requires_product_evidence"
    )
    store.close()


def test_prompts_allow_headless_browser_evidence_and_product_discussion(tmp_path: Path) -> None:
    approved = json.dumps({
        "decision": "approved", "summary": "ok", "findings": [],
        "evidence": ["worker 报告"], "confidence": 0.9,
    }, ensure_ascii=False)
    planner = ScriptedAdapter("planner", ["初始产品方案", "实施契约"])
    discussant = ScriptedAdapter("discussant", ["质疑\nCONSENSUS: YES"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store := Store(tmp_path / "prompts.db"),
        {"planner": planner, "discussant": discussant,
         "worker": worker, "reviewer": reviewer},
        goal="改进游戏画面体验",
    )

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation,
                planner="planner", worker="worker", reviewer="reviewer",
                max_rounds=1, goal="改进游戏画面体验",
                discussion=True, discussant="discussant",
                min_discussion_rounds=1, max_discussion_rounds=1,
            )
        finally:
            await conversation.close()

    result = run(scenario())

    assert result["approved"] is True
    planner_prompt = planner.calls[0]
    assert "目标用户体验" in planner_prompt
    assert "无头浏览器/CDP" in planner_prompt
    assert "不要把截图、浏览器打开页面" not in planner_prompt
    assert "产品验收维度" in planner_prompt
    discussant_prompt = discussant.calls[0]
    assert "独立产品/质量角度" in discussant_prompt
    assert "真实产品证据" in discussant_prompt
    assert "产品验收维度" in discussant_prompt
    assert "真实运行验证命令" in planner.calls[-1]
    worker_prompt = worker.calls[0]
    assert "允许且鼓励" in worker_prompt
    assert "无头浏览器/CDP" in worker_prompt
    assert "不要读取/生成截图或图片" not in worker_prompt
    reviewer_prompt = reviewer.calls[0]
    assert "独立质量审查者" in reviewer_prompt
    assert "产品验收规则" in reviewer_prompt
    assert "不得以 Planner/Worker" in reviewer_prompt
    store.close()
