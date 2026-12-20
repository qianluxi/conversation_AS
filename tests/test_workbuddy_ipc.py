from __future__ import annotations

from agentorchestrator.adapters.workbuddy_ipc import WorkBuddyIpcAdapter
from agentorchestrator.config import WorkBuddyIpcSettings

from conftest import run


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
            max_tokens=2048, compact_max_tokens=1024, reasoning_effort="low",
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
