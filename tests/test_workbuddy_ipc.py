from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from agentorchestrator.adapters.workbuddy_acp import WorkBuddyAcpAdapter
from agentorchestrator.adapters.workbuddy_ipc import WorkBuddyIpcAdapter
from agentorchestrator.config import WorkBuddyAcpSettings, WorkBuddyIpcSettings

from conftest import FakeAuth, run


class _QueueStream(httpx.AsyncByteStream):
    def __init__(self, queue: asyncio.Queue) -> None:
        self.queue = queue

    async def __aiter__(self):
        while True:
            item = await self.queue.get()
            if item is None:
                return
            yield item

    async def aclose(self) -> None:
        return None


def _sse_event(payload: dict) -> bytes:
    return f"event: message\ndata: {json.dumps(payload)}\n\n".encode("utf-8")


class _FakeAcpHttp(httpx.AsyncBaseTransport):
    def __init__(self, *, auto_reply: bool = True) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.auto_reply = auto_reply
        self.requests: list[tuple[httpx.Request, dict]] = []
        self._prompt_counter = 0

    def push(self, payload: dict) -> None:
        self.queue.put_nowait(_sse_event(payload))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/openapi/v2/tasks"):
            return httpx.Response(200, json={"tasks": [], "total": 0})
        if request.method == "GET" and path.startswith("/openapi/v2/tasks/"):
            return httpx.Response(200, json={
                "task_id": "t1", "status": "idle",
                "link": "https://acp.test/sessions/t1", "token": "tok1",
            })
        if request.method == "GET":
            return httpx.Response(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "acp-connection-id": "conn-1",
                },
                stream=_QueueStream(self.queue),
            )
        body = json.loads(request.content or b"{}")
        self.requests.append((request, body))
        if path.endswith("/openapi/v2/tasks"):
            return httpx.Response(200, json={
                "task_id": "t1", "status": "idle",
                "link": "https://acp.test/sessions/t1", "token": "tok1",
            })
        method = body.get("method")
        if method in ("initialize", "session/load"):
            self.push({"jsonrpc": "2.0", "id": body["id"], "result": {}})
        elif method == "session/prompt":
            self._prompt_counter += 1
            if self.auto_reply:
                self.push({
                    "jsonrpc": "2.0", "method": "session/update",
                    "params": {
                        "sessionId": "t1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "hello world"},
                        },
                    },
                })
                self.push({
                    "jsonrpc": "2.0", "id": body["id"],
                    "result": {"stopReason": "end_turn", "usage": {"total": 3}},
                })
        return httpx.Response(200, json={})


def test_parse_sse_extracts_content_and_usage() -> None:
    text = (
        'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"O"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"K"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":""}}],"usage":{"total_tokens":3}}\n\n'
        "data: [DONE]\n\n"
    )
    content, reasoning, usage = WorkBuddyIpcAdapter.parse_sse(text)
    assert content == "OK"
    assert reasoning == ""
    assert usage == {"total_tokens": 3}


class FakeChat:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def __call__(self, messages: list[dict[str, str]]) -> str:
        self.calls.append([dict(item) for item in messages])
        return f"回复{len(self.calls)}"


def test_ipc_adapter_keeps_per_session_history() -> None:
    fake = FakeChat()
    settings = WorkBuddyIpcSettings(history_limit=2)
    adapter = WorkBuddyIpcAdapter("workbuddy", settings, chat_fn=fake)

    async def scenario() -> tuple[str, str, str, object]:
        session_id = await adapter.create_session("run1")
        first = await adapter.chat(session_id, "第一个问题")
        second = await adapter.chat(session_id, "第二个问题")
        other_session = await adapter.create_session("run2")
        third = await adapter.chat(other_session, "新会话")
        health = await adapter.health_check()
        await adapter.aclose()
        return first.text, second.text, third.text, health

    first, second, third, health = run(scenario())
    assert first == "回复1"
    assert second == "回复2"
    assert third == "回复3"
    assert health.ok

    # 第二次调用应携带上一轮 user/assistant
    assert fake.calls[1][0]["content"] == "第一个问题"
    assert fake.calls[1][1]["content"] == "回复1"
    assert fake.calls[1][2]["content"] == "第二个问题"
    # 新 run 的会话不应看到 run1 的历史
    assert fake.calls[2] == [{"role": "user", "content": "新会话"}]

