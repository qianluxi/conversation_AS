from __future__ import annotations

import asyncio
import base64
import importlib
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from ..config import WorkBuddyIpcSettings
from .base import (
    AdapterAuthError,
    AdapterError,
    AdapterRemoteError,
    AdapterTimeout,
    AdapterUncertain,
    AgentAdapter,
    AgentReply,
    HealthStatus,
    MessageRef,
)

log = logging.getLogger(__name__)

ChatFn = Callable[[list[dict[str, str]]], str]

_LIBRARY_SUFFIX = Path(
    "resources/app.asar.unpacked/resources/plugins/workbuddy-builtin/skills/library"
)


def _candidate_library_dirs(override: str | None) -> list[Path]:
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    env = os.environ.get("WORKBUDDY_IPC_LIB")
    if env:
        candidates.append(Path(env))
    for env_name in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(Path(base) / "WorkBuddy" / _LIBRARY_SUFFIX)
    for drive in "CDEFGH":
        candidates.append(Path(f"{drive}:/Program Files/WorkBuddy") / _LIBRARY_SUFFIX)
        candidates.append(Path(f"{drive}:/Program Files (x86)/WorkBuddy") / _LIBRARY_SUFFIX)
    return candidates


class WorkBuddyIpcAdapter(AgentAdapter):
    """实验性 WorkBuddy 适配器：走桌面端本地 wbipc，避开开放平台 OAuth。

    依赖 WorkBuddy 正在运行且已登录，并使用其自带的 `workbuddy_ipc` Python
    客户端（随内置 skills 一起安装）。调用 `POST /v2/chat/completions`
    （SSE），属于 WorkBuddy 内部接口，不保证跨版本兼容。
    """

    kind = "workbuddy_ipc"
    supports_streaming = True
    supports_remote_abort = False

    @property
    def max_response_bytes(self) -> int:
        return max(655360, int(self.settings.response_soft_limit_bytes))

    def __init__(self, name: str, settings: WorkBuddyIpcSettings,
                 chat_fn: ChatFn | None = None,
                 fallback_adapter: AgentAdapter | None = None) -> None:
        super().__init__(name)
        self.settings = settings
        self._chat_fn = chat_fn
        self._module: Any = None
        self._client: Any = None
        self._pipe: Any = None
        self._connect_lock = threading.Lock()
        self._send_lock = asyncio.Lock()
        self._history: dict[str, list[dict[str, str]]] = {}
        self._replies: dict[str, AgentReply] = {}
        self._last_meta: dict[str, Any] = {}
        self._force_compact = False
        self._fallback_adapter = fallback_adapter
        self._fallback_adapters: dict[str, AgentAdapter] = {}
        self._fallback_sessions: dict[str, str] = {}
        self._fallback_context_synced: set[str] = set()
        self._fallback_refs: dict[
            str, tuple[AgentAdapter, str, list[dict[str, Any]], str]
        ] = {}

    def _fallback_for_session(self, session_id: str) -> AgentAdapter | None:
        if self._fallback_adapter is not None:
            return self._fallback_adapter
        if self.settings.fallback_acp is None:
            return None
        adapter = self._fallback_adapters.get(session_id)
        if adapter is None:
            from .workbuddy_acp import WorkBuddyAcpAdapter
            adapter = WorkBuddyAcpAdapter(
                f"{self.name}_acp_{uuid4().hex[:8]}",
                self.settings.fallback_acp,
            )
            self._fallback_adapters[session_id] = adapter
        return adapter

    async def _send_via_fallback(
        self, session_id: str, text: str, timeout: float | None,
        attempts: list[dict[str, Any]], *, reason: str | None = None,
    ) -> MessageRef:
        fallback = self._fallback_for_session(session_id)
        if fallback is None:
            raise AdapterError("未配置 ACP 长响应回退通道")
        history = self._history.get(session_id) or []
        first_switch = session_id not in self._fallback_context_synced
        fallback_text = text
        if history and first_switch:
            lines = []
            for item in history:
                role = "用户" if item.get("role") == "user" else "助手"
                content = str(item.get("content") or "").strip()
                if content:
                    lines.append(f"{role}：{content}")
            if lines:
                transcript = "\n".join(lines)[-12000:]
                fallback_text = (
                    "【从 IPC 切换到 ACP 前的对话历史（仅作上下文）】\n"
                    f"{transcript}\n\n【当前请求】\n{text}"
                )
        try:
            acp_session = self._fallback_sessions.get(session_id)
            if acp_session is None:
                acp_session = await fallback.create_session(session_id)
                self._fallback_sessions[session_id] = acp_session
            ref = await fallback.send_message(
                acp_session, fallback_text, timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, AdapterError):
                self._attach_diagnostics(exc, attempts)
            raise
        if first_switch:
            self._fallback_context_synced.add(session_id)
        reason = reason or (
            "workbuddy_ipc_payload_too_large" if attempts else "acp_session_pinned"
        )
        metadata = {
            **ref.metadata,
            "fallback": "acp",
            "fallback_session_id": acp_session,
            "fallback_reason": reason,
            "ipc_attempts": len(attempts),
            "ipc_session_id": session_id,
        }
        self._fallback_refs[ref.message_id] = (
            fallback, acp_session, attempts, session_id,
        )
        log.warning(
            "WorkBuddy 会话使用 ACP 长响应通道：session=%s acp_session=%s reason=%s",
            session_id, acp_session, reason,
        )
        return MessageRef(
            session_id=acp_session, message_id=ref.message_id, metadata=metadata,
        )

    # ---- vendor bootstrap -------------------------------------------------

    def _import_module(self) -> Any:
        if self._module is not None:
            return self._module
        errors: list[str] = []
        for root in _candidate_library_dirs(self.settings.library_path):
            init_file = root / "workbuddy_ipc" / "__init__.py"
            if not init_file.exists():
                continue
            root_str = str(root)
            if root_str not in sys.path:
                sys.path.insert(0, root_str)
            try:
                self._module = importlib.import_module("workbuddy_ipc")
                log.info("已加载 WorkBuddy IPC 客户端：%s", root)
                return self._module
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{root}: {exc}")
        detail = "; ".join(errors) if errors else "未找到 workbuddy_ipc/__init__.py"
        raise AdapterError(
            "无法加载 WorkBuddy IPC 客户端。请确认 WorkBuddy 已安装，"
            "或通过配置 library_path / 环境变量 WORKBUDDY_IPC_LIB 指向 "
            "`...\\WorkBuddy\\resources\\app.asar.unpacked\\resources\\plugins\\"
            "workbuddy-builtin\\skills\\library`。详情：" + detail
        )

    def _map_wbipc_error(self, exc: Exception) -> AdapterError:
        code = getattr(exc, "code", "")
        message = getattr(exc, "message", str(exc))
        if code == "E_NOT_WORKBUDDY":
            return AdapterError(
                "WorkBuddy 桌面端未运行，或 wbipc endpoint 不存在。请先启动并登录 WorkBuddy。"
            )
        if code == "E_CONSENT_REQUIRED":
            return AdapterAuthError(
                "WorkBuddy 要求授权本地 IPC 客户端。请在 WorkBuddy 桌面端确认/允许后重试。"
            )
        if code == "E_ENDPOINT_UNTRUSTED":
            return AdapterError(
                "WorkBuddy wbipc endpoint 无法证明身份（可能被占用），已拒绝连接。"
            )
        if code in ("E_TIMEOUT", "E_UPSTREAM", "E_INTERNAL"):
            return AdapterUncertain(f"WorkBuddy IPC 调用结果不确定（{code}）：{message}")
        if code == "E_PAYLOAD_TOO_LARGE":
            return AdapterRemoteError(
                f"WorkBuddy 响应超过 IPC inline 限制（{code}）：{message}",
                status_code=413,
            )
        if code in ("E_POLICY_DENIED", "E_REVOKED"):
            return AdapterAuthError(f"WorkBuddy IPC 被拒绝（{code}）：{message}")
        return AdapterError(f"WorkBuddy IPC 错误（{code or 'unknown'}）：{message}")

    def _ensure_pipe(self) -> Any:
        with self._connect_lock:
            if self._pipe is not None:
                return self._pipe
            module = self._import_module()
            try:
                client = module.connect(
                    client_id=self.settings.client_id,
                    client_kind=self.settings.client_kind,
                )
            except Exception as exc:  # noqa: BLE001 - 映射 WorkBuddy 自定义错误
                wbipc_error = getattr(module, "WbipcError", None)
                if wbipc_error is not None and isinstance(exc, wbipc_error):
                    raise self._map_wbipc_error(exc) from exc
                raise AdapterError(f"连接 WorkBuddy IPC 失败：{exc}") from exc
            try:
                pipe = client.get_pipe("wb.request")
                if "http.fetch" not in (getattr(pipe, "methods", None) or []):
                    raise AdapterError(
                        "WorkBuddy IPC 的 wb.request 不提供 http.fetch，客户端版本可能不兼容。"
                    )
            except BaseException:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
                raise
            self._client = client
            self._pipe = pipe
            return pipe

    def _invoke_sync(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        pipe = self._ensure_pipe()
        module = self._module
        try:
            return pipe.invoke("http.fetch", request, timeout=float(timeout) + 5.0)
        except Exception as exc:  # noqa: BLE001
            wbipc_error = getattr(module, "WbipcError", None)
            if wbipc_error is not None and isinstance(exc, wbipc_error):
                raise self._map_wbipc_error(exc) from exc
            raise AdapterError(f"WorkBuddy IPC 请求失败：{exc}") from exc

    async def _invoke(self, request: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        limit = timeout if timeout is not None else self.settings.timeout
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._invoke_sync, request, limit),
                timeout=limit + 20.0,
            )
        except asyncio.TimeoutError as exc:
            raise AdapterTimeout(f"WorkBuddy IPC 调用超时（{limit}s）") from exc

    # ---- health / session -------------------------------------------------

    async def list_models(self) -> dict[str, Any]:
        """读取 WorkBuddy 桌面端当前账号可用的 CLI 模型列表。"""
        if self._chat_fn is not None:
            return {
                "models": [{"id": self.settings.model, "name": self.settings.model}],
                "current": self.settings.model,
            }
        result = await self._invoke(
            {"method": "GET", "path": "/v2/enterprises/personal/models"}, 20,
        )
        status = int(result.get("status") or 0)
        raw = result.get("body_b64") or b""
        try:
            text = base64.b64decode(raw).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            text = ""
        if status >= 400:
            raise AdapterRemoteError(
                f"WorkBuddy 模型列表返回 {status}: {text[:300]}", status_code=status,
            )
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AdapterRemoteError("WorkBuddy 模型列表不是合法 JSON") from exc
        data = payload.get("data") or {}
        all_models = data.get("models") or []
        cli_models: set[str] | None = None
        for agent in data.get("agents") or []:
            if agent.get("name") == "cli":
                cli_models = set(agent.get("models") or [])
                break
        items: list[dict[str, Any]] = []
        for model in all_models:
            model_id = str(model.get("id") or "")
            if not model_id:
                continue
            if cli_models is not None and model_id not in cli_models:
                continue
            items.append({
                "id": model_id,
                "name": model.get("name") or model_id,
                "description": model.get("descriptionZh") or model.get("descriptionEn") or "",
                "default": bool(model.get("isDefault")),
                "vendor": model.get("vendor"),
            })
        return {"models": items, "current": self.settings.model}

    async def health_check(self) -> HealthStatus:
        if self._chat_fn is not None:
            return HealthStatus(True, "workbuddy_ipc（测试 chat_fn）")
        try:
            client = await asyncio.to_thread(lambda: (self._ensure_pipe(), self._client)[1])
            pipes = getattr(client, "pipes", []) or []
            return HealthStatus(
                True, f"WorkBuddy IPC 可用：{', '.join(pipes)}",
                metadata={"client_id": self.settings.client_id,
                          "capabilities": self.capabilities()},
            )
        except AdapterError as exc:
            return HealthStatus(False, str(exc))

    async def create_session(self, run_id: str, config: dict[str, Any] | None = None) -> str:
        # 无远端 session；用 run_id 隔离本地历史。
        return f"wbipc:{run_id}"

    # ---- chat -------------------------------------------------------------

    @staticmethod
    def _payload_too_large(exc: AdapterError) -> bool:
        text = str(exc).lower()
        return "payload_too_large" in text or "inline limit" in text or "655360" in text

    def _fit_history(self, history: list[dict[str, str]]) -> None:
        limit = max(1000, int(self.settings.max_history_chars))
        while len(history) > 2:
            size = sum(len(item.get("content") or "") for item in history)
            if size <= limit:
                break
            del history[:2]

    @staticmethod
    def _truncate_utf8(text: str, limit: int) -> str:
        raw = text.encode("utf-8")
        if len(raw) <= limit:
            return text
        marker = "\n…（内容过长，已截断）\n"
        marker_bytes = marker.encode("utf-8")
        if limit <= len(marker_bytes):
            return marker_bytes[:max(0, limit)].decode("utf-8", "ignore")
        budget = limit - len(marker_bytes)
        head_budget = budget * 2 // 3
        tail_budget = budget - head_budget
        head = raw[:head_budget].decode("utf-8", "ignore")
        tail = raw[-tail_budget:].decode("utf-8", "ignore") if tail_budget else ""
        return head + marker + tail

    def _fit_messages_bytes(
        self, messages: list[dict[str, str]], *,
        max_input_bytes: int | None = None,
        max_task_bytes: int | None = None,
    ) -> tuple[list[dict[str, str]], dict[str, Any]]:
        if not messages:
            return [], {
                "task_truncated": False, "history_truncated": False,
                "original_task_bytes": 0, "sent_task_bytes": 0,
            }
        total_limit = max(1, int(
            max_input_bytes if max_input_bytes is not None
            else self.settings.max_input_bytes
        ))
        task_limit = max(1, min(
            int(max_task_bytes if max_task_bytes is not None
                else self.settings.max_task_bytes),
            total_limit,
        ))
        last = dict(messages[-1])
        original_task = str(last.get("content") or "")
        original_bytes = len(original_task.encode("utf-8"))
        last["content"] = self._truncate_utf8(original_task, task_limit)
        sent_task_bytes = len(last["content"].encode("utf-8"))
        budget = max(0, total_limit - sent_task_bytes)
        kept: list[dict[str, str]] = []
        history_truncated = False
        for item in reversed(messages[:-1]):
            role = str(item.get("role") or "user")
            content = str(item.get("content") or "")
            raw = content.encode("utf-8")
            if len(raw) > budget:
                history_truncated = True
                if budget > 256:
                    kept.append({
                        "role": role,
                        "content": self._truncate_utf8(content, budget),
                    })
                break
            kept.append({"role": role, "content": content})
            budget -= len(raw)
        kept.reverse()
        info = {
            "task_truncated": original_bytes > sent_task_bytes,
            "history_truncated": history_truncated,
            "original_task_bytes": original_bytes,
            "sent_task_bytes": sent_task_bytes,
        }
        return [*kept, last], info

    def _compact_instruction(self, level: int, max_tokens: int) -> str:
        max_chars = max(200, min(
            int(self.settings.compact_reply_chars), int(max_tokens) * 2,
        ))
        if level <= 1:
            return (
                "\n\n【输出限制】请直接给出结论和最小必要证据，"
                f"全文控制在 {max_chars} 字以内；"
                "不要重复上下文、代码、历史讨论或大段清单。"
            )
        if level == 2:
            return (
                "\n\n【严格输出限制】只输出必要结论、最小证据和最终结果，"
                f"全文控制在 {max_chars} 字以内；"
                "不要输出推理过程、完整代码、表格或重复清单。"
            )
        return (
            "\n\n【最小输出限制】只输出最小结构化结论，"
            f"全文控制在 {max_chars} 字以内；"
            "不要寒暄、解释、推理或重复任务。"
        )

    def _compact_messages(self, messages: list[dict[str, str]], *,
                          level: int = 1) -> list[dict[str, str]]:
        last = messages[-1] if messages else {"role": "user", "content": ""}
        history = messages[:-1]
        tail = history[-2:] if level <= 1 and len(history) >= 2 else (
            history if level <= 1 else []
        )
        return [*tail, {"role": "user", "content": str(last.get("content") or "")}]

    def _retry_budgets(self) -> list[int]:
        initial = max(64, int(self.settings.max_tokens))
        values: set[int] = set()
        for raw in self.settings.retry_max_tokens:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            values.add(max(64, min(8192, value)))
        return [value for value in sorted(values, reverse=True) if value < initial]

    @staticmethod
    def _parse_sse_details(
        text: str,
    ) -> tuple[str, str, dict[str, Any] | None, str | None]:
        content: list[str] = []
        reasoning: list[str] = []
        usage: dict[str, Any] | None = None
        finish_reason: str | None = None
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            for choice in obj.get("choices") or []:
                if choice.get("finish_reason"):
                    finish_reason = str(choice["finish_reason"])
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content.append(str(delta["content"]))
                if delta.get("reasoning_content"):
                    reasoning.append(str(delta["reasoning_content"]))
        return "".join(content), "".join(reasoning), usage, finish_reason

    @staticmethod
    def parse_sse(text: str) -> tuple[str, str, dict[str, Any] | None]:
        content, reasoning, usage, _finish_reason = (
            WorkBuddyIpcAdapter._parse_sse_details(text)
        )
        return content, reasoning, usage

    async def _chat(self, messages: list[dict[str, str]],
                    timeout: float | None, *,
                    max_tokens: int | None = None,
                    reasoning_effort: str | None = None) -> tuple[str, str, dict[str, Any]]:
        if self._chat_fn is not None:
            text = await asyncio.to_thread(self._chat_fn, messages)
            return text, "", {"mode": "test"}

        budget = max(64, int(
            max_tokens if max_tokens is not None else self.settings.max_tokens
        ))
        effort = (
            reasoning_effort
            if reasoning_effort is not None
            else self.settings.reasoning_effort
        )
        body = {
            "model": self.settings.model,
            "messages": messages,
            "stream": True,
            "max_tokens": budget,
        }
        if effort:
            body["reasoning_effort"] = effort
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = {
            "method": "POST",
            "path": self.settings.chat_path,
            "headers": {"content-type": "application/json", "accept": "text/event-stream"},
            "body_b64": base64.b64encode(raw).decode("ascii"),
        }
        result = await self._invoke(request, timeout)
        status = int(result.get("status") or 0)
        body_bytes = result.get("body_b64") or b""
        try:
            text = base64.b64decode(body_bytes).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            text = ""

        if status in (401, 403):
            raise AdapterAuthError(
                f"WorkBuddy chat 接口鉴权失败（{status}）：请确认桌面端已登录。{text[:200]}"
            )
        if status >= 500:
            raise AdapterUncertain(
                f"WorkBuddy chat 接口返回 {status}（结果不确定）：{text[:300]}"
            )
        if status >= 400:
            raise AdapterRemoteError(
                f"WorkBuddy chat 接口返回 {status}: {text[:500]}", status_code=status,
            )

        content, reasoning, usage, finish_reason = self._parse_sse_details(text)
        response_bytes = len(text.encode("utf-8"))
        content_bytes = len(content.encode("utf-8"))
        reasoning_bytes = len(reasoning.encode("utf-8"))
        completion_tokens = (
            usage.get("completion_tokens") if isinstance(usage, dict) else None
        )
        truncated = finish_reason in ("length", "max_tokens")
        if (finish_reason is None and isinstance(completion_tokens, (int, float))
                and completion_tokens >= budget):
            truncated = True
        metadata: dict[str, Any] = {
            "usage": usage or {},
            "response_bytes": response_bytes,
            "content_bytes": content_bytes,
            "reasoning_bytes": reasoning_bytes,
            "max_tokens": budget,
            "reasoning_effort": effort,
            "finish_reason": finish_reason,
            "truncated": truncated,
        }
        soft_limit = max(256, int(self.settings.response_soft_limit_bytes))
        if max(response_bytes, content_bytes + reasoning_bytes) > soft_limit:
            self._force_compact = True
            metadata["response_compaction_next"] = True
        if not content.strip() and reasoning.strip():
            content = reasoning
            metadata["fallback_reasoning"] = True
        if not content.strip():
            raise AdapterRemoteError("WorkBuddy chat 返回空回复", payload=text[:500])
        return content, reasoning, metadata

    @staticmethod
    def _attach_diagnostics(exc: AdapterError,
                            attempts: list[dict[str, Any]]) -> None:
        try:
            payload = getattr(exc, "payload", None)
            if isinstance(payload, dict):
                exc.payload = {**payload, "diagnostics": attempts}
            else:
                setattr(exc, "payload", {"diagnostics": attempts})
        except Exception:  # noqa: BLE001
            pass

    async def _continue_truncated(
        self, base_messages: list[dict[str, str]], first_content: str, *,
        session_id: str, attempt_index: int, timeout: float | None,
        attempts: list[dict[str, Any]],
    ) -> tuple[str, str, dict[str, Any]]:
        accumulated = first_content
        last_reasoning = ""
        chunk_budget = max(64, min(
            int(self.settings.continuation_max_tokens),
            int(self.settings.max_tokens),
        ))
        max_cont = max(0, int(self.settings.max_truncation_continuations))
        lower_budgets = [b for b in self._retry_budgets() if b < chunk_budget]
        instruction = (
            "\n\n【续写要求】上一条回复因输出预算被截断。请紧接已输出内容的断点"
            "继续输出剩余部分：不要重复已输出内容，不要重新开头，不要寒暄或解释，"
            "保持原格式与结构完整。"
        )
        for cont in range(1, max_cont + 1):
            continuation_messages = [
                *base_messages,
                {"role": "assistant", "content": accumulated[-6000:]},
                {"role": "user", "content": instruction},
            ]
            fitted, _ = self._fit_messages_bytes(continuation_messages)
            chunk_budgets = [chunk_budget, *lower_budgets]
            next_needed = False
            for b_index, b in enumerate(chunk_budgets, start=1):
                input_text = "\n".join(
                    str(item.get("content") or "") for item in fitted
                )
                diagnostic: dict[str, Any] = {
                    "agent": self.name,
                    "session_id": session_id,
                    "model": self.settings.model,
                    "attempt": attempt_index,
                    "continuation": cont,
                    "attempts": len(attempts) + 1,
                    "max_tokens": b,
                    "reasoning_effort": "low",
                    "input_chars": len(input_text),
                    "input_bytes": len(input_text.encode("utf-8")),
                    "task_truncated": False,
                    "original_task_bytes": None,
                    "sent_task_bytes": None,
                }
                try:
                    chunk, last_reasoning, chunk_meta = await self._chat(
                        fitted, timeout, max_tokens=b, reasoning_effort="low",
                    )
                except AdapterError as exc:
                    diagnostic["result"] = (
                        "payload_too_large" if self._payload_too_large(exc) else "error"
                    )
                    diagnostic["error"] = str(exc)[:300]
                    attempts.append(diagnostic)
                    if self._payload_too_large(exc) and b_index < len(chunk_budgets):
                        continue
                    self._attach_diagnostics(exc, attempts)
                    raise
                if chunk_meta.get("truncated"):
                    diagnostic["result"] = "truncated"
                    diagnostic["finish_reason"] = chunk_meta.get("finish_reason")
                    diagnostic["response_bytes"] = chunk_meta.get("response_bytes")
                    attempts.append(diagnostic)
                    accumulated += chunk
                    log.warning(
                        "WorkBuddy IPC 续写片段仍被截断：session=%s continuation=%d "
                        "max_tokens=%s finish_reason=%s",
                        session_id, cont, b, chunk_meta.get("finish_reason"),
                    )
                    next_needed = True
                    break
                diagnostic["result"] = "success"
                diagnostic["response_bytes"] = chunk_meta.get("response_bytes")
                attempts.append(diagnostic)
                accumulated += chunk
                return accumulated, last_reasoning, {
                    **chunk_meta,
                    "truncated": False,
                    "continuations": cont,
                    "continuation_recovered": True,
                    "output_budget": b,
                    "reasoning_effort_used": "low",
                    "retry_attempts": len(attempts),
                    "workbuddy_diagnostics": attempts,
                }
            if not next_needed:
                break
        raise AdapterRemoteError(
            "WorkBuddy 回复多段续写后仍被截断："
            f"最多续写 {max_cont} 段（每段 {chunk_budget} tokens）仍未完成。",
            payload={"diagnostics": attempts},
        )

    async def send_message(self, session_id: str, text: str, *,
                           timeout: float | None = None) -> MessageRef:
        async with self._send_lock:
            if session_id in self._fallback_sessions:
                return await self._send_via_fallback(
                    session_id, text, timeout, [],
                )
            history = self._history.setdefault(session_id, [])
            self._fit_history(history)
            base_messages = [*history, {"role": "user", "content": text}]
            budgets = [max(64, int(self.settings.max_tokens)), *self._retry_budgets()]
            compacted = bool(self._force_compact)
            self._force_compact = False
            attempts: list[dict[str, Any]] = []
            content = ""
            reasoning = ""
            metadata: dict[str, Any] = {}
            fit_info: dict[str, Any] = {}
            used_budget = budgets[0]
            used_effort = self.settings.reasoning_effort
            reserved_instruction_bytes = 0
            for index, budget in enumerate(budgets):
                if index == 0 and not compacted:
                    continue
                reserve_level = 1 if index == 0 else min(3, max(1, index))
                reserved_instruction_bytes = max(
                    reserved_instruction_bytes,
                    len(self._compact_instruction(reserve_level, budget).encode("utf-8")),
                )
            reserved_input_bytes = max(
                1, int(self.settings.max_input_bytes) - reserved_instruction_bytes,
            )
            reserved_task_bytes = max(
                1, int(self.settings.max_task_bytes) - reserved_instruction_bytes,
            )
            for attempt_index, budget in enumerate(budgets, start=1):
                if attempt_index == 1:
                    if compacted:
                        level = 1
                        body_messages = self._compact_messages(
                            base_messages, level=level,
                        )
                        instruction = self._compact_instruction(level, budget)
                    else:
                        body_messages = base_messages
                        instruction = ""
                else:
                    level = min(3, max(1, attempt_index - 1))
                    body_messages = self._compact_messages(
                        base_messages, level=level,
                    )
                    instruction = self._compact_instruction(level, budget)
                    compacted = True
                instruction_bytes = len(instruction.encode("utf-8"))
                fitted, fit_info = self._fit_messages_bytes(
                    body_messages,
                    max_input_bytes=reserved_input_bytes,
                    max_task_bytes=reserved_task_bytes,
                )
                if fit_info.get("task_truncated"):
                    truncation_payload = {
                        "task_truncated": True,
                        "original_task_bytes": fit_info["original_task_bytes"],
                        "sent_task_bytes": fit_info["sent_task_bytes"],
                        "max_task_bytes": int(self.settings.max_task_bytes),
                        "reserved_instruction_bytes": reserved_instruction_bytes,
                        "instruction_bytes": instruction_bytes,
                    }
                    if self.settings.reject_task_truncation:
                        error = AdapterError(
                            "WorkBuddy 当前任务文本 "
                            f"{fit_info['original_task_bytes']} bytes 超过可用上限 "
                            f"{reserved_task_bytes} bytes（已为输出限制预留 "
                            f"{reserved_instruction_bytes} bytes），"
                            "拒绝静默截断；请拆分任务、提高 max_task_bytes，"
                            "或设置 reject_task_truncation=false。"
                        )
                        setattr(error, "payload", {
                            **truncation_payload, "diagnostics": attempts,
                        })
                        raise error
                    log.warning(
                        "WorkBuddy IPC 任务文本已截断：session=%s original_bytes=%d "
                        "sent_bytes=%d max_task_bytes=%d",
                        session_id, fit_info["original_task_bytes"],
                        fit_info["sent_task_bytes"], int(self.settings.max_task_bytes),
                    )
                if instruction:
                    fitted[-1]["content"] = (
                        str(fitted[-1].get("content") or "") + instruction
                    )
                messages = fitted
                fit_info = {**fit_info, "instruction_bytes": instruction_bytes}
                effort = (
                    self.settings.reasoning_effort if attempt_index == 1 else "low"
                )
                input_text = "\n".join(
                    str(item.get("content") or "") for item in messages
                )
                diagnostic: dict[str, Any] = {
                    "agent": self.name,
                    "session_id": session_id,
                    "model": self.settings.model,
                    "attempt": attempt_index,
                    "attempts": len(budgets),
                    "max_tokens": budget,
                    "reasoning_effort": effort,
                    "input_chars": len(input_text),
                    "input_bytes": len(input_text.encode("utf-8")),
                    "task_truncated": bool(fit_info.get("task_truncated")),
                    "original_task_bytes": fit_info.get("original_task_bytes"),
                    "sent_task_bytes": fit_info.get("sent_task_bytes"),
                }
                try:
                    content, reasoning, metadata = await self._chat(
                        messages, timeout,
                        max_tokens=budget, reasoning_effort=effort,
                    )
                    if metadata.get("truncated"):
                        diagnostic["result"] = "truncated"
                        diagnostic["finish_reason"] = metadata.get("finish_reason")
                        diagnostic["response_bytes"] = metadata.get("response_bytes")
                        attempts.append(diagnostic)
                        log.warning(
                            "WorkBuddy IPC 回复被输出预算截断：session=%s attempt=%d "
                            "max_tokens=%s finish_reason=%s completion_tokens=%s",
                            session_id, attempt_index, budget,
                            metadata.get("finish_reason"),
                            (metadata.get("usage") or {}).get("completion_tokens"),
                        )
                        if self._fallback_for_session(session_id) is not None:
                            return await self._send_via_fallback(
                                session_id, text, timeout, attempts,
                                reason="workbuddy_ipc_truncated",
                            )
                        if (self.settings.continue_on_truncation
                                and int(self.settings.max_truncation_continuations) > 0):
                            content, reasoning, metadata = await self._continue_truncated(
                                body_messages, content,
                                session_id=session_id, attempt_index=attempt_index,
                                timeout=timeout, attempts=attempts,
                            )
                            used_budget = int(
                                metadata.get("output_budget") or budget
                            )
                            used_effort = "low"
                            break
                        raise AdapterRemoteError(
                            "WorkBuddy 回复被 max_tokens 截断（finish_reason="
                            f"{metadata.get('finish_reason')}，budget={budget}）；"
                            "为避免把不完整方案带入讨论，已停止。请配置 fallback_acp、"
                            "启用 continue_on_truncation、降低任务复杂度或提高 max_tokens。",
                            payload={"diagnostics": attempts},
                        )
                    diagnostic["result"] = "success"
                    diagnostic["response_bytes"] = metadata.get("response_bytes")
                    attempts.append(diagnostic)
                    used_budget = budget
                    used_effort = effort
                    log.info(
                        "WorkBuddy IPC 完成：agent=%s session=%s attempt=%d/%d "
                        "max_tokens=%s reasoning_effort=%s input_chars=%d "
                        "input_bytes=%d response_bytes=%s result=success",
                        self.name, session_id, attempt_index, len(budgets),
                        budget, effort, diagnostic["input_chars"],
                        diagnostic["input_bytes"], diagnostic.get("response_bytes"),
                    )
                    break
                except AdapterError as exc:
                    if diagnostic.get("result") == "truncated":
                        self._attach_diagnostics(exc, attempts)
                        raise
                    diagnostic["result"] = (
                        "payload_too_large" if self._payload_too_large(exc) else "error"
                    )
                    diagnostic["error"] = str(exc)[:300]
                    attempts.append(diagnostic)
                    if not self._payload_too_large(exc):
                        self._attach_diagnostics(exc, attempts)
                        raise
                    log.warning(
                        "WorkBuddy IPC 响应超限：agent=%s session=%s attempt=%d/%d "
                        "max_tokens=%s reasoning_effort=%s input_chars=%d "
                        "input_bytes=%d result=payload_too_large error=%s",
                        self.name, session_id, attempt_index, len(budgets),
                        budget, effort, diagnostic["input_chars"],
                        diagnostic["input_bytes"], diagnostic["error"],
                    )
                    if attempt_index >= len(budgets):
                        if self._fallback_for_session(session_id) is not None:
                            return await self._send_via_fallback(
                                session_id, text, timeout, attempts,
                            )
                        raise AdapterRemoteError(
                            "WorkBuddy 响应超过 IPC inline 限制（E_PAYLOAD_TOO_LARGE）："
                            f"已尝试 {len(budgets)} 次，输出预算 {budgets}；"
                            f"最后阶段 {budget} tokens 仍失败：{exc}",
                            payload={"diagnostics": attempts},
                        ) from exc
                    log.warning(
                        "WorkBuddy IPC 重试 %d/%d：压缩上下文并降低输出预算 %s -> %s",
                        attempt_index + 1, len(budgets), budget, budgets[attempt_index],
                    )
            history.extend([
                {"role": "user", "content": text},
                {"role": "assistant", "content": content},
            ])
            limit = max(0, int(self.settings.history_limit)) * 2
            if limit and len(history) > limit:
                del history[:-limit]
            self._fit_history(history)
            message_id = f"wbipc-{uuid4().hex}"
            self._replies[message_id] = AgentReply(
                session_id=session_id, text=content,
                provider_message_id=message_id, stop_reason="end_turn",
                usage=(metadata.get("usage") or {}),
                metadata={
                    **metadata, "model": self.settings.model,
                    "reasoning_chars": len(reasoning),
                    "response_compacted": compacted,
                    "output_budget": used_budget,
                    "reasoning_effort_used": used_effort,
                    "retry_attempts": len(attempts),
                    "workbuddy_diagnostics": attempts,
                    "task_truncated": bool(fit_info.get("task_truncated")),
                    "original_task_bytes": fit_info.get("original_task_bytes"),
                    "sent_task_bytes": fit_info.get("sent_task_bytes"),
                    "history_truncated": bool(fit_info.get("history_truncated")),
                },
            )
            return MessageRef(session_id=session_id, message_id=message_id,
                              metadata={"cache": True})

    async def wait_response(self, ref: MessageRef, *, timeout: float | None = None) -> AgentReply:
        if ref.metadata.get("fallback") == "acp":
            entry = self._fallback_refs.get(ref.message_id)
            ipc_session = ""
            if entry is not None:
                fallback, acp_session, attempts, ipc_session = entry
            else:
                ipc_session = str(
                    ref.metadata.get("ipc_session_id")
                    or ref.metadata.get("fallback_session_id")
                    or ref.session_id
                )
                acp_session = str(
                    ref.metadata.get("fallback_session_id") or ref.session_id
                )
                attempts = []
                fallback = self._fallback_for_session(ipc_session)
            if fallback is None:
                raise AdapterError("ACP 长响应回退适配器不可用")
            try:
                reply = await fallback.wait_response(ref, timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, AdapterError):
                    self._attach_diagnostics(exc, attempts)
                raise
            if entry is not None:
                self._fallback_refs.pop(ref.message_id, None)
            if ipc_session:
                self._fallback_sessions.setdefault(ipc_session, acp_session)
            reason = (
                str(ref.metadata.get("fallback_reason") or "")
                or ("workbuddy_ipc_payload_too_large" if attempts else "acp_session_pinned")
            )
            reply.metadata = {
                **(reply.metadata or {}),
                "fallback_used": "acp",
                "fallback_session_id": acp_session,
                "fallback_reason": reason,
                "ipc_diagnostics": attempts,
            }
            return reply
        reply = self._replies.pop(ref.message_id, None)
        if reply is None:
            raise AdapterError(f"未知的 WorkBuddy IPC 消息引用：{ref.message_id}")
        return reply

    async def recover_reply(self, session_id: str, ref: MessageRef) -> AgentReply | None:
        if ref.metadata.get("fallback") == "acp":
            ipc_session = str(ref.metadata.get("ipc_session_id") or session_id)
            fallback = self._fallback_for_session(ipc_session)
            if fallback is None:
                return None
            acp_session = str(
                ref.metadata.get("fallback_session_id") or ref.session_id
            )
            try:
                reply = await fallback.recover_reply(acp_session, ref)
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, AdapterError):
                    self._attach_diagnostics(exc, [])
                raise
            if reply is not None:
                self._fallback_sessions.setdefault(ipc_session, acp_session)
                reply.metadata = {
                    **(reply.metadata or {}),
                    "fallback_used": "acp",
                    "fallback_session_id": acp_session,
                    "fallback_reason": "workbuddy_ipc_payload_too_large",
                }
            return reply
        # chat 接口是无状态调用，无法在重启后关联；保持 UNKNOWN。
        return None

    def _fallback_transport(
        self, session_id: str,
    ) -> tuple[str | None, AgentAdapter | None]:
        acp_session = self._fallback_sessions.get(session_id)
        fallback = (
            self._fallback_adapter
            or self._fallback_adapters.get(session_id)
        )
        return acp_session, fallback

    async def cancel_wait(self, session_id: str) -> None:
        acp_session, fallback = self._fallback_transport(session_id)
        if acp_session and fallback is not None:
            await fallback.cancel_wait(acp_session)
            return
        log.warning("WorkBuddy IPC chat 为同步调用，无法中止正在进行的请求。")

    async def remote_abort(self, session_id: str) -> None:
        acp_session, fallback = self._fallback_transport(session_id)
        if acp_session and fallback is not None:
            await fallback.remote_abort(acp_session)
            return
        raise AdapterError("WorkBuddy IPC chat 接口不提供远端取消。")

    async def cancel(self, session_id: str) -> None:
        acp_session, fallback = self._fallback_transport(session_id)
        if acp_session and fallback is not None:
            await fallback.cancel(acp_session)
            return
        await self.cancel_wait(session_id)

    async def aclose(self) -> None:
        fallbacks: list[AgentAdapter] = []
        if self._fallback_adapter is not None:
            fallbacks.append(self._fallback_adapter)
            self._fallback_adapter = None
        fallbacks.extend(self._fallback_adapters.values())
        self._fallback_adapters.clear()
        seen: set[int] = set()
        for fallback in fallbacks:
            if id(fallback) in seen:
                continue
            seen.add(id(fallback))
            try:
                await fallback.aclose()
            except Exception:  # noqa: BLE001
                pass
        client = self._client
        self._client = None
        self._pipe = None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
