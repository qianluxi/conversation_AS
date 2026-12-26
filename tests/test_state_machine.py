from __future__ import annotations

from pathlib import Path

import pytest

from agentorchestrator.adapters.base import (
    AdapterError,
    AdapterTimeout,
    AgentAdapter,
    AgentReply,
    MessageRef,
)
from agentorchestrator.adapters.mock import MockAdapter
from agentorchestrator.config import MockSettings
from agentorchestrator.messaging.schema import (
    Message,
    MessageStatus,
    RunPhase,
    RunStatus,
    SessionBinding,
    Step,
    StepState,
    utc_now,
)
from agentorchestrator.orchestrator.engine import (
    Conversation,
    _run_discussion,
    run_collaboration,
)
from agentorchestrator.storage.database import Store

from conftest import run


class ScriptedAdapter(AgentAdapter):
    kind = "scripted"

    def __init__(self, name: str, replies: list[str]) -> None:
        super().__init__(name)
        self.replies = list(replies)
        self.calls: list[str] = []

    async def health_check(self):
        from agentorchestrator.adapters.base import HealthStatus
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


class TimeoutWaitAdapter(MockAdapter):
    async def wait_response(self, ref: MessageRef, *, timeout=None) -> AgentReply:
        raise AdapterTimeout("模拟等待超时")


class FlakyAdapter(MockAdapter):
    def __init__(self, name: str, settings: MockSettings) -> None:
        super().__init__(name, settings)
        self.fail_next = True

    async def send_message(self, session_id: str, text: str, *, timeout=None) -> MessageRef:
        if self.fail_next:
            self.fail_next = False
            raise AdapterError("模拟发送失败（未送达）")
        return await super().send_message(session_id, text, timeout=timeout)


def test_ask_records_messages_steps_and_events(store: Store) -> None:
    conversation = Conversation(
        store, {"worker": MockAdapter("worker", MockSettings(role="worker"))}, goal="检查"
    )

    async def scenario() -> None:
        reply = await conversation.ask("worker", "请执行任务", phase=RunPhase.EXECUTING)
        assert reply.text
        await conversation.close()

    run(scenario())

    messages = store.list_messages(conversation.run_id)
    assert len(messages) == 2
    assert all(message.status is MessageStatus.COMPLETED for message in messages)
    assert messages[1].reply_to == messages[0].message_id

    steps = store.list_steps(conversation.run_id)
    assert len(steps) == 1
    assert steps[0].state is StepState.COMPLETED
    assert steps[0].started_at is not None
    assert steps[0].finished_at is not None
    assert steps[0].output_message_id == messages[1].message_id

    event_types = [event.event_type for event in store.list_events(conversation.run_id)]
    for expected in ("run_created", "step_started", "message_sending",
                     "message_acknowledged", "message_completed", "step_completed"):
        assert expected in event_types

    stored_run = store.get_run(conversation.run_id)
    assert stored_run is not None
    assert stored_run.phase is RunPhase.EXECUTING
    assert stored_run.current_turn == 1


def test_wait_timeout_marks_message_unknown(store: Store) -> None:
    adapter = TimeoutWaitAdapter("worker", MockSettings(role="worker"))
    conversation = Conversation(store, {"worker": adapter}, goal="超时")

    async def scenario() -> None:
        try:
            await conversation.ask("worker", "会超时")
        except AdapterTimeout:
            pass
        await conversation.close()

    run(scenario())

    messages = store.list_messages(conversation.run_id)
    assert messages[0].status is MessageStatus.UNKNOWN
    events = [event.event_type for event in store.list_events(conversation.run_id)]
    assert "message_unknown" in events
    steps = store.list_steps(conversation.run_id)
    assert steps[0].state is StepState.FAILED


class RecoverAdapter(MockAdapter):
    async def recover_reply(self, session_id: str, ref: MessageRef) -> AgentReply | None:
        return AgentReply(
            session_id=session_id, text="恢复的回复",
            provider_message_id="recovered-msg", stop_reason="end_turn",
        )

    async def wait_response(self, ref: MessageRef, *, timeout=None) -> AgentReply:
        return AgentReply(
            session_id=ref.session_id, text="继续等待收到的回复",
            provider_message_id="waited-msg", stop_reason="end_turn",
        )


def test_resume_can_recover_message_from_failed_run(store: Store) -> None:
    adapter = TimeoutWaitAdapter("worker", MockSettings(role="worker"))
    conversation = Conversation(store, {"worker": adapter}, goal="失败后恢复")

    async def fail_run() -> None:
        try:
            await conversation.ask("worker", "会超时")
        except AdapterTimeout:
            pass
        await conversation.close()

    run(fail_run())
    store.transition_run(
        conversation.run_id, status=RunStatus.FAILED, phase=RunPhase.FAILED,
    )
    message = store.list_unfinished_messages(conversation.run_id)[0]
    resumed = Conversation(
        store, {"worker": RecoverAdapter("worker", MockSettings(role="worker"))},
        run_id=conversation.run_id,
    )
    results = run(resumed.resume())
    assert results[0]["action"] == "recovered"
    assert store.get_message(message.message_id).status is MessageStatus.COMPLETED
    assert store.get_step(store.list_steps(conversation.run_id)[0].step_id).state is StepState.COMPLETED