def test_ipc_list_models_filters_cli_models() -> None:
    import base64
    import json

    settings = WorkBuddyIpcSettings()
    adapter = WorkBuddyIpcAdapter("workbuddy", settings)
    payload = {
        "code": 0,
        "data": {
            "agents": [{"name": "cli", "models": ["auto", "glm-5.4"]}],
            "models": [
                {"id": "auto", "name": "Auto", "isDefault": True},
                {"id": "glm-5.4", "name": "GLM-5.4"},
                {"id": "hidden", "name": "Hidden"},
            ],
        },
    }
    body = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")

    async def fake_invoke(request, timeout):
        return {"status": 200, "body_b64": body}

    adapter._invoke = fake_invoke  # type: ignore[method-assign]

    result = run(adapter.list_models())
    assert result["current"] == "auto"
    assert [item["id"] for item in result["models"]] == ["auto", "glm-5.4"]

def test_ipc_limits_output_tokens_and_tightens_retry() -> None:
    import base64
    import json

    from agentorchestrator.adapters.base import AdapterRemoteError

    requests: list[dict] = []

    def sse(text: str) -> str:
        raw = (
            'data: {"choices":[{"delta":{"content":"' + text + '"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return base64.b64encode(raw.encode("utf-8")).decode("ascii")

    async def fake_invoke(request, timeout):
        body = json.loads(base64.b64decode(request["body_b64"]).decode("utf-8"))
        requests.append(body)
        if len(requests) == 1:
            raise AdapterRemoteError(
                "WorkBuddy IPC 错误（E_PAYLOAD_TOO_LARGE）："
                "response exceeds inline limit of 655360 bytes"
            )
        return {"status": 200, "body_b64": sse("精简后的答复")}

    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(
            max_tokens=2048, retry_max_tokens=[1024, 512, 256],
            reasoning_effort="low",
        ),
    )
    adapter._invoke = fake_invoke  # type: ignore[method-assign]

    async def scenario():
        session_id = await adapter.create_session("run1")
        return await adapter.chat(session_id, "请给出很长的方案")

    reply = run(scenario())
    assert reply.text == "精简后的答复"
    assert len(requests) == 2
    assert requests[0]["max_tokens"] == 2048
    assert requests[0]["reasoning_effort"] == "low"
    assert requests[1]["max_tokens"] == 1024
    assert requests[1]["reasoning_effort"] == "low"
    assert "输出限制" in requests[1]["messages"][-1]["content"]
    assert reply.metadata["output_budget"] == 1024
    assert reply.metadata["retry_attempts"] == 2
    assert [item["result"] for item in reply.metadata["workbuddy_diagnostics"]] == [
        "payload_too_large", "success",
    ]


