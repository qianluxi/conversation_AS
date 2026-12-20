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
    Run,
    RunPhase,
    RunStatus,
    SessionBinding,
    Step,
    StepState,
    utc_now,
)
from ..review import REVIEW_CONTRACT, ReviewParseError, ReviewResult, parse_review_result, review_as_prompt
from ..storage.database import Store
from ..verification import capture_workspace, verification_prompt, workspace_changed

log = logging.getLogger(__name__)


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
        merged = {**self.run.metadata, **(metadata or {})}
        merged.setdefault("finished_at", utc_now().isoformat())
        self.run = self.store.transition_run(
            self.run_id, status=status, phase=phase, current_turn=self.turn,
            metadata=merged, event_type=f"run_{status.value}", payload=metadata or {},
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

    async def session_for(self, agent: str) -> SessionBinding:
        binding = self.store.get_binding(self.run_id, agent)
        if binding is not None:
            return binding
        adapter = self.adapter(agent)
        provider_session_id = await adapter.create_session(self.run_id)
        binding = SessionBinding(
            run_id=self.run_id, agent=agent, provider=adapter.kind,
            provider_session_id=provider_session_id,
        )
        self.store.upsert_binding(binding)
        self.event("session_created", payload={
            "agent": agent, "provider": adapter.kind,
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
                    binding = await self.session_for(agent)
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
        if adapter.kind == "workbuddy_local":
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

        binding = await self.session_for(agent)
        turn = self.turn if turn_id is None else turn_id
        step = Step(run_id=self.run_id, turn_id=turn, agent=agent, role=role)
        self.store.create_step(step)
        outgoing = Message(
            run_id=self.run_id, turn_id=turn, from_agent="orchestrator", to_agent=agent,
            content=text, status=MessageStatus.CREATED, provider=adapter.kind,
            provider_session_id=binding.provider_session_id, dedupe_key=dedupe_key,
            metadata={"step_id": step.step_id, "role": role},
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
            pending_reply_text=reply.text[-8000:],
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
        metadata = dict(self.run.metadata)
        metadata["workflow"] = workflow
        self.store.update_run(self.run_id, metadata=metadata)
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
                        "结尾保留一行 `CONSENSUS: NO`，等待 Agent B 质疑。"
                    )
                else:
                    a_prompt = (
                        "你是 Agent A（方案设计者）。现在处于执行前讨论阶段，"
                        "不是实现阶段；不要修改任何文件。\n"
                        f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                        "请提出初始方案，覆盖：架构/技术路线、分阶段步骤、关键取舍、"
                        "风险与验收标准。不要向用户提问。\n"
                        "结尾保留一行 `CONSENSUS: NO`，等待 Agent B 质疑。"
                    )
            else:
                if analysis_only:
                    a_prompt = (
                        "你是 Agent A（分析方案设计者）。根据 Agent B 的质疑修订只读分析计划；"
                        "不要修改文件。\n"
                        f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                        f"【Agent B 上一轮质疑】\n{critique[-8000:]}\n"
                        "请逐项回应：接受哪些建议、拒绝哪些及理由、如何修改分析计划。"
                        "不要输出代码修改步骤。"
                        "结尾保留一行 `CONSENSUS: NO`，等待 Agent B 复检。"
                    )
                else:
                    a_prompt = (
                        "你是 Agent A（方案设计者）。根据 Agent B 的质疑修订方案；"
                        "不要修改文件。\n"
                        f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                        f"【Agent B 上一轮质疑】\n{critique[-8000:]}\n"
                        "请逐项回应：接受哪些建议、拒绝哪些及理由、如何修改方案。"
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
                f"【Agent A 分析计划/修订】\n{proposal[-10000:]}\n"
                "请独立审查分析计划：检查范围是否完整、证据要求是否可执行、"
                "分析维度与优先级是否有遗漏，指出新证据、反驳点或替代角度。"
                "不要要求修改代码或实施，不要只表示赞同，也不要重复上一轮。\n"
                "最后一行只能是 `CONSENSUS: YES`（分析计划已达到可执行条件）"
                "或 `CONSENSUS: NO`（仍有重大问题）。"
            )
        else:
            b_prompt = (
                "你是 Agent B（技术质疑者）。当前是执行前讨论阶段，"
                "OpenCode 处于只读模式；必须先读取工作区实际代码，不得修改文件。\n"
                f"用户目标：{goal}\n{workspace_context}{inherited_block}"
                f"【Agent A 方案/修订】\n{proposal[-10000:]}\n"
                "请提出独立质疑：新发现的问题、反驳点、替代方案、未解决风险。"
                "不要只表示赞同，也不要重复上一轮。\n"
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
                "proposal": proposal[-4000:],
                "critique": critique[-4000:],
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
        state.update(awaiting="blocked", status="not_converged")
    contract_context = (
        f"【Agent A 最终方案/修订】\n{proposal[-10000:]}\n\n"
        f"【Agent B 最后一轮质疑与确认】\n{critique[-8000:]}\n\n"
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
            "优先级规则、验收标准、已知限制与未解决分歧。\n"
            "不要修改文件，不要输出代码修改或实施步骤，不要只复述聊天；"
            "输出可直接交给只读分析执行者的纲要。\n"
            "全文控制在 4000 字以内，不要重复讨论全文或大段代码。"
        )
    else:
        contract_prompt = (
            "你是 Agent A（方案设计者）。请把以上讨论收敛为一份 "
            "ImplementationContract（实施契约），作为后续执行依据。\n"
            f"用户目标：{goal}\n{workspace_context}{inherited_block}"
            f"{contract_context}"
            "必须包含：目标、架构/技术选择、文件与模块清单、分阶段任务、"
            "测试与验收命令、已知风险与未解决分歧。\n"
            "不要修改文件，不要只复述聊天；输出可直接交给执行者的契约。\n"
            "全文控制在 4000 字以内，不要重复讨论全文或大段代码。"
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
                    f"{proposal[-4000:]}\n\n"
                    "## 最后质疑与风险\n"
                    f"{critique[-2500:]}\n\n"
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
                    f"{proposal[-4000:]}\n\n"
                    "## 最后质疑与风险\n"
                    f"{critique[-2500:]}\n\n"
                    "## 执行要求\n"
                    "- 依据上述目标与讨论结论实际修改工作区源码，不要只输出文档。\n"
                    "- 先检查当前代码，再实施最小可行变更。\n"
                    "- 完成后运行项目现有测试，并在结果中报告改动与验证输出。\n"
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
                            analysis_only: bool = False) -> dict[str, Any]:
    """结构化流程：分析 -> 执行 -> 结构化审查；支持从持久化检查点继续。"""
    reviewer = reviewer or planner
    workflow = conversation.get_workflow()
    resuming = bool(workflow)
    if not workflow:
        workflow = {
            "goal": goal, "planner": planner, "worker": worker, "reviewer": reviewer,
            "max_rounds": max_rounds, "min_rounds": min_rounds,
            "workspace": workspace,
            "stage": "plan", "round": 0, "plan": "", "work": "",
            "issues": "", "notes": "", "review": "", "review_result": None,
            "read_only": read_only, "verification": None,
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
        workflow.setdefault("discussion", {"enabled": discussion, "rounds": 0,
                                           "converged": None})
        workflow.setdefault("requirements", dict(requirements or {}))
        workflow.setdefault("analysis_only", analysis_only)
        workflow["goal"] = workflow.get("goal") or goal
        workflow["planner"] = workflow.get("planner") or planner
        workflow["worker"] = workflow.get("worker") or worker
        workflow["reviewer"] = workflow.get("reviewer") or reviewer
        workflow["max_rounds"] = int(workflow.get("max_rounds") or max_rounds)
        workflow["workspace"] = workflow.get("workspace") or workspace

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

    metadata: dict[str, Any] = {
        "planner": planner, "worker": worker, "reviewer": reviewer,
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
                    "- 输出以“改进要点清单”为交付，覆盖功能、结构、配置、玩法、健壮性、"
                    "性能、可测试性等维度，并要求按优先级排序；\n"
                    "- 不得要求修改代码、提交、打 tag 或创建实施契约；\n"
                    "- 不要向用户提问，不要截图或用浏览器/GUI验证；\n"
                    "输出：检查范围、要点清单格式、优先级规则、验收标准。"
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
                    "- 除非用户明确只要方案/分析/文档，否则必须给出实际修改代码的实现步骤；"
                    "不得把实现、新建或修复任务降级为复核文档、追加 md 或只输出报告；\n"
                    "- 只给出步骤、检查项、期望结果与判定标准；\n"
                    "- 不要把截图、浏览器打开页面、GUI/游戏窗口作为验证手段；"
                    "验证应设计成静态检查或可分阶段执行的命令行测试；\n"
                    "- 如果任务很简单（例如只输出一行文本），方案必须保持极简，"
                    "不要扩展交付物、检查清单或额外字段；\n"
                    "- 只做方案，不要修改代码。\n"
                    "输出：目标、检查项、期望结果、约束。"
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
                verification_before = capture_workspace(
                    workspace, exclude_dirs=verification_excludes,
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
                        "按高/中/低优先级分组，覆盖功能、结构、配置、玩法、健壮性、"
                        "性能、可测试性中至少五项。只依据实际代码，不猜测。\n"
                        f"【分析方案】\n{plan}\n"
                        f"【上一轮审查意见】\n{issues or '无'}\n"
                        "不要向用户提问，不要展开实施。"
                    )
                else:
                    worker_prompt = (
                        "你是任务执行者。请严格依据任务方案完成工作。\n"
                        f"{workspace_context}{resume_note}"
                        f"{inherited_block}"
                        "涉及代码检查/修改时，直接在工作目录使用工具（读取文件、rg、git 等），"
                        "不要等待用户粘贴代码；只有方案明确不涉及代码时才直接给出文本结果。\n"
                        "如果方案包含对仓库现状的断言，必须先实际读取/执行验证，以工具结果为准。\n"
                        "不要运行可能长时间阻塞或常驻的命令（启动服务、打开浏览器、GUI、"
                        "交互式程序、文件监视器）；不要读取/生成截图或图片，验证优先用静态检查"
                        "或短时命令行测试。\n"
                        "优先使用可分阶段执行的命令。预计运行较久的命令（安装依赖、完整测试、"
                        "构建、迁移）可以正常执行，但应尽量保存输出日志、在完成后检查退出码；"
                        "不要仅因暂时没有标准输出就判定命令挂起。\n"
                        f"【任务方案】\n{plan}\n"
                        f"【上一轮审查意见】\n{issues or '无'}\n"
                        "要求：说明你实际检查了哪些文件/命令；不要改动任务范围之外的文件。"
                    )
                work_reply = await conversation.ask(
                    worker,
                    worker_prompt,
                    turn_id=round_no, timeout=timeout,
                    dedupe_key=f"{conversation.run_id}:{round_no}:{worker}",
                    role="worker", phase=RunPhase.EXECUTING,
                )
                work_text = work_reply.text
                verification_after = capture_workspace(
                    workspace, exclude_dirs=verification_excludes,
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
                        "只读任务无法获得完整工作区快照（非 git 仓库或 git 不可用），"
                        "已按 verification_unavailable 停止。"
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
            verification_text = verification_prompt(
                verification_before, verification_after,
            )
            conversation.save_workflow(workflow, event_type="workflow_node_review")
            if analysis_only:
                review_prompt = (
                    "你是审查者。本轮用户目标只要求分析、讨论或列出改进要点，"
                    "不要要求修改代码或进入实施。\n"
                    f"{workspace_context}{inherited_block}{verification_text}"
                    f"【用户原始目标】\n{workflow.get('goal') or goal}\n"
                    "请检查执行结果是否是一份基于实际代码证据、按优先级排序、覆盖足够维度的"
                    "改进要点清单；有充分证据即可 approved。不要因为工作区没有代码改动而 blocked。\n"
                    f"【任务方案】\n{plan}\n"
                    f"【执行结果】\n{work_text}\n\n"
                    f"{REVIEW_CONTRACT}"
                )
            else:
                review_prompt = (
                    "你是审查者。请结合任务方案与执行结果进行审查。\n"
                    f"{workspace_context}"
                    f"{inherited_block}"
                    f"{verification_text}"
                    f"【用户原始目标】\n{workflow.get('goal') or goal}\n"
                    "以用户原始目标为最高验收标准，先检查执行结果是否真正满足目标；"
                    "如果目标要求实现、新建或修改代码，但执行结果只有文档更新、没有源码改动，"
                    "必须判定 blocked 或 revision_required，不得 approved。"
                    "不要提出与用户目标无关的新要求；方案偏离用户目标时以用户目标为准。"
                    "方案中对仓库现状的断言不一定为真，请以执行结果中的实际证据为准。"
                    "如果工作目录已提供，而执行结果声称“未收到代码”，应视为未完成任务。\n"
                    f"【任务方案】\n{plan}\n"
                    f"【执行结果】\n{work_text}\n\n"
                    f"{REVIEW_CONTRACT}"
                )
            review_reply = await conversation.ask(
                reviewer,
                review_prompt,
                turn_id=round_no, timeout=timeout,
                dedupe_key=f"{conversation.run_id}:{round_no}:{reviewer}",
                role="reviewer", phase=RunPhase.REVIEWING,
            )
            try:
                review = parse_review_result(review_reply.text)
            except ReviewParseError as exc:
                conversation.attach_reply_metadata(review_reply, {
                    "review_parse_error": str(exc),
                })
                workflow["stage"] = "failed"
                workflow["error"] = f"invalid_review: {exc}"
                conversation.save_workflow(workflow, event_type="workflow_review_invalid")
                conversation.finish(
                    RunStatus.FAILED, RunPhase.FAILED,
                    {**metadata, "approved": False, "rounds": round_no,
                     "reason": "invalid_review", "error": str(exc)},
                )
                return {
                    "run_id": conversation.run_id, "approved": False,
                    "rounds": round_no, "plan": plan, "work": work_text,
                    "review": review_reply.text,
                    "review_result": None, "error": f"审查结果结构非法：{exc}",
                }
            conversation.attach_reply_metadata(review_reply, {
                "review_result": review.model_dump(mode="json"),
            })
            workflow["review"] = review_reply.text
            workflow["review_result"] = review.model_dump(mode="json")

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
                     "review": review.model_dump(mode="json")},
                )
                return {
                    "run_id": conversation.run_id, "approved": True,
                    "rounds": round_no, "plan": plan, "work": work_text,
                    "review": review_reply.text,
                    "review_result": review.model_dump(mode="json"),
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