def test_wait_unknown_continues_without_resending(store: Store) -> None:
    adapter = TimeoutWaitAdapter("worker", MockSettings(role="worker"))
    conversation = Conversation(store, {"worker": adapter}, goal="继续等待")

    async def fail_run() -> str:
        try:
            await conversation.ask("worker", "会超时")
        except AdapterTimeout:
            pass
        await conversation.close()
        return store.list_unfinished_messages(conversation.run_id)[0].message_id

    message_id = run(fail_run())
    store.transition_run(
        conversation.run_id, status=RunStatus.FAILED, phase=RunPhase.FAILED,
    )
    waiter = Conversation(
        store, {"worker": RecoverAdapter("worker", MockSettings(role="worker"))},
        run_id=conversation.run_id,
    )
    waited = run(waiter.wait_unknown(message_id, timeout=1))
    assert waited.status is MessageStatus.COMPLETED
    reply = store.find_reply(message_id)
    assert reply is not None and reply.content == "继续等待收到的回复"


def test_unknown_keeps_ref_metadata_and_error_payload(store: Store) -> None:
    class RefTimeoutAdapter(MockAdapter):
        async def send_message(self, session_id, text, *, timeout=None):
            return MessageRef(
                session_id=session_id, message_id="acp-msg-1",
                metadata={
                    "rpc_id": 7, "task_id": "task-1",
                    "acp_session_id": "acp-session-1",
                },
            )

        async def wait_response(self, ref, *, timeout=None):
            exc = AdapterTimeout("ACP 等待超时")
            setattr(exc, "payload", {
                "diagnostics": [{"attempt": 1, "result": "payload_too_large"}],
            })
            raise exc

    adapter = RefTimeoutAdapter("workbuddy", MockSettings(role="worker"))
    conversation = Conversation(store, {"workbuddy": adapter}, goal="UNKNOWN 恢复")

    async def scenario() -> None:
        try:
            await conversation.ask("workbuddy", "请继续", timeout=1)
        except AdapterTimeout:
            pass
        await conversation.close()

    run(scenario())
    messages = store.list_messages(conversation.run_id)
    outgoing = next(m for m in messages if m.from_agent == "orchestrator")
    assert outgoing.status is MessageStatus.UNKNOWN
    assert outgoing.metadata["ref"]["rpc_id"] == 7
    assert outgoing.metadata["ref"]["task_id"] == "task-1"
    assert outgoing.metadata["ref"]["acp_session_id"] == "acp-session-1"
    assert outgoing.metadata["error_payload"]["diagnostics"][0]["attempt"] == 1


def test_workflow_injects_inherited_deliverable(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="继承交付物",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="继承交付物",
        inherited_context="【历史交付物内容】",
    ))

    assert result["approved"] is True
    assert "【历史交付物内容】" in planner.calls[0]
    assert "【历史交付物内容】" in worker.calls[0]
    assert "【历史交付物内容】" in reviewer.calls[0]


def test_required_code_change_is_checked_independently(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["只输出文字，没有改代码"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="必须改代码",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="必须改代码",
        requirements={"require_code_change": True},
    ))

    assert result["approved"] is False
    assert "未检测到工作区代码变化" in result["error"]
    assert reviewer.calls == []


def test_discussion_phase_builds_contract_and_worker_executes(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["初始方案", "实施契约"])
    discussant = ScriptedAdapter("discussant", ["质疑\nCONSENSUS: YES"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant,
         "worker": worker, "reviewer": reviewer},
        goal="讨论后实施",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="讨论后实施",
        discussion=True, discussant="discussant",
        min_discussion_rounds=1, max_discussion_rounds=1,
    ))

    assert result["approved"] is True
    workflow = conversation.get_workflow()
    assert workflow["plan"].startswith("实施契约")
    assert workflow["discussion"]["rounds"] == 1
    assert workflow["discussion"]["converged"] is True
    assert planner.calls[0].startswith("你是 Agent A")
    assert discussant.calls[0].startswith("你是 Agent B")


def test_workflow_prompts_require_implementation_and_goal_review(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="新建 5 个赛道",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="新建 5 个赛道",
    ))

    assert result["approved"] is True
    assert "不得把实现、新建或修复任务降级为复核文档" in planner.calls[0]
    assert "【用户原始目标】" in reviewer.calls[0]
    assert "没有源码改动" in reviewer.calls[0]