def test_ipc_retries_descending_budgets_until_success_or_final_error() -> None:
    import base64
    import json

    from agentorchestrator.adapters.base import AdapterRemoteError

    def sse(text: str) -> str:
        raw = (
            'data: {"choices":[{"delta":{"content":"' + text + '"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return base64.b64encode(raw.encode("utf-8")).decode("ascii")

    def make_adapter(failures: int):
        requests: list[dict] = []

        async def fake_invoke(request, timeout):
            body = json.loads(base64.b64decode(request["body_b64"]).decode("utf-8"))
            requests.append(body)
            if len(requests) <= failures:
                raise AdapterRemoteError(
                    "WorkBuddy IPC 错误（E_PAYLOAD_TOO_LARGE）："
                    "response exceeds inline limit of 655360 bytes"
                )
            return {"status": 200, "body_b64": sse("最小结论")}

        adapter = WorkBuddyIpcAdapter(
            "workbuddy",
            WorkBuddyIpcSettings(
                max_tokens=2048, retry_max_tokens=[1024, 512, 256],
            ),
        )
        adapter._invoke = fake_invoke  # type: ignore[method-assign]
        return adapter, requests

    adapter, requests = make_adapter(failures=2)

    async def scenario_ok():
        session_id = await adapter.create_session("run-ok")
        return await adapter.chat(session_id, "请给出完整方案")

    reply = run(scenario_ok())
    assert reply.text == "最小结论"
    assert [item["max_tokens"] for item in requests] == [2048, 1024, 512]
    assert "严格输出限制" in requests[2]["messages"][-1]["content"]
    assert reply.metadata["output_budget"] == 512
    assert reply.metadata["retry_attempts"] == 3

    adapter2, requests2 = make_adapter(failures=99)

    async def scenario_fail():
        session_id = await adapter2.create_session("run-fail")
        await adapter2.chat(session_id, "请给出完整方案")

    with pytest.raises(AdapterRemoteError, match="已尝试 4 次") as exc_info:
        run(scenario_fail())
    assert [item["max_tokens"] for item in requests2] == [2048, 1024, 512, 256]
    assert "最小输出限制" in requests2[3]["messages"][-1]["content"]
    assert "输出预算 [2048, 1024, 512, 256]" in str(exc_info.value)
    assert len(exc_info.value.payload["diagnostics"]) == 4
    assert [item["result"] for item in exc_info.value.payload["diagnostics"]] == [
        "payload_too_large", "payload_too_large",
        "payload_too_large", "payload_too_large",
    ]


def test_ipc_wbipc_error_chain_retries_through_map_error() -> None:
    import base64
    import json

    class FakeWbipcError(Exception):
        def __init__(self, code: str, message: str) -> None:
            super().__init__(f"{code}: {message}")
            self.code = code
            self.message = message

    class FakeModule:
        WbipcError = FakeWbipcError

    class FakePipe:
        def __init__(self, body_b64: str) -> None:
            self.body_b64 = body_b64
            self.calls: list[dict] = []

        def invoke(self, method: str, request: dict, timeout=60.0):
            assert method == "http.fetch"
            self.calls.append(request)
            if len(self.calls) == 1:
                raise FakeWbipcError(
                    "E_PAYLOAD_TOO_LARGE",
                    "response exceeds inline limit of 655360 bytes",
                )
            return {"status": 200, "body_b64": self.body_b64}

    raw = (
        'data: {"choices":[{"delta":{"content":"链路重试成功"}}]}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    pipe = FakePipe(base64.b64encode(raw).decode("ascii"))
    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(
            max_tokens=2048, retry_max_tokens=[1024, 512, 256],
        ),
    )
    adapter._module = FakeModule()
    adapter._pipe = pipe

    async def scenario():
        session_id = await adapter.create_session("run-ipc-chain")
        return await adapter.chat(session_id, "请给出方案")

    reply = run(scenario())
    assert reply.text == "链路重试成功"
    assert len(pipe.calls) == 2
    first = json.loads(base64.b64decode(pipe.calls[0]["body_b64"]))
    second = json.loads(base64.b64decode(pipe.calls[1]["body_b64"]))
    assert first["max_tokens"] == 2048
    assert second["max_tokens"] == 1024
    assert reply.metadata["retry_attempts"] == 2
    assert reply.metadata["workbuddy_diagnostics"][0]["result"] == "payload_too_large"


def test_ipc_caps_current_task_and_history_input_bytes() -> None:
    import base64
    import json

    captured: list[list[dict]] = []

    async def fake_invoke(request, timeout):
        body = json.loads(base64.b64decode(request["body_b64"]).decode("utf-8"))
        captured.append(body["messages"])
        raw = (
            'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return {
            "status": 200,
            "body_b64": base64.b64encode(raw).decode("ascii"),
        }

    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(
            max_input_bytes=1024, max_task_bytes=512, max_tokens=256,
            retry_max_tokens=[], reject_task_truncation=False,
        ),
    )
    adapter._invoke = fake_invoke  # type: ignore[method-assign]
    adapter._history["run-input"] = [
        {"role": "user", "content": "旧问题" * 300},
        {"role": "assistant", "content": "旧回答" * 300},
    ]

    async def scenario():
        ref = await adapter.send_message("run-input", "当前任务描述" * 500)
        return await adapter.wait_response(ref)

    reply = run(scenario())
    assert reply.text == "OK"
    messages = captured[0]
    last_bytes = len(messages[-1]["content"].encode("utf-8"))
    total_bytes = sum(len(item["content"].encode("utf-8")) for item in messages)
    assert last_bytes <= 512
    assert total_bytes <= 1024
    assert "内容过长，已截断" in messages[-1]["content"]
    assert messages[-1]["content"].startswith("当前任务描述")
    assert reply.metadata["task_truncated"] is True
    assert reply.metadata["original_task_bytes"] > reply.metadata["sent_task_bytes"]


