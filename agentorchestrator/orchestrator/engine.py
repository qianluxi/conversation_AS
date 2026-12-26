from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..adapters.base import (
    AdapterError,
    AdapterTimeout,
    AdapterUncertain,
    AgentAdapter,
    AgentReply,
    MessageRef,
)
from ..messaging.schema import (
    TERMINAL_PHASES,
    Message,
    MessageStatus,
    RunPhase,
    RunStatus,
    SessionBinding,
    Step,
    StepState,
    utc_now,
)
from ..evaluation import (
    EvaluationSettings,
    ProductEvaluationResult,
    evaluation_guidance,
    evaluation_prompt,
    evaluation_required,
    resolve_evaluation_profile,
    review_cites_evaluation,
    run_product_evaluation,
)
from ..review import REVIEW_CONTRACT, ReviewParseError, ReviewResult, parse_review_result, review_as_prompt
from ..storage.database import Store
from ..verification import capture_workspace, verification_prompt, workspace_changed

log = logging.getLogger(__name__)


def _session_binding_key(
    agent: str, role: str, store: Store | None = None, run_id: str | None = None,
) -> str:
    """共享同一 Agent 配置时，Reviewer 使用独立会话，避免复用 Planner/Worker 上下文。"""
    if role != "reviewer":
        return agent
    if store is None or run_id is None:
        return agent
    existing = store.get_binding(run_id, agent)
    if existing is None:
        return agent
    if (existing.metadata or {}).get("role") == "reviewer":
        return agent
    return f"{agent}:reviewer"