def test_unstarted_message_is_not_resent_by_default(store: Store) -> None:
    adapter = MockAdapter("worker", MockSettings(role="worker"))
    conversation = Conversation(store, {"worker": adapter}, goal="recover")
    conversation.store.upsert_binding(
        SessionBinding(run_id=conversation.run_id, agent="worker", provider="mock",
                       provider_session_id="mock-1")
    )
    message = Message(
        run_id=conversation.run_id, from_agent="orchestrator", to_agent="worker",
        content="未发送", status=MessageStatus.CREATED,
    )
    store.save_message(message)

    results = run(conversation.resume())
    assert results[0]["action"] == "unresolved"
    assert results[0]["reason"] == "never_acknowledged"
    assert store.get_message(message.message_id).status is MessageStatus.CREATED


def test_failed_dedupe_message_can_retry_safely(store: Store) -> None:
    adapter = FlakyAdapter("worker", MockSettings(role="worker"))
    conversation = Conversation(store, {"worker": adapter}, goal="重试")

    async def scenario() -> tuple[str, str]:
        try:
            try:
                await conversation.ask("worker", "第一次", dedupe_key="retry-key")
            except AdapterError:
                pass
            failed = store.find_by_dedupe(conversation.run_id, "retry-key")
            first_status = failed.status.value
            reply = await conversation.ask("worker", "第一次", dedupe_key="retry-key")
            return first_status, reply.text
        finally:
            await conversation.close()

    first_status, text = run(scenario())
    assert first_status == "failed"
    assert text
    stored = store.find_by_dedupe(conversation.run_id, "retry-key")
    assert stored is not None
    assert stored.status is MessageStatus.COMPLETED
    assert stored.attempt == 2


def test_resume_reconciles_running_step_for_completed_message(store: Store) -> None:
    run_model = store.create_run("崩溃窗口修复")
    step = Step(run_id=run_model.run_id, turn_id=0, agent="worker", role="worker",
                state=StepState.RUNNING, started_at=utc_now())
    store.create_step(step)
    outgoing = Message(
        run_id=run_model.run_id, from_agent="orchestrator", to_agent="worker",
        content="已完成但 step 未收尾", status=MessageStatus.COMPLETED,
        metadata={"step_id": step.step_id},
    )
    store.save_message(outgoing)
    store.save_message(Message(
        run_id=run_model.run_id, from_agent="worker", to_agent="orchestrator",
        content="回复", status=MessageStatus.COMPLETED, reply_to=outgoing.message_id,
    ))
    conversation = Conversation(store, {}, run_id=run_model.run_id)

    results = run(conversation.resume())

    assert results == []
    repaired = store.get_step(step.step_id)
    assert repaired is not None
    assert repaired.state is StepState.COMPLETED
    assert repaired.output_message_id is not None
    assert "step_reconciled" in [
        event.event_type for event in store.list_events(run_model.run_id)
    ]


def test_invalid_review_does_not_approve(tmp_path: Path) -> None:
    store = Store(tmp_path / "review.db")
    adapters = {
        "planner": ScriptedAdapter("planner", ["任务方案"]),
        "worker": ScriptedAdapter("worker", ["执行完成"]),
        "reviewer": ScriptedAdapter("reviewer", ["我不认为当前修改已经达到 APPROVED 的标准。"]),
    }
    conversation = Conversation(store, adapters, goal="审查")

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation, planner="planner", worker="worker",
                reviewer="reviewer", max_rounds=2, goal="审查",
            )
        finally:
            await conversation.close()

    result = run(scenario())
    assert result["approved"] is False
    assert "结构非法" in (result.get("error") or "")

    stored_run = store.get_run(conversation.run_id)
    assert stored_run is not None
    assert stored_run.status is RunStatus.FAILED
    assert stored_run.phase is RunPhase.FAILED
    assert stored_run.metadata["reason"] == "invalid_review"
    store.close()

def test_workspace_context_is_passed_to_all_agents(tmp_path: Path) -> None:
    import json

    store = Store(tmp_path / "workspace.db")
    approved = json.dumps({
        "decision": "approved",
        "summary": "ok",
        "findings": [],
        "evidence": ["checked"],
        "confidence": 0.95,
    })
    adapters = {
        "planner": ScriptedAdapter("planner", ["任务方案"]),
        "worker": ScriptedAdapter("worker", ["执行完成"]),
        "reviewer": ScriptedAdapter("reviewer", [approved]),
    }
    conversation = Conversation(store, adapters, goal="检查代码")

    async def scenario() -> dict:
        try:
            return await run_collaboration(
                conversation, planner="planner", worker="worker",
                reviewer="reviewer", max_rounds=1, goal="检查代码",
                workspace="F:/repo",
            )
        finally:
            await conversation.close()

    result = run(scenario())
    assert result["approved"] is True
    for name in ("planner", "worker", "reviewer"):
        assert any("F:/repo" in call for call in adapters[name].calls)
    store.close()