def test_ipc_rejects_task_truncation_by_default() -> None:
    from agentorchestrator.adapters.base import AdapterError

    calls: list[dict] = []

    async def fake_invoke(request, timeout):
        calls.append(request)
        return {"status": 200, "body_b64": ""}

    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(
            max_input_bytes=1024, max_task_bytes=512, max_tokens=256,
            retry_max_tokens=[],
        ),
    )
    adapter._invoke = fake_invoke  # type: ignore[method-assign]

    async def scenario():
        ref = await adapter.send_message("run-reject", "关键任务约束" * 300)
        return await adapter.wait_response(ref)

    with pytest.raises(AdapterError, match="拒绝静默截断") as exc_info:
        run(scenario())
    assert calls == []
    assert exc_info.value.payload["task_truncated"] is True
    assert exc_info.value.payload["original_task_bytes"] > 512


def test_ipc_compacted_instruction_respects_input_budget() -> None:
    import base64
    import json

    from agentorchestrator.adapters.base import AdapterRemoteError

    captured: list[list[dict]] = []

    def sse(text: str) -> str:
        raw = (
            'data: {"choices":[{"delta":{"content":"' + text + '"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return base64.b64encode(raw.encode("utf-8")).decode("ascii")

    async def fake_invoke(request, timeout):
        body = json.loads(base64.b64decode(request["body_b64"]).decode("utf-8"))
        captured.append(body["messages"])
        if len(captured) == 1:
            raise AdapterRemoteError(
                "WorkBuddy IPC 错误（E_PAYLOAD_TOO_LARGE）：inline limit 655360"
            )
        return {"status": 200, "body_b64": sse("OK")}

    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(
            max_input_bytes=1024, max_task_bytes=512,
            reject_task_truncation=False,
        ),
    )
    adapter._invoke = fake_invoke  # type: ignore[method-assign]

    async def scenario():
        ref = await adapter.send_message("run-compact-bytes", "任务" * 30)
        return await adapter.wait_response(ref)

    reply = run(scenario())
    assert reply.text == "OK"
    assert reply.metadata["task_truncated"] is False
    assert len(captured) == 2
    compacted = captured[1]
    total_bytes = sum(len(item["content"].encode("utf-8")) for item in compacted)
    last_bytes = len(compacted[-1]["content"].encode("utf-8"))
    assert total_bytes <= 1024
    assert last_bytes <= 512
    assert "输出限制" in compacted[-1]["content"]
    assert compacted[-1]["content"].endswith("大段清单。")


def test_ipc_preserves_prior_diagnostics_on_mixed_terminal_error() -> None:
    import base64
    import json

    from agentorchestrator.adapters.base import AdapterRemoteError, AdapterTimeout

    calls = 0

    async def fake_invoke(request, timeout):
        nonlocal calls
        calls += 1
        json.loads(base64.b64decode(request["body_b64"]).decode("utf-8"))
        if calls <= 2:
            raise AdapterRemoteError(
                "WorkBuddy IPC 错误（E_PAYLOAD_TOO_LARGE）：inline limit 655360"
            )
        raise AdapterTimeout("等待超时")

    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(max_tokens=2048, retry_max_tokens=[1024, 512, 256]),
    )
    adapter._invoke = fake_invoke  # type: ignore[method-assign]

    async def scenario():
        ref = await adapter.send_message("run-mixed", "请给出方案")
        return await adapter.wait_response(ref)

    with pytest.raises(AdapterTimeout) as exc_info:
        run(scenario())
    assert calls == 3
    diagnostics = exc_info.value.payload["diagnostics"]
    assert len(diagnostics) == 3
    assert [item["result"] for item in diagnostics] == [
        "payload_too_large", "payload_too_large", "error",
    ]