class Conversation:
    """协调器核心：run 状态机、agent 会话映射、消息与步骤持久化。"""

    def __init__(self, store: Store, adapters: dict[str, AgentAdapter], *,
                 goal: str = "", run_id: str | None = None) -> None:
        self.store = store
        self.adapters = adapters
        if run_id is None:
            self.run = store.create_run(goal=goal)
            store.append_event(self.run.run_id, "run_created", RunPhase.CREATED,
                               payload={"goal": goal})
        else:
            existing = store.get_run(run_id)
            if existing is None:
                raise KeyError(f"未知 run_id: {run_id}")
            self.run = existing
            if existing.phase is not RunPhase.COMPLETED and existing.status is RunStatus.RUNNING:
                store.append_event(run_id, "run_loaded", existing.phase)
        self.turn = self.run.current_turn

    @property
    def run_id(self) -> str:
        return self.run.run_id

    # ---- state machine ----------------------------------------------------

    def _refresh(self) -> None:
        latest = self.store.get_run(self.run_id)
        if latest is not None:
            self.run = latest
            self.turn = latest.current_turn

    def event(self, event_type: str, *, step_id: str | None = None,
              payload: dict[str, Any] | None = None,
              phase: RunPhase | None = None) -> None:
        self.store.append_event(self.run_id, event_type, phase or self.run.phase,
                                step_id=step_id, payload=payload or {})

    def set_phase(self, phase: RunPhase, *, event_type: str = "phase_changed",
                  payload: dict[str, Any] | None = None) -> None:
        if self.run.phase is phase:
            return
        self.run = self.store.transition_run(
            self.run_id, phase=phase, current_turn=self.turn,
            event_type=event_type, payload=payload or {"phase": phase.value},
        )
        self.turn = self.run.current_turn

    def finish(self, status: RunStatus, phase: RunPhase,
               metadata: dict[str, Any] | None = None) -> None:
        patch = {**(metadata or {}), "finished_at": utc_now().isoformat()}
        self.run = self.store.transition_run(
            self.run_id, status=status, phase=phase, current_turn=self.turn,
            metadata_patch=patch, event_type=f"run_{status.value}",
            payload=metadata or {},
        )
        self.turn = self.run.current_turn

    # ---- agents -----------------------------------------------------------

    def adapter(self, name: str) -> AgentAdapter:
        try:
            return self.adapters[name]
        except KeyError:
            raise KeyError(
                f"未配置 agent: {name}（可选：{', '.join(self.adapters) or '无'}）"
            ) from None

    async def session_for(self, agent: str, *, binding_key: str | None = None,
                          role: str | None = None) -> SessionBinding:
        key = binding_key or agent
        binding = self.store.get_binding(self.run_id, key)
        if binding is not None:
            return binding
        adapter = self.adapter(agent)
        provider_session_id = await adapter.create_session(self.run_id)
        binding = SessionBinding(
            run_id=self.run_id, agent=key, provider=adapter.kind,
            provider_session_id=provider_session_id,
            metadata={"role": role} if role else {},
        )
        self.store.upsert_binding(binding)
        self.event("session_created", payload={
            "agent": key, "adapter_agent": agent, "provider": adapter.kind,
            "provider_session_id": provider_session_id,
        })
        return binding

    # ---- messaging --------------------------------------------------------

    async def ask(self, agent: str, text: str, *, to_agent: str = "orchestrator",
                  turn_id: int | None = None, dedupe_key: str | None = None,
                  timeout: float | None = None, role: str = "worker",
                  phase: RunPhase | None = None,
                  on_created: Callable[[Message], None] | None = None) -> AgentReply:
        adapter = self.adapter(agent)

        if dedupe_key:
            existing = self.store.find_by_dedupe(self.run_id, dedupe_key)
            if existing is not None:
                reply = self.store.find_reply(existing.message_id)
                if reply is None and existing.status is MessageStatus.FAILED:
                    self._refresh()
                    if (self.run.status is not RunStatus.RUNNING
                            or self.run.phase in TERMINAL_PHASES):
                        raise RuntimeError(
                            "当前 run 已结束，不能重试 FAILED 消息；请新建 run。"
                        )
                    binding = await self.session_for(
                        agent,
                        binding_key=_session_binding_key(agent, role, self.store, self.run_id),
                        role=role,
                    )
                    self.store.update_message(existing.message_id,
                                              status=MessageStatus.CREATED, error=None)
                    existing.status = MessageStatus.CREATED
                    step_id = (existing.metadata or {}).get("step_id")
                    step = self.store.get_step(step_id) if step_id else None
                    if step is None:
                        step = Step(run_id=self.run_id, turn_id=existing.turn_id,
                                    agent=agent, role=role)
                        self.store.create_step(step)
                    self.store.update_step(step.step_id, state=StepState.RUNNING,
                                           attempt=step.attempt + 1, error=None,
                                           finished_at=None)
                    self.event("message_retry", step_id=step.step_id,
                               payload={"message_id": existing.message_id})
                    if on_created is not None:
                        on_created(existing)
                    return await self._dispatch_guarded(existing, binding, adapter, step, timeout)
                if reply is None:
                    raise RuntimeError(
                        f"幂等键 {dedupe_key} 命中的消息状态为 {existing.status.value}，"
                        "尚未得到回复。请先运行 `resume` 核对外部状态，不要重复提交。"
                    )
                return AgentReply(
                    session_id=existing.provider_session_id or "",
                    text=reply.content,
                    provider_message_id=reply.provider_message_id,
                    metadata={"deduplicated": True, "stored_message_id": reply.message_id,
                              **reply.metadata},
                )

        self._refresh()
        if self.run.status is not RunStatus.RUNNING or self.run.phase in TERMINAL_PHASES:
            raise RuntimeError(
                f"run {self.run_id} 已结束（status={self.run.status.value}, "
                f"phase={self.run.phase.value}），不能继续发送消息。"
            )
        if (getattr(adapter, "requires_global_remote_gate", False)
                or adapter.kind == "workbuddy_local"):
            pending = self.store.list_unfinished(provider=adapter.kind)
            if pending:
                sample = ", ".join(
                    f"{item.run_id}/{item.message_id}={item.status.value}"
                    for item in pending[:3]
                )
                raise AdapterError(
                    "WorkBuddy 本地助理存在未确认的远端任务，已禁止新消息："
                    f"{sample}。请先运行 `resume` 核对，或 `release` 人工解除。"
                )

        if phase is not None:
            self.set_phase(phase)

        binding_key = _session_binding_key(agent, role, self.store, self.run_id)
        binding = await self.session_for(agent, binding_key=binding_key, role=role)
        turn = self.turn if turn_id is None else turn_id
        step = Step(run_id=self.run_id, turn_id=turn, agent=agent, role=role)
        self.store.create_step(step)
        outgoing = Message(
            run_id=self.run_id, turn_id=turn, from_agent="orchestrator", to_agent=agent,
            content=text, status=MessageStatus.CREATED, provider=adapter.kind,
            provider_session_id=binding.provider_session_id, dedupe_key=dedupe_key,
            metadata={"step_id": step.step_id, "role": role, "session_key": binding_key},
        )
        self.store.save_message(outgoing)
        self.store.update_step(step.step_id, input_message_id=outgoing.message_id)
        self.store.start_step(step.step_id)
        self.event("step_started", step_id=step.step_id, payload={
            "agent": agent, "turn_id": turn, "role": role,
        })
        if on_created is not None:
            on_created(outgoing)
        return await self._dispatch_guarded(outgoing, binding, adapter, step, timeout)

    async def _dispatch_guarded(self, outgoing: Message, binding: SessionBinding,
                                adapter: AgentAdapter, step: Step | None,
                                timeout: float | None) -> AgentReply:
        try:
            return await self._dispatch(outgoing, binding, adapter, step, timeout)
        except asyncio.CancelledError:
            self.store.update_message(
                outgoing.message_id, status=MessageStatus.CANCELLED, error="cancelled",
            )
            if step is not None:
                self.store.finish_step(step.step_id, StepState.CANCELLED, error="cancelled")
                self.event("step_failed", step_id=step.step_id,
                           payload={"message_id": outgoing.message_id,
                                    "error_type": "cancelled"})
            self.event("message_cancelled", step_id=step.step_id if step else None,
                       payload={"message_id": outgoing.message_id})
            raise

    async def _dispatch(self, outgoing: Message, binding: SessionBinding,
                        adapter: AgentAdapter, step: Step | None,
                        timeout: float | None) -> AgentReply:
        attempt = outgoing.attempt + 1
        self.store.update_message(
            outgoing.message_id, status=MessageStatus.SENDING, attempt=attempt,
            last_attempt_at=utc_now(), error=None,
        )
        self.event("message_sending", step_id=step.step_id if step else None,
                   payload={"message_id": outgoing.message_id, "attempt": attempt})

        try:
            ref = await adapter.send_message(
                binding.provider_session_id, outgoing.content, timeout=timeout,
            )
        except (AdapterTimeout, AdapterUncertain) as exc:
            self._mark_unknown(outgoing, step, exc, phase="send_uncertain")
            raise
        except AdapterError as exc:
            self._mark_failed(outgoing, step, exc, phase="send_failed")
            raise

        metadata = {**outgoing.metadata, "ref": ref.metadata}
        self.store.update_message(
            outgoing.message_id, status=MessageStatus.ACKNOWLEDGED,
            provider_message_id=ref.message_id, metadata=metadata,
        )
        self.event("message_acknowledged", step_id=step.step_id if step else None,
                   payload={"message_id": outgoing.message_id,
                            "provider_message_id": ref.message_id})

        try:
            reply = await adapter.wait_response(ref, timeout=timeout)
        except AdapterTimeout as exc:
            self._mark_unknown(outgoing, step, exc, phase="wait_timeout")
            raise
        except AdapterError as exc:
            self._mark_unknown(outgoing, step, exc, phase="wait_error")
            raise

        return self._complete(outgoing, reply, binding, step)

    def _latest_message_metadata(self, outgoing: Message) -> dict[str, Any]:
        stored = self.store.get_message(outgoing.message_id)
        if stored is not None:
            return dict(stored.metadata or {})
        return dict(outgoing.metadata or {})

    def _mark_unknown(self, outgoing: Message, step: Step | None,
                      exc: Exception, *, phase: str) -> None:
        fields: dict[str, Any] = {
            "status": MessageStatus.UNKNOWN,
            "error": str(exc),
        }
        error_payload = getattr(exc, "payload", None)
        if error_payload is not None:
            fields["metadata"] = {
                **self._latest_message_metadata(outgoing),
                "error_payload": error_payload,
            }
        self.store.update_message(outgoing.message_id, **fields)
        if step is not None:
            self.store.finish_step(step.step_id, StepState.FAILED, error=str(exc))
            self.event("step_failed", step_id=step.step_id,
                       payload={"message_id": outgoing.message_id, "error_type": phase})
        self.event("message_unknown", step_id=step.step_id if step else None, payload={
            "message_id": outgoing.message_id, "error_type": phase, "error": str(exc),
        })

    def _mark_failed(self, outgoing: Message, step: Step | None,
                     exc: Exception, *, phase: str) -> None:
        fields: dict[str, Any] = {
            "status": MessageStatus.FAILED,
            "error": str(exc),
        }
        error_payload = getattr(exc, "payload", None)
        if error_payload is not None:
            fields["metadata"] = {
                **self._latest_message_metadata(outgoing),
                "error_payload": error_payload,
            }
        self.store.update_message(outgoing.message_id, **fields)
        if step is not None:
            self.store.finish_step(step.step_id, StepState.FAILED, error=str(exc))
            self.event("step_failed", step_id=step.step_id,
                       payload={"message_id": outgoing.message_id, "error_type": phase})
        self.event("message_failed", step_id=step.step_id if step else None, payload={
            "message_id": outgoing.message_id, "error_type": phase, "error": str(exc),
        })

    def _complete(self, outgoing: Message, reply: AgentReply, binding: SessionBinding,
                  step: Step | None) -> AgentReply:
        reply_metadata: dict[str, Any] = {
            "stop_reason": reply.stop_reason,
            "usage": reply.usage,
        }
        if reply.metadata:
            reply_metadata["adapter"] = reply.metadata
        reply_message = Message(
            run_id=self.run_id, turn_id=outgoing.turn_id, from_agent=outgoing.to_agent,
            to_agent=outgoing.from_agent, content=reply.text,
            status=MessageStatus.COMPLETED, provider=binding.provider,
            provider_session_id=binding.provider_session_id,
            provider_message_id=reply.provider_message_id,
            reply_to=outgoing.message_id,
            metadata=reply_metadata,
        )
        next_turn = max(self.turn, outgoing.turn_id + 1)
        self.store.complete_exchange(
            outgoing_message_id=outgoing.message_id,
            reply=reply_message,
            step_id=step.step_id if step else None,
            run_id=self.run_id,
            current_turn=next_turn,
        )
        self.turn = next_turn
        self._refresh()
        return AgentReply(
            session_id=reply.session_id, text=reply.text,
            provider_message_id=reply.provider_message_id,
            stop_reason=reply.stop_reason, usage=reply.usage,
            metadata={
                **reply.metadata,
                "stored_message_id": reply_message.message_id,
                "step_id": step.step_id if step else None,
            },
        )

    def attach_reply_metadata(self, reply: AgentReply, data: dict[str, Any]) -> None:
        message_id = reply.metadata.get("stored_message_id")
        if not message_id:
            return
        stored = self.store.get_message(message_id)
        if stored is None:
            return
        self.store.update_message(message_id, metadata={**stored.metadata, **data})

    def _record_discussion_recovered(self, outgoing_message_id: str,
                                     reply: AgentReply) -> None:
        workflow = self.get_workflow()
        discussion = workflow.get("discussion")
        if not isinstance(discussion, dict):
            return
        if discussion.get("pending_message_id") != outgoing_message_id:
            return
        reply_id = str((reply.metadata or {}).get("stored_message_id") or "")
        discussion.update(
            pending_reply_message_id=reply_id,
            pending_reply_text=_clip_middle(reply.text, 8000),
            pending_reply_status="completed",
        )
        workflow["discussion"] = discussion
        self.save_workflow(
            workflow, event_type="workflow_discussion_reply_recovered",
        )

    # ---- recovery ---------------------------------------------------------

    def get_workflow(self) -> dict[str, Any]:
        return dict(self.run.metadata.get("workflow") or {})

    def save_workflow(self, workflow: dict[str, Any],
                      *, event_type: str = "workflow_checkpoint") -> None:
        self.store.patch_run_metadata(self.run_id, {"workflow": workflow})
        self._refresh()
        self.event(event_type, payload={
            "stage": workflow.get("stage"),
            "round": workflow.get("round"),
        })

    async def resume(self, *, timeout: float | None = None,
                     allow_resend_unstarted: bool = False) -> list[dict[str, Any]]:
        """核对未完成消息的外部状态；默认绝不重发可能已执行的消息。"""
        self._refresh()
        unfinished = self.store.list_unfinished_messages(self.run_id)
        self._reconcile_steps()
        if not unfinished:
            return []
        if self.run.status is RunStatus.COMPLETED:
            return []
        active = self.run.status is RunStatus.RUNNING
        if active and self.run.phase not in TERMINAL_PHASES:
            self.set_phase(RunPhase.RECOVERING, event_type="run_recovering",
                           payload={"pending": len(unfinished)})
        else:
            self.event("run_recovering", payload={"pending": len(unfinished)})
        results: list[dict[str, Any]] = []
        for message in unfinished:
            adapter = self.adapters.get(message.to_agent)
            binding = self.store.get_binding(self.run_id, message.to_agent)
            if adapter is None or binding is None:
                results.append({"message_id": message.message_id, "action": "skipped",
                                "reason": "adapter_or_session_missing"})
                continue

            step_id = (message.metadata or {}).get("step_id")
            step = self.store.get_step(step_id) if step_id else None

            if not message.provider_message_id:
                if (active and allow_resend_unstarted and message.status in (
                    MessageStatus.CREATED, MessageStatus.PENDING,
                ) and message.attempt == 0):
                    try:
                        if step is not None and step.started_at is None:
                            self.store.start_step(step.step_id)
                        reply = await self._dispatch(message, binding, adapter, step, timeout)
                        results.append({"message_id": message.message_id, "action": "resent",
                                        "text": reply.text})
                    except AdapterError as exc:
                        results.append({"message_id": message.message_id, "action": "error",
                                        "reason": str(exc)})
                else:
                    results.append({"message_id": message.message_id, "action": "unresolved",
                                    "reason": "never_acknowledged"})
                continue

            ref = MessageRef(
                session_id=binding.provider_session_id,
                message_id=message.provider_message_id,
                metadata=(message.metadata or {}).get("ref") or {},
            )
            try:
                reply = await adapter.recover_reply(binding.provider_session_id, ref)
            except Exception as exc:  # noqa: BLE001 - 恢复是尽力而为
                results.append({"message_id": message.message_id, "action": "error",
                                "reason": str(exc)})
                continue
            if reply is None:
                results.append({"message_id": message.message_id, "action": "unresolved",
                                "reason": f"status={message.status.value}"})
                continue
            completed = self._complete(message, reply, binding, step)
            self._record_discussion_recovered(message.message_id, completed)
            self.event("message_recovered", step_id=step_id, payload={
                "message_id": message.message_id, "text": completed.text[:200],
            })
            results.append({"message_id": message.message_id, "action": "recovered",
                            "text": completed.text})
        return results

    async def wait_unknown(self, message_id: str | None = None, *,
                           timeout: float | None = None) -> Message:
        """继续等待一条已标记 UNKNOWN 的消息，不重发、不自动中止远端。"""
        self._refresh()
        if message_id:
            message = self.store.get_message(message_id)
            candidates = [message] if message is not None else []
        else:
            candidates = [
                message for message in self.store.list_unfinished_messages(self.run_id)
                if message.provider_message_id
            ]
        if not candidates:
            raise KeyError("没有可继续等待的未知消息")
        message = candidates[0]
        assert message is not None
        if message.run_id != self.run_id:
            raise ValueError(f"消息 {message.message_id} 不属于 run {self.run_id}")
        if message.status is MessageStatus.COMPLETED:
            return message
        if not message.provider_message_id:
            raise AdapterError("该消息没有远端消息 ID，无法继续等待")
        reply_message = self.store.find_reply(message.message_id)
        if reply_message is not None:
            return message

        adapter = self.adapters.get(message.to_agent)
        binding = self.store.get_binding(self.run_id, message.to_agent)
        if adapter is None or binding is None:
            raise AdapterError("缺少适配器或会话绑定，无法继续等待")

        step_id = (message.metadata or {}).get("step_id")
        step = self.store.get_step(step_id) if step_id else None
        ref = MessageRef(
            session_id=binding.provider_session_id,
            message_id=message.provider_message_id,
            metadata=(message.metadata or {}).get("ref") or {},
        )
        self.event("message_wait_resumed", step_id=step_id,
                   payload={"message_id": message.message_id})
        try:
            reply = await adapter.wait_response(ref, timeout=timeout)
        except AdapterTimeout as exc:
            self.store.update_message(message.message_id, error=str(exc))
            raise
        completed = self._complete(message, reply, binding, step)
        self._record_discussion_recovered(message.message_id, completed)
        self.event("message_recovered", step_id=step_id, payload={
            "message_id": message.message_id, "text": completed.text[:200],
            "action": "continued_wait",
        })
        refreshed = self.store.get_message(message.message_id)
        assert refreshed is not None
        return refreshed

    async def abort_remote(self) -> None:
        """用户明确请求中止时，尽力停止远端执行；不改变本地消息状态。"""
        await self.cancel_inflight()
        self.event("remote_abort_requested", payload={})

    def transcript(self) -> list[Message]:
        return self.store.list_messages(self.run_id)

    async def release(self, message_id: str, *, force: bool = False,
                      timeout: float | None = None) -> Message:
        """人工释放不确定消息：先尽力核对远端，force 时才放弃等待。"""
        message = self.store.get_message(message_id)
        if message is None:
            raise KeyError(f"未知 message_id: {message_id}")
        if message.run_id != self.run_id:
            raise ValueError(f"消息 {message_id} 不属于 run {self.run_id}")
        if message.reply_to is not None:
            raise ValueError("回复消息不能被 release")
        if self.store.find_reply(message_id) is not None:
            raise RuntimeError("该消息已有回复，请使用 resume 完成收尾")
        if message.status in (MessageStatus.COMPLETED, MessageStatus.CANCELLED):
            return message

        adapter = self.adapters.get(message.to_agent)
        binding = self.store.get_binding(self.run_id, message.to_agent)
        if not force:
            if adapter is not None and binding is not None and message.provider_message_id:
                ref = MessageRef(
                    session_id=binding.provider_session_id,
                    message_id=message.provider_message_id,
                    metadata=(message.metadata or {}).get("ref") or {},
                )
                reply = await adapter.recover_reply(binding.provider_session_id, ref)
                if reply is not None:
                    step_id = (message.metadata or {}).get("step_id")
                    step = self.store.get_step(step_id) if step_id else None
                    self._complete(message, reply, binding, step)
                    completed = self.store.get_message(message_id)
                    assert completed is not None
                    return completed
            raise AdapterError(
                "无法确认远端任务是否结束。请先在外部系统确认，"
                "确需放弃时使用 --force 释放（可能丢失上一轮回复）。"
            )

        if adapter is not None:
            release_quarantine = getattr(adapter, "release_quarantine", None)
            if release_quarantine is not None:
                await release_quarantine(force=True,
                                         message_id=message.provider_message_id)
            elif binding is not None:
                try:
                    await adapter.remote_abort(binding.provider_session_id)
                except AdapterError:
                    await adapter.cancel_wait(binding.provider_session_id)
        released = self.store.release_message(
            self.run_id, message_id,
            reason="manual force release（已放弃等待远端结果）",
        )
        self.event("run_released", step_id=(message.metadata or {}).get("step_id"),
                   payload={"message_id": message_id})
        return released

    def _reconcile_steps(self) -> None:
        """修复崩溃窗口：消息已完成/失败，但 step 仍停留在 running。"""
        messages = self.store.list_messages(self.run_id)
        by_step: dict[str, list[Message]] = {}
        for message in messages:
            step_id = (message.metadata or {}).get("step_id")
            if step_id:
                by_step.setdefault(step_id, []).append(message)
        for step in self.store.list_steps(self.run_id):
            if step.state is not StepState.RUNNING:
                continue
            related = [m for m in by_step.get(step.step_id, [])
                       if m.from_agent == "orchestrator"]
            if not related:
                continue
            message = related[-1]
            if message.status is MessageStatus.COMPLETED:
                reply = self.store.find_reply(message.message_id)
                if reply is None:
                    self.store.finish_step(
                        step.step_id, StepState.FAILED,
                        error="reply_missing：消息标记完成但回复不存在（历史不一致）",
                    )
                    self.event("step_reconciled", step_id=step.step_id,
                               payload={"state": "failed", "reason": "reply_missing"})
                    continue
                self.store.finish_step(
                    step.step_id, StepState.COMPLETED,
                    output_message_id=reply.message_id,
                )
                self.event("step_reconciled", step_id=step.step_id,
                           payload={"state": "completed"})
            elif message.status in (MessageStatus.FAILED, MessageStatus.UNKNOWN):
                self.store.finish_step(step.step_id, StepState.FAILED, error=message.error)
                self.event("step_reconciled", step_id=step.step_id,
                           payload={"state": "failed"})

    async def cancel_inflight(self) -> None:
        """尽力中止该 run 在各 Agent 上的当前执行（不改变本地 run 状态）。"""
        for agent, adapter in self.adapters.items():
            binding = self.store.get_binding(self.run_id, agent)
            if binding is None:
                continue
            try:
                await adapter.remote_abort(binding.provider_session_id)
            except AdapterError:
                try:
                    await adapter.cancel_wait(binding.provider_session_id)
                except Exception:  # noqa: BLE001
                    pass

    async def close(self) -> None:
        seen: set[int] = set()
        for adapter in self.adapters.values():
            if id(adapter) in seen:
                continue
            seen.add(id(adapter))
            await adapter.aclose()