class FailingReviewer(ScriptedAdapter):
    async def send_message(self, session_id, text, *, timeout=None):
        self.calls.append(text)
        raise AdapterError("模拟审查节点失败")


def test_workflow_resume_from_review_checkpoint(tmp_path: Path) -> None:
    import json

    store = Store(tmp_path / "workflow.db")
    planner = ScriptedAdapter("planner", ["任务方案"])
    worker = ScriptedAdapter("worker", ["执行完成"])
    reviewer = FailingReviewer("reviewer", [])
    parent = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="检查代码",
    )

    async def fail_run() -> None:
        try:
            await run_collaboration(
                parent, planner="planner", worker="worker", reviewer="reviewer",
                max_rounds=2, goal="检查代码",
            )
        except AdapterError:
            pass
        finally:
            await parent.close()

    run(fail_run())
    parent_run = store.get_run(parent.run_id)
    assert parent_run.status is RunStatus.FAILED
    workflow = parent_run.metadata["workflow"]
    assert workflow["stage"] == "review"
    assert workflow["plan"] == "任务方案"
    assert workflow["work"] == "执行完成"

    approved = json.dumps({
        "decision": "approved", "summary": "ok", "findings": [],
        "evidence": ["reviewed"], "confidence": 0.95,
    })
    new_planner = ScriptedAdapter("planner", ["不应调用"])
    new_worker = ScriptedAdapter("worker", ["不应调用"])
    new_reviewer = ScriptedAdapter("reviewer", [approved])
    child = Conversation(
        store,
        {"planner": new_planner, "worker": new_worker, "reviewer": new_reviewer},
        goal="检查代码",
    )
    child.store.update_run(child.run_id, metadata={
        **child.run.metadata,
        "parent_run_id": parent.run_id,
        "workflow": {**workflow, "parent_run_id": parent.run_id},
    })
    child._refresh()

    async def resume_run() -> dict:
        try:
            return await run_collaboration(
                child, planner="planner", worker="worker", reviewer="reviewer",
                max_rounds=2, goal="检查代码",
            )
        finally:
            await child.close()

    result = run(resume_run())
    assert result["approved"] is True
    assert new_planner.calls == []
    assert new_worker.calls == []
    assert len(new_reviewer.calls) == 1
    child_run = store.get_run(child.run_id)
    assert child_run.status is RunStatus.COMPLETED
    assert child_run.metadata["workflow"]["stage"] == "done"
    store.close()

class BlockingWorker(ScriptedAdapter):
    async def wait_response(self, ref, *, timeout=None):
        import asyncio
        await asyncio.Event().wait()


def test_cancelled_run_is_marked_cancelled(tmp_path: Path) -> None:
    import asyncio

    store = Store(tmp_path / "cancel.db")
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    adapters = {
        "planner": ScriptedAdapter("planner", ["任务方案"]),
        "worker": BlockingWorker("worker", ["不会返回"]),
        "reviewer": ScriptedAdapter("reviewer", [approved]),
    }
    conversation = Conversation(store, adapters, goal="取消测试")

    async def scenario() -> None:
        task = asyncio.create_task(run_collaboration(
            conversation, planner="planner", worker="worker", reviewer="reviewer",
            max_rounds=1, goal="取消测试",
        ))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await conversation.close()

    run(scenario())
    stored = store.get_run(conversation.run_id)
    assert stored.status is RunStatus.CANCELLED
    assert stored.phase is RunPhase.CANCELLED
    assert stored.metadata["workflow"]["stage"] == "cancelled"
    messages = store.list_messages(conversation.run_id)
    worker_messages = [m for m in messages if m.to_agent == "worker"]
    assert worker_messages and worker_messages[0].status is MessageStatus.CANCELLED
    worker_steps = [s for s in store.list_steps(conversation.run_id) if s.role == "worker"]
    assert worker_steps and worker_steps[0].state is StepState.CANCELLED
    store.close()

class PayloadFailPlanner(ScriptedAdapter):
    async def send_message(self, session_id, text, *, timeout=None):
        if "ImplementationContract" in text:
            self.calls.append(text)
            raise AdapterError(
                "WorkBuddy IPC 错误（E_PAYLOAD_TOO_LARGE）：inline limit 655360"
            )
        return await super().send_message(session_id, text, timeout=timeout)


def test_clip_middle_keeps_head_tail_and_reports_omitted_bytes() -> None:
    from agentorchestrator.orchestrator.engine import _clip_middle

    text = "HEAD-" + ("x" * 1000) + "-TAIL"
    clipped = _clip_middle(text, 80)
    assert clipped.startswith("HEAD-")
    assert clipped.endswith("-TAIL")
    assert "中间省略" in clipped
    assert "bytes" in clipped
    assert len(clipped) < len(text)
    assert _clip_middle("short", 80) == "short"