def test_ipc_falls_back_to_acp_after_all_payload_retries() -> None:
    import base64
    import json

    from agentorchestrator.adapters.base import AgentAdapter, AgentReply, MessageRef

    class FakeFallback(AgentAdapter):
        kind = "test"

        def __init__(self, name: str) -> None:
            super().__init__(name)
            self.sent: list[str] = []

        async def health_check(self):
            from agentorchestrator.adapters.base import HealthStatus
            return HealthStatus(True)

        async def create_session(self, run_id, config=None):
            return f"acp-session-{run_id}"

        async def send_message(self, session_id, text, *, timeout=None):
            self.sent.append(text)
            return MessageRef(
                session_id=session_id, message_id=f"acp-msg-{len(self.sent)}",
                metadata={"rpc_id": len(self.sent), "fallback": "acp"},
            )

        async def wait_response(self, ref, *, timeout=None):
            return AgentReply(
                session_id=ref.session_id, text="ACP 长响应结果",
                provider_message_id=ref.message_id,
            )

        async def cancel(self, session_id):
            return None

    class FakeWbipcError(Exception):
        def __init__(self, code: str, message: str) -> None:
            super().__init__(f"{code}: {message}")
            self.code = code
            self.message = message

    class FakeModule:
        WbipcError = FakeWbipcError

    class FakePipe:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        def invoke(self, method: str, request: dict, timeout=60.0):
            self.calls.append(request)
            raise FakeWbipcError(
                "E_PAYLOAD_TOO_LARGE",
                "response exceeds inline limit of 655360 bytes",
            )

    fallback = FakeFallback("workbuddy_acp")
    pipe = FakePipe()
    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(max_tokens=2048, retry_max_tokens=[1024, 512, 256]),
        fallback_adapter=fallback,
    )
    adapter._module = FakeModule()
    adapter._pipe = pipe

    async def scenario():
        session_id = await adapter.create_session("run-fallback")
        adapter._history[session_id] = [
            {"role": "user", "content": "旧问题"},
            {"role": "assistant", "content": "旧回答"},
        ]
        reply = await adapter.chat(session_id, "请生成较长方案")
        follow_up = await adapter.chat(session_id, "后续追问")
        await adapter.aclose()
        return reply, follow_up

    reply, follow_up = run(scenario())
    assert reply.text == "ACP 长响应结果"
    assert follow_up.text == "ACP 长响应结果"
    assert len(pipe.calls) == 4
    assert len(fallback.sent) == 2
    assert "旧问题" in fallback.sent[0]
    assert "旧回答" in fallback.sent[0]
    assert fallback.sent[0].endswith("【当前请求】\n请生成较长方案")
    assert fallback.sent[1] == "后续追问"
    assert reply.metadata["fallback_used"] == "acp"
    assert len(reply.metadata["ipc_diagnostics"]) == 4
    budgets = [
        json.loads(base64.b64decode(call["body_b64"]))["max_tokens"]
        for call in pipe.calls
    ]
    assert budgets == [2048, 1024, 512, 256]


def test_ipc_falls_back_to_real_acp_and_pins_follow_up_messages() -> None:
    import base64

    class FakeWbipcError(Exception):
        def __init__(self, code: str, message: str) -> None:
            super().__init__(f"{code}: {message}")
            self.code = code
            self.message = message

    class FakeModule:
        WbipcError = FakeWbipcError

    class FakePipe:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        def invoke(self, method: str, request: dict, timeout=60.0):
            self.calls.append(request)
            raise FakeWbipcError(
                "E_PAYLOAD_TOO_LARGE",
                "response exceeds inline limit of 655360 bytes",
            )

    transport = _FakeAcpHttp(auto_reply=True)
    pipe = FakePipe()

    async def scenario():
        async with httpx.AsyncClient(transport=transport) as control, \
                httpx.AsyncClient(transport=transport) as acp:
            acp_adapter = WorkBuddyAcpAdapter(
                "workbuddy_acp",
                WorkBuddyAcpSettings(
                    base_url="https://control.test", timeout=3, poll_interval=0.01,
                ),
                auth=FakeAuth(), control_client=control, acp_client=acp,
            )
            adapter = WorkBuddyIpcAdapter(
                "workbuddy",
                WorkBuddyIpcSettings(
                    max_tokens=2048, retry_max_tokens=[1024, 512, 256],
                ),
                fallback_adapter=acp_adapter,
            )
            adapter._module = FakeModule()
            adapter._pipe = pipe
            try:
                session_id = await adapter.create_session("run-real-acp")
                first = await adapter.chat(session_id, "第一次请求")
                second = await adapter.chat(session_id, "第二次请求")
                return first, second, len(pipe.calls)
            finally:
                await adapter.aclose()

    first, second, ipc_calls = run(scenario())
    assert first.text == "hello world"
    assert second.text == "hello world"
    assert ipc_calls == 4
    assert first.metadata["fallback_used"] == "acp"
    assert len(first.metadata["ipc_diagnostics"]) == 4
    assert second.metadata["fallback_used"] == "acp"
    assert second.metadata["fallback_reason"] == "acp_session_pinned"
    prompts = [
        body for _request, body in transport.requests
        if body.get("method") == "session/prompt"
    ]
    assert len(prompts) == 2
    assert prompts[0]["params"]["prompt"][0]["text"] == "第一次请求"
    assert prompts[1]["params"]["prompt"][0]["text"] == "第二次请求"