_VERIFICATION_REASON_TEXT = {
    "no_workspace": "未指定工作区",
    "missing_directory": "工作区目录不存在",
    "too_many_files": "文件数超过扫描上限",
    "too_many_bytes": "总字节数超过扫描上限",
    "file_too_large": "单文件超过大小上限",
    "scan_timeout": "扫描超时",
    "tree_walk_failed": "文件树读取失败",
    "git_command_failed": "git 命令执行失败",
    "head_unresolved": "git HEAD 无法解析",
}


def _clip_middle(text: str, limit: int) -> str:
    """长回复保留头尾、中间省略，并标注省略的字符数与 UTF-8 字节数。"""
    if limit <= 0 or len(text) <= limit:
        return text
    head_len = limit // 2
    tail_len = limit - head_len
    omitted = text[head_len:len(text) - tail_len]
    return (
        text[:head_len]
        + f"\n…（中间省略 {len(omitted)} 字符 / "
        + f"{len(omitted.encode('utf-8'))} bytes）…\n"
        + text[-tail_len:]
    )


def _expected_file_dirs(
    requirements: dict[str, Any], workspace: str | None,
) -> list[str]:
    workspace_path = Path(workspace).expanduser() if workspace else None
    result: list[str] = []
    for raw in requirements.get("expected_files") or []:
        text = str(raw or "").strip()
        if not text:
            continue
        candidate = Path(text).expanduser()
        if candidate.is_absolute():
            if workspace_path is None:
                continue
            try:
                relative = candidate.resolve().relative_to(workspace_path.resolve())
            except (OSError, ValueError):
                continue
        else:
            relative = candidate
        parts = relative.parts
        if parts and parts[0] not in result:
            result.append(parts[0])
    return result


def _verification_excludes_for_requirements(
    excludes: list[str] | None,
    requirements: dict[str, Any],
    workspace: str | None,
) -> list[str]:
    """expected_files 位于被默认排除的目录时，自动放开对应顶层目录以检测变化。"""
    result = list(excludes or [])
    for top in _expected_file_dirs(requirements, workspace):
        if top in result:
            result = [item for item in result if item != top]
    return result


def _verification_unavailable_message(
    verification: dict[str, Any], workspace: str | None,
) -> str:
    before = verification.get("before") or {}
    after = verification.get("after") or {}
    snapshot = before if before.get("available") is False else after
    reason = str(snapshot.get("reason") or "unknown")
    detail = str(snapshot.get("detail") or "").strip()
    description = _VERIFICATION_REASON_TEXT.get(reason, reason)
    extra = f"；详情：{detail[:300]}" if detail else ""
    return (
        "只读任务无法获得完整工作区快照（"
        f"{description}，reason={reason}，工作区={workspace or '未指定'}{extra}）；"
        "已按 verification_unavailable 停止。"
    )


def resolve_reviewer(
    available_agents: Any, planner: str, worker: str, requested: str | None,
) -> str:
    """选择并校验独立 Reviewer：禁止默认复用 Planner，优先使用第三 Agent。"""
    available = list(available_agents)
    if requested is not None and str(requested).strip():
        reviewer = str(requested).strip()
        if reviewer == planner:
            raise ValueError(
                "Reviewer 不能与 Planner 使用同一个 Agent；请指定独立 Reviewer"
                "（仅使用独立 Reviewer 会话仍不足以替代独立审查角色）。"
            )
        if reviewer not in available:
            raise ValueError(f"Reviewer agent 不存在：{reviewer}")
        return reviewer
    candidates = [name for name in available if name not in {planner, worker}]
    if not candidates:
        # 兼容仅有两个 Agent 的旧配置：使用 Planner 配置的模型，但 Reviewer 走独立会话与
        # 独立质量门禁；若配置了第三个 Agent，则优先使用第三个独立 Agent。
        candidates = [name for name in available if name == planner]
    if not candidates:
        candidates = [name for name in available if name != planner]
    if not candidates:
        raise ValueError(
            "必须显式指定独立 Reviewer（不能与 Planner 相同）；配置中至少需要两个 Agent。"
        )
    return candidates[0]


def _acceptance_error(workspace: str | None, requirements: dict[str, Any],
                      changed: bool | None) -> str | None:
    if requirements.get("require_code_change") and changed is not True:
        return "任务要求修改代码，但协调器未检测到工作区代码变化"
    if not workspace:
        return None
    for item in requirements.get("expected_files") or []:
        raw = str(item or "").strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path(workspace) / path
        if not path.exists():
            return f"缺少预期交付文件：{raw}"
    return None


def _parse_consensus(text: str) -> bool | None:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return None
    last = lines[-1]
    if len(last) >= 2 and last[0] == "`" and last[-1] == "`":
        last = last[1:-1].strip()
    normalized = " ".join(last.split()).upper()
    if normalized == "CONSENSUS: YES":
        return True
    if normalized == "CONSENSUS: NO":
        return False
    return None


def _reply_message_id(reply: AgentReply) -> str:
    return str((getattr(reply, "metadata", None) or {}).get("stored_message_id") or "")