def test_discussion_without_consensus_blocks_before_worker(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["初始方案", "未生效契约"])
    discussant = ScriptedAdapter("discussant", ["仍有分歧\nCONSENSUS: NO"])
    worker = ScriptedAdapter("worker", ["不应执行"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant,
         "worker": worker, "reviewer": reviewer},
        goal="未收敛",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="未收敛",
        discussion=True, discussant="discussant",
        min_discussion_rounds=1, max_discussion_rounds=1,
    ))

    assert result["approved"] is False
    assert "未收敛" in result["error"]
    assert worker.calls == []
    assert len(planner.calls) == 1  # 未收敛早退，不再调用 Planner 生成契约
    assert "CONSENSUS: NO" in conversation.get_workflow()["plan"]


def test_discussion_contract_falls_back_when_workbuddy_payload_too_large(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = PayloadFailPlanner("planner", ["初始方案"])
    discussant = ScriptedAdapter("discussant", ["质疑\nCONSENSUS: YES"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant,
         "worker": worker, "reviewer": reviewer},
        goal="降级契约",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="降级契约",
        discussion=True, discussant="discussant",
        min_discussion_rounds=1, max_discussion_rounds=1,
    ))

    workflow = conversation.get_workflow()
    assert result["approved"] is True
    assert workflow["discussion"]["contract_fallback"] is True
    assert "自动降级" in workflow["plan"]

def test_analysis_only_prompts_do_not_require_implementation(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["分析方案"])
    worker = ScriptedAdapter("worker", ["1. [玩法] 要点 — index.html:1 — 建议"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="讨论并列出改进要点",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="讨论并列出改进要点", analysis_only=True,
    ))

    assert result["approved"] is True
    assert "只要求分析" in planner.calls[0]
    assert "只读分析执行者" in worker.calls[0]
    assert "不要要求修改代码" in reviewer.calls[0]


def test_analysis_discussion_uses_read_only_prompts(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["只读分析计划", "AnalysisBrief 分析纲要"])
    discussant = ScriptedAdapter("discussant", ["质疑\nCONSENSUS: YES"])
    worker = ScriptedAdapter("worker", ["1. [玩法] 要点 — index.html:1 — 建议"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant,
         "worker": worker, "reviewer": reviewer},
        goal="审查游戏画面改进点",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="审查游戏画面改进点", analysis_only=True,
        discussion=True, discussant="discussant",
        min_discussion_rounds=1, max_discussion_rounds=1,
    ))

    workflow = conversation.get_workflow()
    assert result["approved"] is True
    assert "只读分析前的讨论" in planner.calls[0]
    assert "AnalysisBrief" in planner.calls[1]
    assert "独立分析审查者" in discussant.calls[0]
    assert "不要要求修改代码或实施" in discussant.calls[0]
    assert workflow["discussion"]["mode"] == "analysis"
    assert workflow["plan"].startswith("AnalysisBrief 分析纲要")


def test_min_rounds_forces_extra_review_after_approval(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["方案"])
    worker = ScriptedAdapter("worker", ["第一轮完成", "第二轮完善"])
    reviewer = ScriptedAdapter("reviewer", [approved, approved])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="至少两轮审查",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=2, min_rounds=2, goal="至少两轮审查",
    ))

    assert result["approved"] is True
    assert result["rounds"] == 2
    assert result["work"] == "第二轮完善"
    assert len(worker.calls) == 2
    assert len(reviewer.calls) == 2
    assert "按设置至少需要审查 2 轮" in worker.calls[1]
    assert conversation.get_workflow()["round"] == 2