def test_acp_recovery_reconnects_original_task_after_restart() -> None:
    transport = _FakeAcpHttp(auto_reply=False)

    async def scenario():
        async with httpx.AsyncClient(transport=transport) as control1, \
                httpx.AsyncClient(transport=transport) as acp1:
            first = WorkBuddyAcpAdapter(
                "workbuddy_acp",
                WorkBuddyAcpSettings(
                    base_url="https://control.test", timeout=3, poll_interval=0.01,
                ),
                auth=FakeAuth(), control_client=control1, acp_client=acp1,
            )
            session_id = await first.create_session("run-recover")
            ref = await first.send_message(session_id, "长任务")
            await first.aclose()
            rpc_id = ref.metadata["rpc_id"]

        async with httpx.AsyncClient(transport=transport) as control2, \
                httpx.AsyncClient(transport=transport) as acp2:
            restored = WorkBuddyAcpAdapter(
                "workbuddy_acp",
                WorkBuddyAcpSettings(
                    base_url="https://control.test", timeout=3, poll_interval=0.01,
                ),
                auth=FakeAuth(), control_client=control2, acp_client=acp2,
            )
            try:
                task = asyncio.create_task(restored.wait_response(ref, timeout=5))
                await asyncio.sleep(0.2)
                transport.push({
                    "jsonrpc": "2.0", "method": "session/update",
                    "params": {
                        "sessionId": "t1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "恢复后的长响应"},
                        },
                    },
                })
                transport.push({
                    "jsonrpc": "2.0", "id": rpc_id,
                    "result": {"stopReason": "end_turn", "usage": {"total": 5}},
                })
                reply = await task
                return reply
            finally:
                await restored.aclose()

    reply = run(scenario())
    assert reply.text == "恢复后的长响应"
    methods = [body.get("method") for _request, body in transport.requests]
    assert methods.count("initialize") == 2
    assert methods.count("session/load") == 2
    assert methods.count("session/prompt") == 1


def test_ipc_fallback_setup_failure_keeps_ipc_diagnostics() -> None:
    from agentorchestrator.adapters.base import AdapterAuthError, AgentAdapter

    class FakeWbipcError(Exception):
        def __init__(self, code: str, message: str) -> None:
            super().__init__(f"{code}: {message}")
            self.code = code
            self.message = message

    class FakeModule:
        WbipcError = FakeWbipcError

    class FakePipe:
        def __init__(self) -> None:
            self.calls = 0

        def invoke(self, method: str, request: dict, timeout=60.0):
            self.calls += 1
            raise FakeWbipcError(
                "E_PAYLOAD_TOO_LARGE",
                "response exceeds inline limit of 655360 bytes",
            )

    class FailingFallback(AgentAdapter):
        kind = "test"

        async def health_check(self):
            from agentorchestrator.adapters.base import HealthStatus
            return HealthStatus(True)

        async def create_session(self, run_id, config=None):
            raise AdapterAuthError("ACP OAuth 未授权")

        async def send_message(self, session_id, text, *, timeout=None):
            raise AssertionError("不应进入发送阶段")

        async def wait_response(self, ref, *, timeout=None):
            raise AssertionError("不应进入等待阶段")

        async def cancel(self, session_id):
            return None

    pipe = FakePipe()
    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(max_tokens=2048, retry_max_tokens=[1024, 512, 256]),
        fallback_adapter=FailingFallback("fallback"),
    )
    adapter._module = FakeModule()
    adapter._pipe = pipe

    async def scenario():
        session_id = await adapter.create_session("run-fallback-fail")
        await adapter.chat(session_id, "请给出方案")

    with pytest.raises(AdapterAuthError, match="OAuth") as exc_info:
        run(scenario())
    assert pipe.calls == 4
    assert len(exc_info.value.payload["diagnostics"]) == 4
    assert all(
        item["result"] == "payload_too_large"
        for item in exc_info.value.payload["diagnostics"]
    )