async def _run_discussion(conversation: Conversation, *,
                           planner: str, discussant: str, goal: str,
                           workspace_context: str, inherited_block: str,
                           min_rounds: int, max_rounds: int,
                           timeout: float | None,
                           analysis_only: bool = False,
                           product_guidance: str = "",
                           state: dict[str, Any] | None = None,
                           checkpoint: Callable[[dict[str, Any], str], None] | None = None,
                           ) -> tuple[str, dict[str, Any]]:
    """执行执行前的双 Agent 讨论，返回实施契约/分析纲要与收敛信息。"""
    state = state if state is not None else {}
    history = state.get("history")
    if not isinstance(history, list):
        history = []
        state["history"] = history
    rounds = max(int(state.get("rounds") or 0), len(history))
    pending_proposal = str(state.get("pending_proposal") or "")
    pending_round = int(state.get("pending_round") or 0)
    proposal = str(state.get("proposal") or pending_proposal or "")
    critique = str(state.get("critique") or "")
    converged = state.get("converged") is True
    consensus = state.get("consensus")
    if consensus not in (True, False):
        consensus = None
    mode = "analysis" if analysis_only else "implementation"
    state.update(
        enabled=True, mode=mode,
        min_rounds=min_rounds, max_rounds=max_rounds,
    )

    def save_checkpoint(event_type: str) -> None:
        if checkpoint is not None:
            checkpoint(state, event_type)

    def discussion_info(fallback: bool) -> dict[str, Any]:
        return {
            "rounds": rounds,
            "converged": converged,
            "min_rounds": min_rounds,
            "max_rounds": max_rounds,
            "mode": mode,
            "unresolved": "" if converged else "达到讨论上限仍有未解决分歧",
            "contract_fallback": fallback,
            "consensus": consensus,
            "current_round": rounds,
            "history": history,
        }

    def clear_pending() -> None:
        state.update(
            pending_kind="", pending_agent="", pending_message_id="",
            pending_round=0, pending_dedupe_key="",
            pending_reply_message_id="", pending_reply_text="",
            pending_reply_status="",
        )

    def pending_callback(kind: str, agent_name: str, round_no: int):
        def callback(message: Message) -> None:
            state.update(
                awaiting=kind,
                pending_kind=kind,
                pending_agent=agent_name,
                pending_message_id=message.message_id,
                pending_round=round_no,
                pending_dedupe_key=message.dedupe_key or "",
                pending_reply_message_id="",
                pending_reply_text="",
                pending_reply_status="",
            )
            save_checkpoint(f"workflow_discussion_pending_{kind}_{round_no}")
        return callback

    def pending_reply(kind: str, round_no: int) -> tuple[str, str] | None:
        message_id = str(state.get("pending_message_id") or "")
        if not message_id:
            return None
        if (state.get("pending_kind") != kind
                or int(state.get("pending_round") or 0) != round_no):
            raise AdapterError(
                "讨论检查点存在不匹配的待确认请求"
                f"（kind={state.get('pending_kind')}, round={state.get('pending_round')}）；"
                "已停止重发，请先核对原消息。"
            )
        stored = conversation.store.get_message(message_id)
        if stored is None:
            raise AdapterError(
                f"讨论检查点引用的消息不存在：{message_id}；"
                "无法确认远端执行状态，禁止自动重新提交。"
            )
        reply = conversation.store.find_reply(message_id)
        if reply is not None:
            return reply.content, reply.message_id
        if (state.get("pending_reply_status") == "completed"
                and state.get("pending_reply_text")):
            return (
                str(state["pending_reply_text"]),
                str(state.get("pending_reply_message_id") or ""),
            )
        if stored.status in (MessageStatus.FAILED, MessageStatus.CANCELLED):
            clear_pending()
            return None
        raise AdapterError(
            f"讨论请求 {message_id} 当前状态为 {stored.status.value}，"
            "尚未确认结果；请先等待/恢复原消息，禁止重复提交。"
        )

    if state.get("awaiting") == "complete" and state.get("contract"):
        return str(state["contract"]), discussion_info(bool(state.get("contract_fallback")))

    state["status"] = "running"
    start = 1 if (converged or rounds >= max(1, max_rounds)) else rounds + 1
    if pending_proposal and pending_round == start:
        start = pending_round
    for index in range(start, max(1, max_rounds) + 1):
        if converged or index <= rounds:
            break
        skip_proposal = bool(pending_proposal and pending_round == index)
        recovered_proposal = None if skip_proposal else pending_reply("proposal", index)
        if recovered_proposal is not None:
            proposal, proposal_message_id = recovered_proposal
            clear_pending()
            state.update(awaiting="critique", current_round=index, proposal=proposal)
        elif skip_proposal:
            proposal = pending_proposal
            proposal_message_id = str(state.get("pending_proposal_message_id") or "")
        else:
            if index == 1:
                if analysis_only:
                    a_prompt = (
                        "你是 Agent A（分析方案设计者）。当前是只读分析前的讨论阶段，"
                        "不是实现阶段；OpenCode 处于只读模式，不要修改任何文件。\n"
                        f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                        "请提出分析计划，覆盖：检查范围、必须读取的证据来源、分析维度、"
                        "要点清单结构、优先级规则与验收标准。不要提出代码修改步骤，"
                        "不要生成 ImplementationContract，不要向用户提问。\n"
                        f"{product_guidance}"
                        "若任务涉及游戏/网页/UI/数据产品，先明确要回答的产品体验问题与"
                        "可观察证据，而不是只列代码局部优化。\n"
                        "结尾保留一行 `CONSENSUS: NO`，等待 Agent B 质疑。"
                    )
                else:
                    a_prompt = (
                        "你是 Agent A（方案设计者）。现在处于执行前讨论阶段，"
                        "不是实现阶段；不要修改任何文件。\n"
                        f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                        "请提出初始方案，覆盖：目标用户体验与产品验收标准、当前产品最大短板、"
                        "架构/技术路线、分阶段步骤、关键取舍、风险与真实运行验证方案。"
                        "先判断是否应改变核心设计（如赛道长度/节奏/空间/玩法闭环）而不是只堆局部视觉细节；"
                        "不要向用户提问。\n"
                        f"{product_guidance}"
                        "结尾保留一行 `CONSENSUS: NO`，等待 Agent B 质疑。"
                    )
            else:
                if analysis_only:
                    a_prompt = (
                        "你是 Agent A（分析方案设计者）。根据 Agent B 的质疑修订只读分析计划；"
                        "不要修改文件。\n"
                        f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                        f"【Agent B 上一轮质疑】\n{_clip_middle(critique, 8000)}\n"
                        "请逐项回应：接受哪些建议、拒绝哪些及理由、如何修改分析计划。"
                        "不要输出代码修改步骤。\n"
                        f"{product_guidance}"
                        "结尾保留一行 `CONSENSUS: NO`，等待 Agent B 复检。"
                    )
                else:
                    a_prompt = (
                        "你是 Agent A（方案设计者）。根据 Agent B 的质疑修订方案；"
                        "不要修改文件。\n"
                        f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                        f"【Agent B 上一轮质疑】\n{_clip_middle(critique, 8000)}\n"
                        "请逐项回应：接受哪些建议、拒绝哪些及理由、如何修改方案。"
                        "修订后的方案必须保留可观察的产品体验目标、真实运行验证方式与产物要求。\n"
                        f"{product_guidance}"
                        "结尾保留一行 `CONSENSUS: NO`，等待 Agent B 复检。"
                    )
            state.update(awaiting="proposal", current_round=index)
            proposal_reply = await conversation.ask(
                planner, a_prompt, turn_id=0, timeout=timeout,
                dedupe_key=f"{conversation.run_id}:discussion:{index}:proposal",
                role="planner", phase=RunPhase.ANALYZING,
                on_created=pending_callback("proposal", planner, index),
            )
            clear_pending()
            proposal = proposal_reply.text
            proposal_message_id = _reply_message_id(proposal_reply)
        state.update(
            pending_proposal=proposal,
            pending_round=index,
            pending_proposal_message_id=proposal_message_id,
            awaiting="critique",
            current_round=index,
            proposal=proposal,
        )
        save_checkpoint(f"workflow_discussion_proposal_{index}")
        if analysis_only:
            b_prompt = (
                "你是 Agent B（独立分析审查者）。当前是只读分析前的讨论阶段，"
                "OpenCode 处于只读模式；必须先读取工作区实际代码和文件，不得修改文件。\n"
                f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                f"【Agent A 分析计划/修订】\n{_clip_middle(proposal, 10000)}\n"
                "请独立审查分析计划：检查范围是否完整、证据要求是否可执行、"
                "分析维度与优先级是否有遗漏，指出新证据、反驳点或替代角度。"
                "先确认它是否回答了用户真正关心的产品体验，而不是只做代码局部优化。"
                "不要要求修改代码或实施，不要只表示赞同，也不要重复上一轮。\n"
                f"{product_guidance}"
                "最后一行只能是 `CONSENSUS: YES`（分析计划已达到可执行条件）"
                "或 `CONSENSUS: NO`（仍有重大问题）。"
            )
        else:
            b_prompt = (
                "你是 Agent B（技术质疑者）。当前是执行前讨论阶段，"
                "OpenCode 处于只读模式；必须先读取工作区实际代码，不得修改文件。\n"
                f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                f"【Agent A 方案/修订】\n{_clip_middle(proposal, 10000)}\n"
                "请从独立产品/质量角度提出质疑：新发现的问题、反驳点、替代方案、"
                "未解决风险；判断方案是否真正改善最终用户体验，是否只是局部堆细节，"
                "是否覆盖真实运行、截图/交互/性能等可观察验收证据；"
                "查看项目已有验证工具（capture/visual/bench/smoke 等）是否被纳入闭环。"
                "不要只表示赞同，也不要重复上一轮；不得在缺少真实产品证据方案时确认收敛。\n"
                f"{product_guidance}"
                "最后一行只能是 `CONSENSUS: YES`（方案已达到可实施条件）"
                "或 `CONSENSUS: NO`（仍有重大问题）。"
            )
        recovered_critique = pending_reply("critique", index)
        if recovered_critique is not None:
            critique, critique_message_id = recovered_critique
            clear_pending()
        else:
            state.update(awaiting="critique", current_round=index)
            critique_reply = await conversation.ask(
                discussant, b_prompt, turn_id=0, timeout=timeout,
                dedupe_key=f"{conversation.run_id}:discussion:{index}:critique",
                role="discussant", phase=RunPhase.ANALYZING,
                on_created=pending_callback("critique", discussant, index),
            )
            clear_pending()
            critique = critique_reply.text
            critique_message_id = _reply_message_id(critique_reply)
        consensus = _parse_consensus(critique)
        rounds = index
        converged = consensus is True and index >= max(1, min_rounds)
        history.append(
            {
                "round": index,
                "proposal_message_id": proposal_message_id,
                "critique_message_id": critique_message_id,
                "consensus": consensus,
                "converged": converged,
                "proposal": _clip_middle(proposal, 4000),
                "critique": _clip_middle(critique, 4000),
            }
        )
        state.update(
            rounds=rounds,
            current_round=index,
            proposal=proposal,
            critique=critique,
            consensus=consensus,
            converged=converged,
            pending_proposal="",
            pending_round=0,
            pending_proposal_message_id="",
            awaiting=(
                "contract"
                if converged or rounds >= max(1, max_rounds)
                else "proposal"
            ),
            status="converged" if converged else "running",
        )
        save_checkpoint(f"workflow_discussion_critique_{index}")
        if converged:
            break
    if not converged:
        # 未收敛提前阻断：不再调用 Planner 生成契约，避免浪费大调用并触发 payload 超限。
        kind = "AnalysisBrief" if analysis_only else "ImplementationContract"
        blocked_contract = (
            f"# {kind}（讨论未收敛，阻断）\n\n"
            f"## 用户目标\n{goal}\n\n"
            f"## Agent A 最终方案/修订\n{_clip_middle(proposal, 8000)}\n\n"
            f"## Agent B 最后一轮质疑\n{_clip_middle(critique, 8000)}\n\n"
            "## 处理结果\n讨论未收敛，未生成可执行契约，也未进入执行阶段。\n"
            "\nCONSENSUS: NO"
        )
        state.update(
            rounds=rounds, current_round=rounds, proposal=proposal, critique=critique,
            consensus=consensus, converged=False, contract=blocked_contract,
            contract_fallback=False, awaiting="blocked", status="not_converged",
        )
        save_checkpoint("workflow_discussion_blocked")
        return blocked_contract, discussion_info(False)
    contract_context = (
        f"【Agent A 最终方案/修订】\n{_clip_middle(proposal, 10000)}\n\n"
        f"【Agent B 最后一轮质疑与确认】\n{_clip_middle(critique, 8000)}\n\n"
        "【契约编写要求】\n"
        "- 必须逐项回应 Agent B 最后一轮质疑：已接受的意见写入契约，拒绝的说明理由；\n"
        "- 明确列出仍未解决的分歧与风险，不得把未解决写成已解决；\n"
        "- 保留此前已达成一致且影响执行的结论，不要遗漏。\n"
    )
    if analysis_only:
        contract_prompt = (
            "你是 Agent A（分析方案设计者）。请把以上讨论收敛为一份 "
            "AnalysisBrief（只读分析纲要），作为后续分析执行依据。\n"
            f"用户目标：{goal}\n{workspace_context}{inherited_block}"
            f"{contract_context}"
            "必须包含：目标、检查范围、证据要求、分析维度、要点清单格式、"
            "优先级规则、产品验收标准、已知限制与未解决分歧。\n"
            "不要修改文件，不要输出代码修改或实施步骤，不要只复述聊天；"
            "输出可直接交给只读分析执行者的纲要。\n"
            "全文控制在 4000 字以内，不要重复讨论全文或大段代码。\n"
            f"{product_guidance}"
        )
    else:
        contract_prompt = (
            "你是 Agent A（方案设计者）。请把以上讨论收敛为一份 "
            "ImplementationContract（实施契约），作为后续执行依据。\n"
            f"用户目标：{goal}\n{workspace_context}{inherited_block}"
            f"{contract_context}"
            "必须包含：目标与目标用户体验、架构/技术选择、文件与模块清单、分阶段任务、"
            "真实运行验证命令与可观察产物（截图/轨迹/性能/测试）、逐项产品验收标准、"
            "已知风险与未解决分歧。\n"
            "方案若涉及游戏/网页/UI/交互，必须包含实际运行产品获取截图/回放/遥测/性能证据的"
            "命令与产物路径；只有静态检查或单元测试的方案不能视为充分。\n"
            "不要修改文件，不要只复述聊天；输出可直接交给执行者的契约。\n"
            "全文控制在 4000 字以内，不要重复讨论全文或大段代码。\n"
            f"{product_guidance}"
        )
    pending_contract = pending_reply("contract", rounds)
    fallback = False
    if pending_contract is not None:
        contract = pending_contract[0].strip()
        clear_pending()
    else:
        state.update(awaiting="contract", status="converged" if converged else "not_converged")
        save_checkpoint("workflow_discussion_contract_started")
        try:
            contract_reply = await conversation.ask(
                planner, contract_prompt, turn_id=0, timeout=timeout,
                dedupe_key=f"{conversation.run_id}:discussion:contract",
                role="planner", phase=RunPhase.ANALYZING,
                on_created=pending_callback("contract", planner, rounds),
            )
            clear_pending()
            contract = contract_reply.text.strip()
        except AdapterError as exc:
            text = str(exc).lower()
            if not (
                "payload_too_large" in text
                or "inline limit" in text
                or "655360" in text
            ):
                raise
            clear_pending()
            log.warning("WorkBuddy 契约响应过大，使用讨论摘要生成降级契约")
            fallback = True
            if analysis_only:
                contract = (
                    "# AnalysisBrief（自动降级）\n\n"
                    f"## 用户目标\n{goal}\n\n"
                    "## 讨论结论（截断）\n"
                    f"{_clip_middle(proposal, 4000)}\n\n"
                    "## 最后质疑与风险\n"
                    f"{_clip_middle(critique, 2500)}\n\n"
                    "## 执行要求\n"
                    "- 依据上述目标与讨论结论实际读取工作区代码，只做分析。\n"
                    "- 输出带文件/行号证据的改进要点，不要修改代码。\n"
                    "- 按优先级组织要点，并在结果中说明证据与限制。\n"
                )
            else:
                contract = (
                    "# ImplementationContract（自动降级）\n\n"
                    f"## 用户目标\n{goal}\n\n"
                    "## 讨论结论（截断）\n"
                    f"{_clip_middle(proposal, 4000)}\n\n"
                    "## 最后质疑与风险\n"
                    f"{_clip_middle(critique, 2500)}\n\n"
                    "## 执行要求\n"
                    "- 依据上述目标与讨论结论实际修改工作区源码，不要只输出文档。\n"
                    "- 先检查当前代码，再实施最小可行变更；优先解决用户真实体验与宏观设计短板。\n"
                    "- 完成后运行项目现有测试及真实产品验证（如 capture/visual:diff/bench 或无头浏览器/CDP），"
                    "保存退出码、日志、产物路径与其实际结论。\n"
                )
    if not contract:
        kind = "AnalysisBrief" if analysis_only else "ImplementationContract"
        raise AdapterError(f"讨论阶段未能形成 {kind}")
    contract_lines = [
        line for line in contract.splitlines()
        if not line.strip().upper().startswith("CONSENSUS:")
    ]
    contract = "\n".join(contract_lines).strip()
    contract += f"\n\nCONSENSUS: {'YES' if converged else 'NO'}"
    state.update(
        rounds=rounds,
        current_round=rounds,
        proposal=proposal,
        critique=critique,
        consensus=consensus,
        converged=converged,
        contract=contract,
        contract_fallback=fallback,
        awaiting="complete",
        status="converged" if converged else "not_converged",
    )
    save_checkpoint("workflow_discussion_contract")
    return contract, discussion_info(fallback)