def test_discussion_two_rounds_revises_and_passes_last_critique_to_contract(
    store: Store,
) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["初始方案 v1", "修订方案 v2", "最终实施契约"])
    discussant = ScriptedAdapter(
        "discussant",
        [
            "第一轮发现：必须补充回滚策略。\nCONSENSUS: NO",
            "第二轮确认：回滚策略已补齐，但需保留灰度限制。\nCONSENSUS: YES",
        ],
    )
    worker = ScriptedAdapter("worker", ["按契约完成"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant,
         "worker": worker, "reviewer": reviewer},
        goal="多轮讨论后实施",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="多轮讨论后实施",
        discussion=True, discussant="discussant",
        min_discussion_rounds=2, max_discussion_rounds=3,
    ))

    workflow = conversation.get_workflow()
    discussion = workflow["discussion"]
    assert result["approved"] is True
    assert len(planner.calls) == 3
    assert len(discussant.calls) == 2
    assert "回滚策略" in planner.calls[1]
    assert "初始方案 v1" in discussant.calls[0]
    assert "修订方案 v2" in discussant.calls[1]
    assert "修订方案 v2" in planner.calls[2]
    assert "灰度限制" in planner.calls[2]
    assert "最后一轮质疑" in planner.calls[2]
    assert "最终实施契约" in worker.calls[0]
    assert discussion["rounds"] == 2
    assert discussion["converged"] is True
    assert discussion["awaiting"] == "complete"
    assert len(discussion["history"]) == 2
    assert discussion["history"][0]["consensus"] is False
    assert discussion["history"][0]["converged"] is False
    assert discussion["history"][1]["consensus"] is True
    assert discussion["history"][1]["converged"] is True
    assert discussion["history"][0]["critique_message_id"]
    assert discussion["history"][1]["proposal_message_id"]
    events = {event.event_type for event in store.list_events(conversation.run_id)}
    for expected in (
        "workflow_discussion_proposal_1",
        "workflow_discussion_critique_1",
        "workflow_discussion_proposal_2",
        "workflow_discussion_critique_2",
        "workflow_discussion_contract",
    ):
        assert expected in events


def test_discussion_rejects_consensus_yes_in_body_when_last_line_no(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["初始方案", "未生效契约"])
    discussant = ScriptedAdapter(
        "discussant",
        ["正文示例 CONSENSUS: YES 只是引用。\n仍有重大问题。\nCONSENSUS: NO"],
    )
    worker = ScriptedAdapter("worker", ["不应执行"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant,
         "worker": worker, "reviewer": reviewer},
        goal="严格共识解析",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="严格共识解析",
        discussion=True, discussant="discussant",
        min_discussion_rounds=1, max_discussion_rounds=1,
    ))

    assert result["approved"] is False
    assert "未收敛" in result["error"]
    assert worker.calls == []
    assert conversation.get_workflow()["plan"].endswith("CONSENSUS: NO")


def test_discussion_missing_discussant_fails_instead_of_skipping(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["不应生成方案"])
    worker = ScriptedAdapter("worker", ["不应执行"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "worker": worker, "reviewer": reviewer},
        goal="讨论缺少 discussant",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="讨论缺少 discussant",
        discussion=True,
    ))

    assert result["approved"] is False
    assert "Discussant" in result["error"]
    assert planner.calls == []
    assert worker.calls == []
    workflow = conversation.get_workflow()
    assert workflow["error"] == "discussion_discussant_unavailable"
    assert workflow["stage"] == "failed"


def test_discussion_resumes_pending_proposal_from_checkpoint(store: Store) -> None:
    planner = ScriptedAdapter("planner", ["实施契约"])
    discussant = ScriptedAdapter("discussant", ["基于已保存方案确认。\nCONSENSUS: YES"])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant},
        goal="恢复讨论",
    )
    state = {
        "enabled": True,
        "rounds": 0,
        "converged": None,
        "pending_round": 1,
        "pending_proposal": "已保存的初始方案",
        "pending_proposal_message_id": "msg-a1",
        "history": [],
    }
    checkpoints: list[str] = []

    def checkpoint(saved: dict, event_type: str) -> None:
        checkpoints.append(event_type)
        assert saved["pending_proposal"] or saved["awaiting"] in ("contract", "complete")

    contract, info = run(_run_discussion(
        conversation, planner="planner", discussant="discussant",
        goal="恢复讨论", workspace_context="", inherited_block="",
        min_rounds=1, max_rounds=1, timeout=None,
        state=state, checkpoint=checkpoint,
    ))

    assert contract.startswith("实施契约")
    assert len(discussant.calls) == 1
    assert "已保存的初始方案" in discussant.calls[0]
    assert len(planner.calls) == 1
    assert "已保存的初始方案" in planner.calls[0]
    assert info["rounds"] == 1
    assert info["converged"] is True
    assert state["history"][0]["proposal_message_id"] == "msg-a1"
    assert "workflow_discussion_critique_1" in checkpoints
    assert "workflow_discussion_contract" in checkpoints


def test_discussion_does_not_resend_unknown_pending_message(store: Store) -> None:
    planner = ScriptedAdapter("planner", ["不应调用"])
    discussant = ScriptedAdapter("discussant", ["不应调用"])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant},
        goal="未知讨论消息",
    )
    old = store.create_run("旧讨论")
    pending = Message(
        run_id=old.run_id, from_agent="orchestrator", to_agent="discussant",
        content="旧质疑请求", status=MessageStatus.UNKNOWN, provider="opencode",
        provider_message_id="remote-discussion-1", dedupe_key="old",
    )
    store.save_message(pending)
    state = {
        "enabled": True, "rounds": 0, "converged": None,
        "pending_round": 1, "pending_proposal": "已保存方案",
        "pending_proposal_message_id": "msg-a",
        "pending_kind": "critique", "pending_agent": "discussant",
        "pending_message_id": pending.message_id, "history": [],
    }

    with pytest.raises(AdapterError, match="尚未确认结果"):
        run(_run_discussion(
            conversation, planner="planner", discussant="discussant",
            goal="未知讨论消息", workspace_context="", inherited_block="",
            min_rounds=1, max_rounds=1, timeout=None, state=state,
        ))

    assert planner.calls == []
    assert discussant.calls == []
    assert state["pending_message_id"] == pending.message_id