def test_truncated_ipc_reply_routes_to_acp_or_fails_explicitly() -> None:
    import base64

    from agentorchestrator.adapters.base import (
        AdapterRemoteError,
        AgentAdapter,
        AgentReply,
        MessageRef,
    )

    class FakeFallback(AgentAdapter):
        kind = "test"

        def __init__(self) -> None:
            super().__init__("fallback")
            self.sent: list[str] = []

        async def health_check(self):
            from agentorchestrator.adapters.base import HealthStatus
            return HealthStatus(True)

        async def create_session(self, run_id, config=None):
            return f"acp-{run_id}"

        async def send_message(self, session_id, text, *, timeout=None):
            self.sent.append(text)
            return MessageRef(session_id=session_id, message_id="acp-1")

        async def wait_response(self, ref, *, timeout=None):
            return AgentReply(session_id=ref.session_id, text="ACP 完整回答")

        async def cancel(self, session_id):
            return None

    raw = (
        'data: {"choices":[{"delta":{"content":"被截断的回答"},"finish_reason":"length"}]}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    body_b64 = base64.b64encode(raw).decode("ascii")

    class FakePipe:
        def __init__(self) -> None:
            self.calls = 0

        def invoke(self, method: str, request: dict, timeout=60.0):
            self.calls += 1
            return {"status": 200, "body_b64": body_b64}

    async def scenario(adapter):
        session_id = await adapter.create_session("run-truncated")
        return await adapter.chat(session_id, "请输出完整方案")

    fallback = FakeFallback()
    pipe = FakePipe()
    with_fallback = WorkBuddyIpcAdapter(
        "workbuddy", WorkBuddyIpcSettings(fallback_acp=None),
        fallback_adapter=fallback,
    )
    with_fallback._pipe = pipe
    reply = run(scenario(with_fallback))
    assert reply.text == "ACP 完整回答"
    assert fallback.sent == ["请输出完整方案"]
    assert reply.metadata["fallback_used"] == "acp"
    assert reply.metadata["fallback_reason"] == "workbuddy_ipc_truncated"
    assert reply.metadata["ipc_diagnostics"][0]["result"] == "truncated"

    pipe2 = FakePipe()
    no_fallback = WorkBuddyIpcAdapter(
        "workbuddy", WorkBuddyIpcSettings(continue_on_truncation=False),
    )
    no_fallback._pipe = pipe2
    with pytest.raises(AdapterRemoteError, match="截断") as exc_info:
        run(scenario(no_fallback))
    assert pipe2.calls == 1
    assert exc_info.value.payload["diagnostics"][0]["result"] == "truncated"


def test_truncated_ipc_reply_continues_without_acp() -> None:
    import base64
    import json

    def sse(text: str, finish_reason: str) -> str:
        payload = {
            "choices": [{
                "delta": {"content": text}, "finish_reason": finish_reason,
            }],
        }
        raw = f"data: {json.dumps(payload, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
        return base64.b64encode(raw.encode("utf-8")).decode("ascii")

    responses = [sse("方案前半部分。", "length"), sse("方案后半部分。", "stop")]

    class FakePipe:
        def __init__(self) -> None:
            self.requests: list[dict] = []

        def invoke(self, method: str, request: dict, timeout=60.0):
            self.requests.append(request)
            return {"status": 200, "body_b64": responses[len(self.requests) - 1]}

    pipe = FakePipe()
    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(
            max_tokens=1024, retry_max_tokens=[512, 256],
            continue_on_truncation=True, max_truncation_continuations=3,
        ),
    )
    adapter._pipe = pipe

    async def scenario():
        session_id = await adapter.create_session("run-continue")
        return await adapter.chat(session_id, "请输出完整方案")

    reply = run(scenario())
    assert reply.text == "方案前半部分。方案后半部分。"
    assert len(pipe.requests) == 2
    first_body = json.loads(base64.b64decode(pipe.requests[0]["body_b64"]))
    second_body = json.loads(base64.b64decode(pipe.requests[1]["body_b64"]))
    assert first_body["max_tokens"] == 1024
    assert second_body["max_tokens"] == 1024
    assert "续写要求" in second_body["messages"][-1]["content"]
    assert reply.metadata["continuation_recovered"] is True
    assert reply.metadata["continuations"] == 1
    assert reply.metadata["truncated"] is False
    assert reply.metadata["workbuddy_diagnostics"][0]["result"] == "truncated"
    assert reply.metadata["workbuddy_diagnostics"][-1]["result"] == "success"