async def run_collaboration(conversation: Conversation, *,
                            planner: str, worker: str, reviewer: str | None = None,
                            max_rounds: int = 2, min_rounds: int = 1,
                            goal: str = "",
                            timeout: float | None = None,
                            workspace: str | None = None,
                            read_only: bool = False,
                            verification_excludes: list[str] | None = None,
                            verification_limits: dict[str, Any] | None = None,
                            inherited_context: str | None = None,
                            discussion: bool = False,
                            discussant: str | None = None,
                            min_discussion_rounds: int = 2,
                            max_discussion_rounds: int = 5,
                            requirements: dict[str, Any] | None = None,
                            analysis_only: bool = False,
                            evaluation: EvaluationSettings | None = None) -> dict[str, Any]:
    """结构化流程：计划/讨论 -> 执行 -> 产品实测 -> 独立审查；支持检查点续跑。"""
    workflow = conversation.get_workflow()
    resuming = bool(workflow)
    if not workflow:
        workflow = {
            "goal": goal, "planner": planner, "worker": worker,
            "reviewer": reviewer or "",
            "max_rounds": max_rounds, "min_rounds": min_rounds,
            "workspace": workspace,
            "stage": "plan", "round": 0, "plan": "", "work": "",
            "issues": "", "notes": "", "review": "", "review_result": None,
            "read_only": read_only, "verification": None,
            "evaluation": None, "evaluation_round": 0,
            "evaluation_config": evaluation.model_dump(mode="json") if evaluation else None,
            "discussion": {"enabled": discussion, "rounds": 0, "converged": None},
            "requirements": dict(requirements or {}),
            "analysis_only": analysis_only,
            "created_at": utc_now().isoformat(),
        }
    else:
        workflow.setdefault("stage", "plan")
        workflow.setdefault("round", 0)
        workflow.setdefault("plan", "")
        workflow.setdefault("work", "")
        workflow.setdefault("issues", "")
        workflow.setdefault("notes", "")
        workflow.setdefault("review", "")
        workflow.setdefault("review_result", None)
        workflow.setdefault("min_rounds", min_rounds)
        workflow.setdefault("read_only", read_only)
        workflow.setdefault("verification", None)
        workflow.setdefault("evaluation", None)
        workflow.setdefault("evaluation_round", 0)
        workflow.setdefault("evaluation_config", None)
        workflow.setdefault("discussion", {"enabled": discussion, "rounds": 0,
                                           "converged": None})
        workflow.setdefault("requirements", dict(requirements or {}))
        workflow.setdefault("analysis_only", analysis_only)
        workflow["goal"] = workflow.get("goal") or goal
        workflow["planner"] = workflow.get("planner") or planner
        workflow["worker"] = workflow.get("worker") or worker
        workflow["reviewer"] = workflow.get("reviewer") or (reviewer or "")
        workflow["max_rounds"] = int(workflow.get("max_rounds") or max_rounds)
        workflow["workspace"] = workflow.get("workspace") or workspace
        if evaluation is None and workflow.get("evaluation_config"):
            try:
                evaluation = EvaluationSettings.model_validate(workflow["evaluation_config"])
            except Exception:  # noqa: BLE001 - 配置损坏则按未配置处理
                evaluation = None
        elif evaluation is not None:
            workflow["evaluation_config"] = evaluation.model_dump(mode="json")

    requirements = dict(workflow.get("requirements") or {})
    analysis_only = bool(workflow.get("analysis_only", analysis_only))

    discussion_state = dict(workflow.get("discussion") or {})
    discussion = bool(workflow.get("discussion", {}).get("enabled", discussion))
    min_discussion_rounds = max(1, int(min_discussion_rounds))
    max_discussion_rounds = max(1, int(max_discussion_rounds))
    if min_discussion_rounds > max_discussion_rounds:
        raise ValueError("最少讨论轮数不能大于最多讨论轮数")
    discussion_problem = ""
    if discussion:
        if not discussant:
            discussion_problem = "已开启双 Agent 讨论，但没有可用的独立 Discussant"
        elif discussant not in conversation.adapters:
            discussion_problem = f"讨论 agent 不存在：{discussant}"
    else:
        discussant = None
    if discussant:
        metadata_extra = {"discussant": discussant}
    else:
        metadata_extra = {}

    max_rounds = max(1, int(workflow.get("max_rounds") or max_rounds))
    min_rounds = max(1, int(workflow.get("min_rounds") or min_rounds))
    min_rounds = min(min_rounds, max_rounds)
    workflow["max_rounds"] = max_rounds
    workflow["min_rounds"] = min_rounds
    workspace = workflow.get("workspace") or workspace
    read_only = bool(workflow.get("read_only", read_only))
    workflow["read_only"] = read_only
    stage = workflow.get("stage") or "plan"
    round_no = int(workflow.get("round") or 0)
    plan = str(workflow.get("plan") or "")
    work_text = str(workflow.get("work") or "")
    issues = str(workflow.get("issues") or "")

    # 规范化中断状态：工作已完成则进入审查；没有工作结果则回到执行。
    if stage == "plan" and plan:
        stage = "work"
        workflow["stage"] = "work"
    if stage == "work" and work_text:
        stage = "review"
        workflow["stage"] = "review"
    if stage == "review" and not work_text:
        stage = "work"
        workflow["stage"] = "work"
    if stage in ("done", "blocked", "failed", "max_rounds"):
        raise RuntimeError(f"workflow 已结束（stage={stage}），不能继续")
    if stage == "work" and round_no <= 0:
        round_no = 1
        workflow["round"] = 1

    stored_reviewer = str(workflow.get("reviewer") or "").strip()
    if reviewer is not None:
        requested_reviewer = reviewer
    elif stored_reviewer and stored_reviewer != planner:
        requested_reviewer = stored_reviewer
    else:
        requested_reviewer = None
    available_reviewers = [
        name for name in conversation.adapters if name != discussant
    ]
    reviewer = resolve_reviewer(
        available_reviewers, planner, worker, requested_reviewer,
    )
    reviewer_mode = (
        "independent_agent"
        if reviewer not in {planner, worker}
        else "same_model_isolated_session"
    )
    workflow["reviewer"] = reviewer
    workflow["reviewer_mode"] = reviewer_mode
    workflow.setdefault("planner", planner)
    workflow.setdefault("worker", worker)
    metadata: dict[str, Any] = {
        "planner": planner, "worker": worker, "reviewer": reviewer,
        "reviewer_mode": reviewer_mode,
        "reviewer_independent_from_planner": reviewer != planner,
        "reviewer_fresh_session": True,
        "workspace": workspace, "read_only": read_only, **metadata_extra,
    }
    workspace_context = ""
    if workspace:
        workspace_context = (
            f"当前 OpenCode 工作目录：{workspace}\n"
            "代码就在该目录；用户说“检查代码/审查项目”时，"
            "不要要求用户粘贴代码或等待补充，直接在该目录检查。\n"
        )
    inherited_block = ""
    if inherited_context:
        inherited_block = (
            "【上一次交付物（可继承）】\n"
            "以下内容来自同一工作区上一次运行，仅作为继续改进的参考；"
            "不要盲从，仍须以当前工作区的实际检查结果为准。\n"
            f"{inherited_context.strip()[:12000]}\n"
        )
    product_guidance = evaluation_guidance(evaluation, workspace)
    conversation.save_workflow(
        workflow, event_type="workflow_resumed" if resuming else "workflow_created",
    )

    review: ReviewResult | None = None
    review_reply: AgentReply | None = None
    work_reply: AgentReply | None = None
    verification_before = workflow.get("verification_before")
    verification_after = (workflow.get("verification") or {}).get("after")

    try:
        if (stage == "plan" and discussion and not discussion_state.get("done")
                and discussion_problem):
            workflow["stage"] = "failed"
            workflow["error"] = "discussion_discussant_unavailable"
            discussion_state.update(
                enabled=True, status="failed", awaiting="blocked",
                error=discussion_problem,
            )
            workflow["discussion"] = discussion_state
            conversation.save_workflow(
                workflow, event_type="workflow_discussion_discussant_unavailable",
            )
            conversation.finish(
                RunStatus.FAILED, RunPhase.FAILED,
                {**metadata, "approved": False, "rounds": 0,
                 "reason": "discussion_discussant_unavailable",
                 "discussion": discussion_state},
            )
            return {
                "run_id": conversation.run_id, "approved": False,
                "rounds": 0, "plan": "", "work": "",
                "review": "", "review_result": None,
                "error": discussion_problem,
            }
        if (stage == "plan" and discussion and discussant
                and not discussion_state.get("done")):
            def save_discussion_checkpoint(
                state: dict[str, Any], event_type: str,
            ) -> None:
                workflow["discussion"] = state
                conversation.save_workflow(workflow, event_type=event_type)

            discussion_state["enabled"] = True
            contract, discussion_info = await _run_discussion(
                conversation, planner=planner, discussant=discussant,
                goal=str(workflow.get("goal") or goal),
                workspace_context=workspace_context,
                inherited_block=inherited_block,
                min_rounds=min_discussion_rounds,
                max_rounds=max_discussion_rounds,
                timeout=timeout, analysis_only=analysis_only,
                product_guidance=product_guidance,
                state=discussion_state,
                checkpoint=save_discussion_checkpoint,
            )
            plan = contract
            round_no = max(1, round_no)
            discussion_state.update(discussion_info)
            discussion_state["done"] = True
            workflow.update(
                plan=plan, stage="work", round=round_no, issues="",
                discussion=discussion_state,
            )
            conversation.save_workflow(workflow, event_type="workflow_discussion_done")
            if not discussion_state.get("converged"):
                workflow["stage"] = "blocked"
                workflow["error"] = "discussion_not_converged"
                conversation.save_workflow(workflow, event_type="workflow_discussion_blocked")
                conversation.finish(
                    RunStatus.FAILED, RunPhase.FAILED,
                    {**metadata, "approved": False, "rounds": 0,
                     "reason": "discussion_not_converged",
                     "discussion": discussion_state},
                )
                return {
                    "run_id": conversation.run_id, "approved": False,
                    "rounds": 0, "plan": plan, "work": "",
                    "review": "", "review_result": None,
                    "error": "双 Agent 讨论未收敛；请调整路线/减少分歧后重试，未进入执行阶段",
                }
            stage = "work"
        if stage == "plan":
            conversation.set_phase(RunPhase.ANALYZING)
            if analysis_only:
                planner_prompt = (
                    "你是需求分析与改进规划者。用户本轮只要求分析、讨论或列出要点，"
                    "不要实施代码，也不要生成 ImplementationContract。\n"
                    f"任务：{workflow.get('goal') or goal}\n"
                    f"{workspace_context}{inherited_block}"
                    "要求：\n"
                    "- 你无法访问文件系统，不要猜测仓库内容；\n"
                    "- 方案必须要求执行者在工作目录实际读取代码并给出行号/文件证据；\n"
                    "- 输出以“改进要点清单”为交付，覆盖真实产品体验（目标、核心短板、"
                    "空间/节奏/交互/画面闭环）以及功能、结构、配置、玩法、健壮性、"
                    "性能、可测试性等维度，并要求按优先级排序；\n"
                    "- 不得要求修改代码、提交、打 tag 或创建实施契约；\n"
                    "- 不要向用户提问；只读分析可以检查项目已有截图与测试工具，"
                    "但不得修改代码或留下常驻进程；\n"
                    f"{product_guidance}"
                    "输出：检查范围、要点清单格式、优先级规则、产品验收标准。"
                )
            else:
                planner_prompt = (
                    "你是需求分析与方案设计者。请针对下面的协作任务形成可执行的任务方案。\n"
                    f"任务：{workflow.get('goal') or goal}\n"
                    f"{workspace_context}"
                    f"{inherited_block}"
                    "要求：\n"
                    "- 你无法访问文件系统或执行命令，不要猜测仓库内容，也不要假设 README/代码现状；\n"
                    "- 但执行者可以访问上述工作目录；检查代码任务应在方案中明确要求执行者在"
                    "该目录读取文件/运行 git，并给出实际证据；\n"
                    "- 不要写“等待用户提供代码”，也不要向用户提问或要求确认；\n"
                    "- 先定义最终产品/玩家体验目标和当前最可能的产品短板，说明本轮是改变核心设计"
                    "还是做局部优化；只做局部细节时须说明为何它足以达成目标；\n"
                    "- 除非用户明确只要方案/分析/文档，否则必须给出实际修改代码的实现步骤；"
                    "不得把实现、新建或修复任务降级为复核文档、追加 md 或只输出报告；\n"
                    "- 只给出步骤、检查项、期望结果与判定标准；方案必须包含可观察的产品验收标准；\n"
                    "- 验证必须覆盖真实运行产品：优先使用项目已有 smoke/capture/visual:diff/bench "
                    "工具或等价的无头浏览器/CDP 命令，采集截图、输入回放/遥测、控制台与性能数据；"
                    "启动服务必须限时并清理，不要要求打开需要人工交互的 GUI；"
                    "只有类型检查或单元测试不算充分验收；\n"
                    f"{product_guidance}"
                    "- 如果任务很简单（例如只输出一行文本），方案必须保持极简，"
                    "不要扩展交付物、检查清单或额外字段；\n"
                    "- 只做方案，不要修改代码。\n"
                    "输出：目标与体验、检查项/步骤、实测证据、期望结果、验收标准、约束。"
                )
            plan_reply = await conversation.ask(
                planner,
                planner_prompt,
                turn_id=0, timeout=timeout,
                dedupe_key=f"{conversation.run_id}:0:{planner}",
                role="planner", phase=RunPhase.ANALYZING,
            )
            plan = plan_reply.text
            round_no = max(1, round_no)
            workflow.update(plan=plan, stage="work", round=round_no)
            conversation.save_workflow(workflow, event_type="workflow_plan_saved")
            stage = "work"
        elif stage == "work":
            conversation.set_phase(RunPhase.EXECUTING)
        else:
            conversation.set_phase(RunPhase.REVIEWING)

        while True:
            if round_no > max_rounds:
                workflow["stage"] = "max_rounds"
                conversation.save_workflow(workflow, event_type="workflow_max_rounds")
                conversation.finish(
                    RunStatus.FAILED, RunPhase.FAILED,
                    {**metadata, "approved": False, "rounds": round_no - 1,
                     "reason": "max_rounds_exceeded",
                     "review": review.model_dump(mode="json") if review
                     else workflow.get("review_result")},
                )
                return {
                    "run_id": conversation.run_id, "approved": False,
                    "rounds": round_no - 1, "plan": plan, "work": work_text,
                    "review": review_reply.text if review_reply
                    else str(workflow.get("review") or ""),
                    "review_result": review.model_dump(mode="json") if review
                    else workflow.get("review_result"),
                    "error": "达到最大轮数仍未通过审查",
                }

            stage = workflow.get("stage") or stage
            if stage == "work":
                conversation.set_phase(RunPhase.EXECUTING)
                effective_excludes = _verification_excludes_for_requirements(
                    verification_excludes, requirements, workspace,
                )
                verification_includes = _expected_file_dirs(requirements, workspace)
                verification_before = await asyncio.to_thread(
                    capture_workspace,
                    workspace, exclude_dirs=effective_excludes,
                    include_dirs=verification_includes,
                    **(verification_limits or {}),
                )
                workflow["verification_before"] = verification_before
                conversation.save_workflow(workflow, event_type="workflow_node_work")
                notes = str(workflow.get("notes") or "")
                resume_note = f"【继续说明】{notes}\n" if notes else ""
                if analysis_only:
                    worker_prompt = (
                        "你是只读分析执行者。用户本轮只要求分析、讨论或列出改进要点，"
                        "禁止修改代码、提交或创建文件。\n"
                        f"{workspace_context}{resume_note}{inherited_block}"
                        "请实际读取工作区代码，输出改进要点清单；每条格式为：\n"
                        "`[维度] 要点 — 证据（文件:行/函数） — 建议方向`\n"
                        "按高/中/低优先级分组，覆盖真实产品体验与宏观设计、功能、结构、配置、玩法、"
                        "健壮性、性能、可测试性中至少五项。只依据实际代码与可读取的项目产物，不猜测。\n"
                        f"{product_guidance}"
                        f"【分析方案】\n{plan}\n"
                        f"【上一轮审查意见】\n{issues or '无'}\n"
                        "不要向用户提问，不要展开实施，不要修改任何文件。"
                    )
                else:
                    worker_prompt = (
                        "你是任务执行者。请严格依据任务方案完成工作。\n"
                        f"{workspace_context}{resume_note}"
                        f"{inherited_block}"
                        "涉及代码检查/修改时，直接在工作目录使用工具（读取文件、rg、git 等），"
                        "不要等待用户粘贴代码；只有方案明确不涉及代码时才直接给出文本结果。\n"
                        "如果方案包含对仓库现状的断言，必须先实际读取/执行验证，以工具结果为准。\n"
                        "允许且鼓励为验证实际产品而运行项目自带的 smoke/capture/visual:diff/bench "
                        "或无头浏览器/CDP/命令行回放，采集截图、输入轨迹、控制台与性能证据；"
                        "不要打开需要人工交互的 GUI 或留下常驻进程，启动本地服务必须限时并主动"
                        "关闭/清理。不要只做类型检查或单元测试就宣称画面/体验已通过，"
                        "应保存实际产物路径、退出码、关键输出和哈希（如有）并在结果中报告。\n"
                        "不要运行可能长时间阻塞且无法自动结束的命令（常驻服务、交互式程序、"
                        "文件监视器）；预计较久的构建/测试可正常执行，但应保存输出日志、"
                        "在完成后检查退出码；不要仅因暂时没有标准输出就判定命令挂起。\n"
                        f"{product_guidance}"
                        f"【任务方案】\n{plan}\n"
                        f"【上一轮审查意见】\n{issues or '无'}\n"
                        "要求：说明你实际检查/运行了哪些文件与命令以及实际产物；"
                        "不要改动任务范围之外的文件。"
                    )
                work_reply = await conversation.ask(
                    worker,
                    worker_prompt,
                    turn_id=round_no, timeout=timeout,
                    dedupe_key=f"{conversation.run_id}:{round_no}:{worker}",
                    role="worker", phase=RunPhase.EXECUTING,
                )
                work_text = work_reply.text
                verification_after = await asyncio.to_thread(
                    capture_workspace,
                    workspace, exclude_dirs=effective_excludes,
                    include_dirs=verification_includes,
                    **(verification_limits or {}),
                )
                changed = workspace_changed(verification_before, verification_after)
                workflow.update(
                    work=work_text, stage="review", notes="",
                    verification={
                        "before": verification_before,
                        "after": verification_after,
                        "changed": changed,
                        "exclude_dirs": (verification_before or {}).get("exclude_dirs"),
                    },
                )
                conversation.save_workflow(workflow, event_type="workflow_work_saved")
                if read_only and changed is not False:
                    reason = ("read_only_violation" if changed is True
                              else "verification_unavailable")
                    workflow["stage"] = "failed"
                    workflow["error"] = reason
                    conversation.save_workflow(
                        workflow, event_type=f"workflow_{reason}",
                    )
                    conversation.finish(
                        RunStatus.FAILED, RunPhase.FAILED,
                        {**metadata, "approved": False, "rounds": round_no,
                         "reason": reason,
                         "verification": workflow.get("verification")},
                    )
                    message = (
                        "只读任务检测到工作区发生变化，已停止；请检查 git diff。"
                        if changed is True else
                        _verification_unavailable_message(
                            workflow.get("verification") or {}, workspace,
                        )
                    )
                    return {
                        "run_id": conversation.run_id, "approved": False,
                        "rounds": round_no, "plan": plan, "work": work_text,
                        "review": "",
                        "review_result": None,
                        "error": message,
                    }
                acceptance_error = _acceptance_error(
                    workspace, requirements, changed,
                )
                if acceptance_error:
                    workflow["stage"] = "failed"
                    workflow["error"] = acceptance_error
                    conversation.save_workflow(
                        workflow, event_type="workflow_acceptance_failed",
                    )
                    conversation.finish(
                        RunStatus.FAILED, RunPhase.FAILED,
                        {**metadata, "approved": False, "rounds": round_no,
                         "reason": "acceptance_failed",
                         "acceptance_error": acceptance_error,
                         "verification": workflow.get("verification")},
                    )
                    return {
                        "run_id": conversation.run_id, "approved": False,
                        "rounds": round_no, "plan": plan, "work": work_text,
                        "review": "", "review_result": None,
                        "error": acceptance_error,
                    }
                stage = "review"

            conversation.set_phase(RunPhase.REVIEWING)
            evaluation_report: ProductEvaluationResult | None = None
            if not analysis_only and evaluation_required(evaluation, requirements):
                stored_evaluation = workflow.get("evaluation")
                stored_round = int(workflow.get("evaluation_round") or 0)
                if stored_evaluation and stored_round == round_no:
                    try:
                        evaluation_report = ProductEvaluationResult.model_validate(stored_evaluation)
                    except Exception:  # noqa: BLE001 - 重建报告失败则重新实测
                        evaluation_report = None
                if evaluation_report is None:
                    try:
                        evaluation_report = await run_product_evaluation(
                            workspace=workspace,
                            settings=evaluation,
                            requirements=requirements,
                            run_id=conversation.run_id,
                            round_no=round_no,
                        )
                    except Exception as exc:  # noqa: BLE001 - 评估器异常按失败关闭
                        evaluation_report = ProductEvaluationResult(
                            active=True,
                            status="unavailable",
                            passed=False,
                            project_type="generic",
                            profile_label="产品评估器",
                            summary=f"运行产品实测评估器异常：{type(exc).__name__}: {exc}",
                            run_id=conversation.run_id,
                            round=round_no,
                            unavailable_reason=f"{type(exc).__name__}: {exc}",
                        )
                    workflow["evaluation"] = evaluation_report.model_dump(mode="json")
                    workflow["evaluation_round"] = round_no
                    conversation.save_workflow(
                        workflow, event_type="workflow_evaluation_completed",
                    )
                if evaluation_report.status == "unavailable" or (
                    evaluation_report.active and evaluation_report.unavailable_reason
                ):
                    message = (
                        "产品实测评估器无法执行："
                        f"{evaluation_report.unavailable_reason or evaluation_report.summary}"
                    )
                    workflow["stage"] = "failed"
                    workflow["error"] = "evaluation_unavailable"
                    conversation.save_workflow(
                        workflow, event_type="workflow_evaluation_unavailable",
                    )
                    conversation.finish(
                        RunStatus.FAILED, RunPhase.FAILED,
                        {**metadata, "approved": False, "rounds": round_no,
                         "reason": "evaluation_unavailable",
                         "evaluation": workflow.get("evaluation")},
                    )
                    return {
                        "run_id": conversation.run_id, "approved": False,
                        "rounds": round_no, "plan": plan, "work": work_text,
                        "review": "", "review_result": None,
                        "evaluation": workflow.get("evaluation"),
                        "error": message,
                    }
                if evaluation_report.active and not evaluation_report.passed:
                    if round_no >= max_rounds:
                        message = (
                            "产品实测验收未通过且已达到最大修订轮数："
                            f"{evaluation_report.summary}"
                        )
                        workflow["stage"] = "failed"
                        workflow["error"] = "evaluation_failed"
                        conversation.save_workflow(
                            workflow, event_type="workflow_evaluation_failed",
                        )
                        conversation.finish(
                            RunStatus.FAILED, RunPhase.FAILED,
                            {**metadata, "approved": False, "rounds": round_no,
                             "reason": "evaluation_failed",
                             "evaluation": workflow.get("evaluation")},
                        )
                        return {
                            "run_id": conversation.run_id, "approved": False,
                            "rounds": round_no, "plan": plan, "work": work_text,
                            "review": "", "review_result": None,
                            "evaluation": workflow.get("evaluation"),
                            "error": message,
                        }
                    round_no += 1
                    issues = (
                        "【协调器独立产品实测验收未通过】\n"
                        f"{evaluation_prompt(evaluation_report)}"
                        "请逐项修复未通过验收维度和失败命令，重新生成本次实测产物；"
                        "不得只修改报告文字或降低验收标准。\n"
                    )
                    work_text = ""
                    workflow.update(
                        stage="work", round=round_no, work="", issues=issues,
                    )
                    conversation.save_workflow(
                        workflow, event_type="workflow_evaluation_retry",
                    )
                    conversation.set_phase(
                        RunPhase.REVISION_REQUIRED,
                        event_type="evaluation_revision_required",
                        payload={"round": round_no - 1, "reason": "evaluation_failed"},
                    )
                    continue

            verification_text = verification_prompt(
                verification_before, verification_after,
            )
            evaluation_text = evaluation_prompt(evaluation_report)
            conversation.save_workflow(workflow, event_type="workflow_node_review")
            if analysis_only:
                review_prompt = (
                    "你是独立质量审查者（使用独立 Reviewer 会话）。本轮用户目标只要求分析、"
                    "讨论或列出改进要点，不要要求修改代码或进入实施。\n"
                    f"{workspace_context}{inherited_block}{verification_text}"
                    f"【用户原始目标】\n{workflow.get('goal') or goal}\n"
                    "请检查执行结果是否是一份基于实际代码证据、按优先级排序、覆盖足够维度的"
                    "改进要点清单；优先检查是否指出真实产品体验短板与宏观设计问题，"
                    "而不是只有局部代码优化。有充分证据即可 approved；不要因为工作区没有代码改动"
                    "而 blocked。\n"
                    f"{product_guidance}"
                    f"【任务方案】\n{plan}\n"
                    f"【执行结果】\n{work_text}\n\n"
                    f"{REVIEW_CONTRACT}"
                )
            else:
                review_prompt = (
                    "你是独立质量审查者（使用独立 Reviewer 会话，不得以 Planner/Worker 的自我"
                    "陈述替代实际产品证据）。请结合任务方案、实测证据与执行结果进行审查。\n"
                    f"当前 reviewer_mode={reviewer_mode}；同模型隔离会话模式必须依赖协调器实测"
                    "报告/硬门禁，不能仅凭自述批准。\n"
                    f"{workspace_context}"
                    f"{inherited_block}"
                    f"{verification_text}"
                    f"{product_guidance}"
                    f"{evaluation_text}"
                    f"【用户原始目标】\n{workflow.get('goal') or goal}\n"
                    "以用户原始目标为最高验收标准，先检查执行结果是否真正满足目标；"
                    "如果目标要求实现、新建或修改代码，但执行结果只有文档更新、没有源码改动，"
                    "必须判定 blocked 或 revision_required，不得 approved。"
                    "不要提出与用户目标无关的新要求；方案偏离用户目标时以用户目标为准。"
                    "方案中对仓库现状的断言不一定为真，请以执行结果中的实际证据为准。"
                    "如果工作目录已提供，而执行结果声称“未收到代码”，应视为未完成任务。\n"
                    "产品验收规则：缺少真实运行/截图/交互/性能证据时，不能仅凭类型检查或单元测试"
                    "批准游戏、网页或 UI 任务；协调器提供产品实测报告时，未通过或缺少关键维度必须"
                    "revision_required/blocked，不得 approved；approved 必须通过 citations 严格引用"
                    "报告中真实存在且通过的 criterion/command/artifact，或在 evidence 中引用产物 "
                    "SHA-256 前 12 位、报告清单文件名、带 PASS 状态的精确 ID。\n"
                    f"【任务方案】\n{plan}\n"
                    f"【执行结果】\n{work_text}\n\n"
                    f"{REVIEW_CONTRACT}"
                )
            review_reply = await conversation.ask(
                reviewer,
                review_prompt,
                turn_id=round_no, timeout=timeout,
                dedupe_key=f"{conversation.run_id}:{round_no}:reviewer:{reviewer}",
                role="reviewer", phase=RunPhase.REVIEWING,
            )
            try:
                review = parse_review_result(review_reply.text)
            except ReviewParseError as exc:
                conversation.attach_reply_metadata(review_reply, {
                    "review_parse_error": str(exc),
                })
                correction_prompt = (
                    "你上一次审查回复未通过 JSON 结构校验。请只输出一个合法的 JSON 对象，"
                    "不要输出 JSON 之外的文字，也不要沿用上一次回复中的未转义引号。\n"
                    f"上次解析错误（ValidationError 原文）：{exc}\n"
                    f"{REVIEW_CONTRACT}"
                )
                try:
                    retry_reply = await conversation.ask(
                        reviewer, correction_prompt, turn_id=round_no, timeout=timeout,
                        dedupe_key=(
                            f"{conversation.run_id}:{round_no}:reviewer-format-retry:{reviewer}"
                        ),
                        role="reviewer", phase=RunPhase.REVIEWING,
                    )
                    review = parse_review_result(retry_reply.text)
                    review_reply = retry_reply
                    conversation.attach_reply_metadata(review_reply, {
                        "review_result": review.model_dump(mode="json"),
                        "review_format_retry": True,
                    })
                except ReviewParseError as retry_exc:
                    error_text = f"{exc}；格式纠错重试仍失败：{retry_exc}"
                    conversation.attach_reply_metadata(review_reply, {
                        "review_parse_error": error_text,
                    })
                    workflow["stage"] = "failed"
                    workflow["error"] = f"invalid_review: {error_text}"
                    conversation.save_workflow(workflow, event_type="workflow_review_invalid")
                    conversation.finish(
                        RunStatus.FAILED, RunPhase.FAILED,
                        {**metadata, "approved": False, "rounds": round_no,
                         "reason": "invalid_review", "error": error_text},
                    )
                    return {
                        "run_id": conversation.run_id, "approved": False,
                        "rounds": round_no, "plan": plan, "work": work_text,
                        "review": review_reply.text,
                        "review_result": None, "error": f"审查结果结构非法：{error_text}",
                    }
            conversation.attach_reply_metadata(review_reply, {
                "review_result": review.model_dump(mode="json"),
            })
            workflow["review"] = review_reply.text
            workflow["review_result"] = review.model_dump(mode="json")

            if (
                review.decision == "approved"
                and reviewer_mode == "same_model_isolated_session"
                and not analysis_only
                and resolve_evaluation_profile(evaluation, workspace).project_type
                in {"game", "web"}
                and not (
                    evaluation_report is not None
                    and evaluation_report.active
                    and evaluation_report.passed
                )
            ):
                message = (
                    "Reviewer 与 Planner/Worker 共用同一模型配置（same_model_isolated_session），"
                    "此类产品任务必须依赖协调器产品实测硬门禁后才能批准；请配置 "
                    "evaluation.commands 或改用第三个独立 Reviewer Agent。"
                )
                workflow["stage"] = "failed"
                workflow["error"] = "same_model_reviewer_requires_product_evidence"
                conversation.save_workflow(
                    workflow, event_type="workflow_same_model_review_blocked",
                )
                conversation.finish(
                    RunStatus.FAILED, RunPhase.FAILED,
                    {**metadata, "approved": False, "rounds": round_no,
                     "reason": "same_model_reviewer_requires_product_evidence",
                     "review": review.model_dump(mode="json")},
                )
                return {
                    "run_id": conversation.run_id, "approved": False,
                    "rounds": round_no, "plan": plan, "work": work_text,
                    "review": review_reply.text,
                    "review_result": review.model_dump(mode="json"),
                    "error": message,
                }

            if (
                review.decision == "approved"
                and evaluation_report is not None
                and evaluation_report.active
                and (
                    not evaluation_report.passed
                    or not review_cites_evaluation(review, evaluation_report)
                )
            ):
                message = (
                    "Reviewer 的批准未被接受：未引用协调器产品实测报告中的验收维度、"
                    "命令或产物证据，或实测尚未通过。"
                    if evaluation_report.passed
                    else "Reviewer 的批准未被接受：协调器产品实测验收未通过。"
                )
                workflow["stage"] = "failed"
                workflow["error"] = "review_evidence_uncited"
                conversation.attach_reply_metadata(review_reply, {
                    "review_rejected_by_coordinator": "review_evidence_uncited",
                })
                conversation.save_workflow(
                    workflow, event_type="workflow_review_evidence_uncited",
                )
                conversation.finish(
                    RunStatus.FAILED, RunPhase.FAILED,
                    {**metadata, "approved": False, "rounds": round_no,
                     "reason": "review_evidence_uncited",
                     "review": review.model_dump(mode="json"),
                     "evaluation": workflow.get("evaluation")},
                )
                return {
                    "run_id": conversation.run_id, "approved": False,
                    "rounds": round_no, "plan": plan, "work": work_text,
                    "review": review_reply.text,
                    "review_result": review.model_dump(mode="json"),
                    "evaluation": workflow.get("evaluation"),
                    "error": message,
                }

            if review.decision == "approved" and round_no < min_rounds:
                issues = (
                    f"按设置至少需要审查 {min_rounds} 轮。第 {round_no} 轮虽已通过，"
                    "但不得提前结束；请在保留已通过内容的基础上继续复核与完善，"
                    "补充新证据、修正薄弱项，避免重复上一轮。"
                )
                round_no += 1
                workflow.update(issues=issues, round=round_no, stage="work", work="")
                conversation.save_workflow(
                    workflow, event_type="workflow_min_rounds_continue",
                )
                conversation.set_phase(
                    RunPhase.REVISION_REQUIRED,
                    event_type="min_rounds_continue",
                    payload={"round": round_no - 1, "min_rounds": min_rounds},
                )
                continue
            if review.decision == "approved":
                workflow["stage"] = "done"
                conversation.save_workflow(workflow, event_type="workflow_done")
                conversation.set_phase(RunPhase.APPROVED)
                conversation.finish(
                    RunStatus.COMPLETED, RunPhase.COMPLETED,
                    {**metadata, "approved": True, "rounds": round_no,
                     "review": review.model_dump(mode="json"),
                     "evaluation": workflow.get("evaluation")},
                )
                return {
                    "run_id": conversation.run_id, "approved": True,
                    "rounds": round_no, "plan": plan, "work": work_text,
                    "review": review_reply.text,
                    "review_result": review.model_dump(mode="json"),
                    "evaluation": workflow.get("evaluation"),
                }
            if review.decision == "blocked":
                workflow["stage"] = "blocked"
                conversation.save_workflow(workflow, event_type="workflow_blocked")
                conversation.finish(
                    RunStatus.FAILED, RunPhase.FAILED,
                    {**metadata, "approved": False, "rounds": round_no,
                     "reason": "review_blocked",
                     "review": review.model_dump(mode="json")},
                )
                return {
                    "run_id": conversation.run_id, "approved": False,
                    "rounds": round_no, "plan": plan, "work": work_text,
                    "review": review_reply.text,
                    "review_result": review.model_dump(mode="json"),
                    "error": "审查判定为 blocked",
                }

            issues = review_as_prompt(review)
            round_no += 1
            workflow.update(issues=issues, round=round_no, stage="work", work="")
            conversation.save_workflow(workflow, event_type="workflow_revision")
            conversation.set_phase(
                RunPhase.REVISION_REQUIRED, event_type="revision_required",
                payload={"round": round_no - 1},
            )
    except asyncio.CancelledError:
        workflow["stage"] = "cancelled"
        workflow["error"] = "cancelled"
        try:
            conversation.save_workflow(workflow, event_type="workflow_cancelled")
        except Exception:  # noqa: BLE001
            pass
        if conversation.run.status is RunStatus.RUNNING:
            try:
                conversation.finish(
                    RunStatus.CANCELLED, RunPhase.CANCELLED,
                    {**metadata, "approved": False, "reason": "cancelled"},
                )
            except Exception:  # noqa: BLE001
                pass
        raise
    except BaseException:
        workflow["error"] = "exception"
        try:
            conversation.save_workflow(workflow, event_type="workflow_exception")
        except Exception:  # noqa: BLE001
            pass
        if conversation.run.status is RunStatus.RUNNING:
            conversation.finish(
                RunStatus.FAILED, RunPhase.FAILED,
                {**metadata, "approved": False, "reason": "exception"},
            )
        raise


def format_transcript(messages: list[Message]) -> str:
    lines: list[str] = []
    for message in messages:
        stamp = message.created_at.strftime("%H:%M:%S")
        lines.append(
            f"[{stamp}] turn={message.turn_id} {message.from_agent} -> {message.to_agent} "
            f"({message.status.value}): {message.content}"
        )
    return "\n".join(lines)