def test_discussion_missing_pending_message_fails_closed(store: Store) -> None:
    planner = ScriptedAdapter("planner", ["不应调用"])
    discussant = ScriptedAdapter("discussant", ["不应调用"])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant},
        goal="缺失消息",
    )
    state = {
        "enabled": True, "rounds": 0, "converged": None,
        "pending_round": 1, "pending_proposal": "已保存方案",
        "pending_proposal_message_id": "msg-a",
        "pending_kind": "critique", "pending_agent": "discussant",
        "pending_message_id": "msg_missing", "history": [],
    }

    with pytest.raises(AdapterError, match="引用的消息不存在"):
        run(_run_discussion(
            conversation, planner="planner", discussant="discussant",
            goal="缺失消息", workspace_context="", inherited_block="",
            min_rounds=1, max_rounds=1, timeout=None, state=state,
        ))

    assert planner.calls == []
    assert discussant.calls == []
    assert state["pending_message_id"] == "msg_missing"


def test_discussion_uses_recovered_pending_reply_without_resending(store: Store) -> None:
    old = store.create_run("旧讨论")
    pending = Message(
        run_id=old.run_id, from_agent="orchestrator", to_agent="discussant",
        content="旧质疑请求", status=MessageStatus.ACKNOWLEDGED, provider="opencode",
        provider_message_id="remote-discussion-1", dedupe_key="old",
    )
    store.save_message(pending)
    recovered_reply = Message(
        run_id=old.run_id, from_agent="discussant", to_agent="orchestrator",
        content="恢复的质疑：必须保留回滚策略。\nCONSENSUS: YES",
        status=MessageStatus.COMPLETED, reply_to=pending.message_id,
    )
    store.complete_exchange(
        outgoing_message_id=pending.message_id, reply=recovered_reply,
        step_id=None, run_id=old.run_id, current_turn=0,
    )

    planner = ScriptedAdapter("planner", ["最终契约"])
    discussant = ScriptedAdapter("discussant", ["不应重发"])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant},
        goal="恢复讨论回复",
    )
    state = {
        "enabled": True, "rounds": 0, "converged": None,
        "pending_round": 1, "pending_proposal": "已保存方案",
        "pending_proposal_message_id": "msg-a",
        "pending_kind": "critique", "pending_agent": "discussant",
        "pending_message_id": pending.message_id, "history": [],
    }

    contract, info = run(_run_discussion(
        conversation, planner="planner", discussant="discussant",
        goal="恢复讨论回复", workspace_context="", inherited_block="",
        min_rounds=1, max_rounds=1, timeout=None, state=state,
    ))

    assert contract.startswith("最终契约")
    assert discussant.calls == []
    assert len(planner.calls) == 1
    assert "恢复的质疑" in planner.calls[0]
    assert "已保存方案" in planner.calls[0]
    assert info["rounds"] == 1
    assert info["converged"] is True
    assert state["history"][0]["critique_message_id"] == recovered_reply.message_id
    assert state["pending_message_id"] == ""
    assert state["awaiting"] == "complete"


def test_discussion_retries_failed_pending_message(store: Store) -> None:
    old = store.create_run("旧讨论")
    failed = Message(
        run_id=old.run_id, from_agent="orchestrator", to_agent="discussant",
        content="旧质疑请求", status=MessageStatus.FAILED, provider="opencode",
        error="mock send failed", dedupe_key="old",
    )
    store.save_message(failed)
    planner = ScriptedAdapter("planner", ["最终契约"])
    discussant = ScriptedAdapter("discussant", ["重试成功\nCONSENSUS: YES"])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant},
        goal="重试讨论",
    )
    state = {
        "enabled": True, "rounds": 0, "converged": None,
        "pending_round": 1, "pending_proposal": "已保存方案",
        "pending_proposal_message_id": "msg-a",
        "pending_kind": "critique", "pending_agent": "discussant",
        "pending_message_id": failed.message_id, "history": [],
    }

    contract, info = run(_run_discussion(
        conversation, planner="planner", discussant="discussant",
        goal="重试讨论", workspace_context="", inherited_block="",
        min_rounds=1, max_rounds=1, timeout=None, state=state,
    ))

    assert contract.startswith("最终契约")
    assert len(discussant.calls) == 1
    assert info["converged"] is True
    assert state["history"][0]["critique_message_id"]