def test_truncated_ipc_reply_supports_eight_continuations_by_default() -> None:
    import base64
    import json

    def sse(text: str, finish_reason: str) -> str:
        payload = {
            "choices": [{
                "delta": {"content": text}, "finish_reason": finish_reason,
            }],
        }
        raw = f"data: {json.dumps(payload, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
        return base64.b64encode(raw.encode("utf-8")).decode("ascii")

    responses = [sse(f"段{i}", "length") for i in range(1, 8)]
    responses.append(sse("完。", "stop"))

    class FakePipe:
        def __init__(self) -> None:
            self.requests: list[dict] = []

        def invoke(self, method: str, request: dict, timeout=60.0):
            self.requests.append(request)
            return {"status": 200, "body_b64": responses[len(self.requests) - 1]}

    pipe = FakePipe()
    adapter = WorkBuddyIpcAdapter("workbuddy", WorkBuddyIpcSettings())
    adapter._pipe = pipe

    async def scenario():
        session_id = await adapter.create_session("run-eight")
        return await adapter.chat(session_id, "请输出很长的完整方案")

    reply = run(scenario())
    assert reply.text == "".join(f"段{i}" for i in range(1, 8)) + "完。"
    assert len(pipe.requests) == 8
    assert reply.metadata["continuation_recovered"] is True
    assert reply.metadata["continuations"] == 7
    assert reply.metadata["truncated"] is False


def test_ipc_response_soft_limit_uses_utf8_bytes_and_reasoning() -> None:
    import base64

    raw = (
        'data: {"choices":[{"delta":{"reasoning_content":"' + "雪" * 400 + '"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    body_b64 = base64.b64encode(raw).decode("ascii")

    async def fake_invoke(request, timeout):
        return {"status": 200, "body_b64": body_b64}

    adapter = WorkBuddyIpcAdapter(
        "workbuddy",
        WorkBuddyIpcSettings(response_soft_limit_bytes=512, max_tokens=256),
    )
    adapter._invoke = fake_invoke  # type: ignore[method-assign]

    async def scenario():
        session_id = await adapter.create_session("run-bytes")
        return await adapter.send_message(session_id, "你好")

    ref = run(scenario())
    reply = adapter._replies[ref.message_id]
    assert reply.text == "OK"
    assert reply.metadata["reasoning_bytes"] == 1200
    assert reply.metadata["response_compaction_next"] is True
    assert adapter._force_compact is True


def test_ipc_retries_payload_too_large_with_compact_prompt() -> None:
    from agentorchestrator.adapters.base import AdapterRemoteError

    calls: list[list[dict[str, str]]] = []

    def fake(messages: list[dict[str, str]]) -> str:
        calls.append([dict(item) for item in messages])
        if len(calls) == 1:
            raise AdapterRemoteError(
                "WorkBuddy IPC 错误（E_PAYLOAD_TOO_LARGE）：inline limit 655360"
            )
        return "精简后的答复"

    adapter = WorkBuddyIpcAdapter(
        "workbuddy", WorkBuddyIpcSettings(compact_reply_chars=1200), chat_fn=fake,
    )

    async def scenario():
        session_id = await adapter.create_session("run1")
        ref = await adapter.send_message(session_id, "请给出很长的方案")
        reply = await adapter.wait_response(ref)
        await adapter.aclose()
        return reply

    reply = run(scenario())
    assert reply.text == "精简后的答复"
    assert len(calls) == 2
    assert "输出限制" in calls[1][-1]["content"]