class RecoverReplyAdapter(ScriptedAdapter):
    async def recover_reply(self, session_id: str, ref: MessageRef) -> AgentReply | None:
        return AgentReply(
            session_id=session_id,
            text="恢复的讨论质疑\nCONSENSUS: YES",
            provider_message_id="remote-reply-1",
        )


def test_resume_backfills_recovered_discussion_reply_into_workflow(store: Store) -> None:
    parent = store.create_run("恢复讨论消息")
    outgoing = Message(
        run_id=parent.run_id, from_agent="orchestrator", to_agent="discussant",
        content="旧质疑请求", status=MessageStatus.UNKNOWN, provider="opencode",
        provider_session_id="ses-discuss", provider_message_id="remote-1",
        dedupe_key="discussion-pending",
    )
    store.save_message(outgoing)
    store.update_run(
        parent.run_id, status=RunStatus.FAILED, phase=RunPhase.FAILED,
        metadata={"workflow": {
            "stage": "plan", "round": 0,
            "discussion": {
                "enabled": True, "awaiting": "critique", "pending_round": 1,
                "pending_proposal": "已保存方案", "pending_kind": "critique",
                "pending_agent": "discussant",
                "pending_message_id": outgoing.message_id,
                "history": [],
            },
        }},
    )
    store.upsert_binding(SessionBinding(
        run_id=parent.run_id, agent="discussant", provider="opencode",
        provider_session_id="ses-discuss",
    ))
    conversation = Conversation(
        store, {"discussant": RecoverReplyAdapter("discussant", [])},
        run_id=parent.run_id,
    )

    results = run(conversation.resume())

    assert results[0]["action"] == "recovered"
    discussion = conversation.get_workflow()["discussion"]
    assert discussion["pending_message_id"] == outgoing.message_id
    assert discussion["pending_reply_status"] == "completed"
    assert "恢复的讨论质疑" in discussion["pending_reply_text"]
    assert discussion["pending_reply_text"].endswith("CONSENSUS: YES")
    assert discussion["pending_reply_message_id"]


def test_workflow_resumes_discussion_from_saved_state(store: Store) -> None:
    approved = '{"decision":"approved","summary":"ok","evidence":["e"],"confidence":0.9}'
    planner = ScriptedAdapter("planner", ["实施契约"])
    discussant = ScriptedAdapter("discussant", ["基于检查点确认。\nCONSENSUS: YES"])
    worker = ScriptedAdapter("worker", ["完成"])
    reviewer = ScriptedAdapter("reviewer", [approved])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant,
         "worker": worker, "reviewer": reviewer},
        goal="从讨论检查点继续",
    )
    conversation.save_workflow(
        {
            "goal": "从讨论检查点继续", "planner": "planner", "worker": "worker",
            "reviewer": "reviewer", "max_rounds": 1, "min_rounds": 1,
            "workspace": None, "stage": "plan", "round": 0, "plan": "",
            "work": "", "issues": "", "notes": "", "review": "",
            "review_result": None, "read_only": False, "verification": None,
            "discussion": {
                "enabled": True, "rounds": 0, "converged": None,
                "pending_round": 1, "pending_proposal": "检查点中的初始方案",
                "pending_proposal_message_id": "msg-pending",
                "history": [],
            },
            "requirements": {}, "analysis_only": False,
        },
        event_type="workflow_created",
    )

    result = run(run_collaboration(
        conversation, planner="planner", worker="worker", reviewer="reviewer",
        max_rounds=1, goal="从讨论检查点继续",
        discussion=True, discussant="discussant",
        min_discussion_rounds=1, max_discussion_rounds=1,
    ))

    discussion = conversation.get_workflow()["discussion"]
    assert result["approved"] is True
    assert len(discussant.calls) == 1
    assert "检查点中的初始方案" in discussant.calls[0]
    assert len(planner.calls) == 1
    assert "检查点中的初始方案" in planner.calls[0]
    assert discussion["done"] is True
    assert discussion["rounds"] == 1
    assert discussion["history"][0]["proposal_message_id"] == "msg-pending"


def test_discussion_round_parameters_are_not_silently_adjusted(store: Store) -> None:
    planner = ScriptedAdapter("planner", ["方案"])
    discussant = ScriptedAdapter("discussant", ["质疑\nCONSENSUS: YES"])
    conversation = Conversation(
        store,
        {"planner": planner, "discussant": discussant},
        goal="非法轮数",
    )

    with pytest.raises(ValueError, match="最少讨论轮数"):
        run(run_collaboration(
            conversation, planner="planner", worker="planner",
            max_rounds=1, goal="非法轮数",
            discussion=True, discussant="discussant",
            min_discussion_rounds=3, max_discussion_rounds=2,
        ))
    assert planner.calls == []
    assert discussant.calls == []
