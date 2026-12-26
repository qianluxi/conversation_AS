from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentorchestrator.adapters.base import AdapterTimeout
from agentorchestrator.adapters.opencode import OpenCodeAdapter
from agentorchestrator.config import OpencodeSettings

from conftest import run


def _settings(**overrides: Any) -> OpencodeSettings:
    base = dict(base_url="http://oc.test", password="pw", poll_interval=0.01, timeout=3)
    base.update(overrides)
    return OpencodeSettings(**base)


def test_legacy_async_flow() -> None:
    state: dict[str, Any] = {"messages": [], "auth": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        state["auth"] = request.headers.get("authorization", "")
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_1"})
        if path == "/session/ses_1/prompt_async":
            body = json.loads(request.content)
            message_id = body["messageID"]
            text = body["parts"][0]["text"]
            state["messages"] = [
                {"info": {"id": message_id, "sessionID": "ses_1", "role": "user",
                          "time": {"created": 1000}},
                 "parts": [{"type": "text", "text": text}]},
                {"info": {"id": "msg_a", "sessionID": "ses_1", "role": "assistant",
                          "parentID": message_id, "time": {"created": 2000, "completed": 3000}},
                 "parts": [{"type": "text", "synthetic": False, "text": f"reply:{text}"}]},
            ]
            return httpx.Response(204)
        if path == "/session/ses_1/message":
            return httpx.Response(200, json=state["messages"])
        if path == "/global/health":
            return httpx.Response(200, json={"healthy": True})
        if path == "/session/ses_1/abort":
            return httpx.Response(200, json=True)
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport,
                                     auth=httpx.BasicAuth("opencode", "pw")) as client:
            adapter = OpenCodeAdapter("oc", _settings(), client=client)
            health = await adapter.health_check()
            assert health.ok
            session_id = await adapter.create_session("run1")
            assert session_id == "ses_1"
            ref = await adapter.send_message(session_id, "hello")
            reply = await adapter.wait_response(ref, timeout=2)
            assert reply.text == "reply:hello"
            assert ref.message_id.startswith("msg_")
            await adapter.cancel(session_id)

    run(scenario())
    assert state["auth"].startswith("Basic ")


def test_legacy_sync_flow() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_sync"})
        if path == "/session/ses_sync/message":
            return httpx.Response(200, json={
                "info": {"id": "msg_a", "role": "assistant", "time": {"created": 1, "completed": 2},
                         "tokens": {"input": 1, "output": 2}},
                "parts": [{"type": "text", "text": "sync reply"}],
            })
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter("oc", _settings(delivery="sync"), client=client)
            session_id = await adapter.create_session("run2")
            reply = await adapter.chat(session_id, "hi", timeout=2)
            assert reply.text == "sync reply"
            assert reply.usage["output"] == 2

    run(scenario())


def test_v2_flow() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/health":
            return httpx.Response(200, json={"healthy": True})
        if request.method == "POST" and path == "/api/session":
            return httpx.Response(200, json={"data": {"id": "ses_v2"}})
        if path == "/api/session/ses_v2/prompt":
            return httpx.Response(200, json={"data": {"id": "msg_p1"}})
        if path == "/api/session/ses_v2/wait":
            return httpx.Response(204)
        if path == "/api/session/ses_v2/message":
            if request.url.params.get("order") == "asc":
                return httpx.Response(200, json={"data": [], "cursor": {}})
            return httpx.Response(200, json={"data": [{
                "id": "msg_a", "type": "assistant",
                "content": [{"type": "text", "id": "p1", "text": "v2 reply"}],
                "time": {"created": 1, "completed": 2},
                "agent": "build", "model": {"id": "m", "providerID": "p"},
            }], "cursor": {}})
        if path == "/api/session/ses_v2/interrupt":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter("oc", _settings(api_style="v2"), client=client)
            session_id = await adapter.create_session("run3")
            ref = await adapter.send_message(session_id, "hello")
            reply = await adapter.wait_response(ref, timeout=2)
            assert reply.text == "v2 reply"
            assert reply.stop_reason == "end_turn"
            await adapter.cancel(session_id)

    run(scenario())

def test_list_models_never_leaks_provider_keys() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/config/providers":
            return httpx.Response(200, json={"providers": [
                {"id": "p1", "name": "Provider One", "key": "SECRET-KEY",
                 "models": {"m1": {"name": "Model One"}}},
                {"id": "p2", "name": "Provider Two", "env": ["MISSING_ENV"],
                 "models": {"m2": {"name": "Model Two"}}},
            ]})
        return httpx.Response(404, json={"error": request.url.path})

    async def scenario() -> dict:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter("oc", _settings(), client=client)
            return await adapter.list_models()

    data = run(scenario())
    text = json.dumps(data, ensure_ascii=False)
    assert "SECRET-KEY" not in text
    assert "key" not in {entry for item in data["models"] for entry in item}
    assert data["models"][0]["provider_id"] == "p1"
    assert data["models"][0]["configured"] is True
    assert data["models"][0]["model_name"] == "Model One"
    assert data["models"][1]["configured"] is False

def test_wait_timeout_keeps_remote_and_can_continue() -> None:
    state: dict[str, Any] = {"messages": [], "aborted": False, "completed": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_to"})
        if path == "/session/ses_to/prompt_async":
            body = json.loads(request.content)
            state["messages"] = [
                {"info": {"id": body["messageID"], "sessionID": "ses_to", "role": "user",
                          "time": {"created": 1000}},
                 "parts": [{"type": "text", "text": "hi"}]},
                {"info": {"id": "msg_a", "sessionID": "ses_to", "role": "assistant",
                          "parentID": body["messageID"], "time": {"created": 2000}},
                 "parts": [{"type": "text", "text": "still working"}]},
            ]
            return httpx.Response(204)
        if path == "/session/ses_to/message":
            if state["completed"]:
                info = state["messages"][1]["info"]
                info["time"]["completed"] = 3000
                state["messages"][1]["parts"] = [{"type": "text", "text": "done"}]
            return httpx.Response(200, json=state["messages"])
        if path == "/session/ses_to/abort":
            state["aborted"] = True
            return httpx.Response(200, json=True)
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter("oc", _settings(), client=client)
            session_id = await adapter.create_session("run-to")
            ref = await adapter.send_message(session_id, "hi")
            with pytest.raises(AdapterTimeout):
                await adapter.wait_response(ref, timeout=0.15)
            assert state["aborted"] is False
            assert ref.message_id in adapter._pending
            state["completed"] = True
            adapter._pending.clear()  # 模拟进程重启后从 MessageRef 重建
            reply = await adapter.wait_response(ref, timeout=2)
            assert reply.text == "done"

    run(scenario())
    assert state["aborted"] is False


def test_inactivity_timeout_reports_current_tool() -> None:
    state: dict[str, Any] = {"messages": [], "aborted": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_idle"})
        if path == "/session/ses_idle/prompt_async":
            body = json.loads(request.content)
            state["messages"] = [
                {"info": {"id": body["messageID"], "sessionID": "ses_idle", "role": "user",
                          "time": {"created": 1000}},
                 "parts": [{"type": "text", "text": "hi"}]},
                {"info": {"id": "msg_a", "sessionID": "ses_idle", "role": "assistant",
                          "parentID": body["messageID"], "time": {"created": 2000}},
                 "parts": [{"type": "tool", "tool": "bash",
                            "state": {"status": "running",
                                      "input": {"command": "npm install"}}}]},
            ]
            return httpx.Response(204)
        if path == "/session/ses_idle/message":
            return httpx.Response(200, json=state["messages"])
        if path == "/session/ses_idle/abort":
            state["aborted"] = True
            return httpx.Response(200, json=True)
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter(
                "oc", _settings(inactivity_timeout=0.08, timeout=5), client=client
            )
            session_id = await adapter.create_session("run-idle")
            ref = await adapter.send_message(session_id, "hi")
            with pytest.raises(AdapterTimeout) as excinfo:
                await adapter.wait_response(ref, timeout=0.35)
            assert "达到上限" in str(excinfo.value)
            assert "npm install" in str(excinfo.value)

    run(scenario())
    assert state["aborted"] is False


def test_inactivity_timeout_only_without_active_tool() -> None:
    state: dict[str, Any] = {"messages": [], "aborted": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_idle"})
        if path == "/session/ses_idle/prompt_async":
            body = json.loads(request.content)
            state["messages"] = [
                {"info": {"id": body["messageID"], "sessionID": "ses_idle", "role": "user",
                          "time": {"created": 1000}},
                 "parts": [{"type": "text", "text": "hi"}]},
                {"info": {"id": "msg_a", "sessionID": "ses_idle", "role": "assistant",
                          "parentID": body["messageID"], "time": {"created": 2000}},
                 "parts": [{"type": "reasoning", "text": "thinking"}]},
            ]
            return httpx.Response(204)
        if path == "/session/ses_idle/message":
            return httpx.Response(200, json=state["messages"])
        if path == "/session/ses_idle/abort":
            state["aborted"] = True
            return httpx.Response(200, json=True)
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter(
                "oc", _settings(inactivity_timeout=0.08, timeout=5), client=client
            )
            session_id = await adapter.create_session("run-idle")
            ref = await adapter.send_message(session_id, "hi")
            with pytest.raises(AdapterTimeout) as excinfo:
                await adapter.wait_response(ref, timeout=5)
            assert "没有新活动" in str(excinfo.value)

    run(scenario())
    assert state["aborted"] is False


def test_poll_request_is_bounded_by_request_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_slow"})
        if path == "/session/ses_slow/prompt_async":
            return httpx.Response(204)
        if path == "/session/ses_slow/message":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter(
                "oc", _settings(request_timeout=0.05, timeout=5), client=client
            )
            session_id = await adapter.create_session("run-slow")
            ref = await adapter.send_message(session_id, "hi")
            seen: list[float] = []

            async def fake_messages(session_id: str, *, timeout: float | None = None):
                seen.append(float(timeout or 0))
                return []

            adapter._legacy_messages = fake_messages  # type: ignore[method-assign]
            started = time.monotonic()
            with pytest.raises(AdapterTimeout):
                await adapter.wait_response(ref, timeout=0.12)
            elapsed = time.monotonic() - started
            assert elapsed < 0.5
            assert seen and max(seen) <= 0.06

    run(scenario())


def test_cancel_request_uses_cancel_timeout() -> None:
    async def scenario() -> None:
        adapter = OpenCodeAdapter("oc", _settings(cancel_timeout=0.05))
        seen: list[float] = []

        async def fake_request(method: str, path: str, *, timeout: float | None = None, **kwargs: Any):
            seen.append(float(timeout or 0))
            raise AdapterTimeout("cancel timed out")

        adapter._request = fake_request  # type: ignore[method-assign]
        with pytest.raises(AdapterTimeout):
            await adapter.cancel("ses_abort")
        assert seen == [0.05]
        await adapter.aclose()

    run(scenario())

def test_external_directory_permission_is_auto_allowed_under_workspace(tmp_path: Path) -> None:
    state: dict[str, Any] = {"allowed": False, "reply": None, "asked": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_perm"})
        if path == "/session/ses_perm/prompt_async":
            body = json.loads(request.content)
            state["asked"] = True
            state["user_id"] = body["messageID"]
            return httpx.Response(204)
        if path == "/session/ses_perm/message":
            if not state.get("user_id"):
                return httpx.Response(200, json=[])
            info = {"id": "msg_a", "sessionID": "ses_perm", "role": "assistant",
                    "parentID": state.get("user_id"), "time": {"created": 2000}}
            if state["allowed"]:
                info["time"]["completed"] = 3000
                part = {"type": "text", "text": "done"}
            else:
                part = {"type": "text", "text": "waiting"}
            return httpx.Response(200, json=[
                {"info": {"id": "msg_user", "sessionID": "ses_perm", "role": "user",
                          "time": {"created": 1000}},
                 "parts": [{"type": "text", "text": "hi"}]},
                {"info": info, "parts": [part]},
            ])
        if path == "/permission":
            return httpx.Response(200, json=[{
                "id": "per1",
                "sessionID": "ses_perm",
                "permission": "external_directory",
                "patterns": [str(tmp_path / "external" / "*")],
                "metadata": {},
                "always": [],
                "tool": {"messageID": "msg_user", "callID": "call1"},
            }])
        if path == "/permission/per1/reply":
            state["reply"] = json.loads(request.content.decode("utf-8"))
            state["allowed"] = True
            return httpx.Response(200, json=True)
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter(
                "oc", _settings(directory=str(tmp_path)), client=client,
            )
            session_id = await adapter.create_session("run-perm")
            ref = await adapter.send_message(session_id, "hi")
            reply = await adapter.wait_response(ref, timeout=2)
            assert reply.text == "done"
            assert state["reply"] == {"reply": "once"}

    run(scenario())


def test_external_directory_permission_asks_ui_outside_roots(tmp_path: Path) -> None:
    state: dict[str, Any] = {"allowed": False, "reply": None, "permission_tool": None}
    outside = "C:/Windows/System32/config/SAM"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_ask"})
        if path == "/session/ses_ask/prompt_async":
            body = json.loads(request.content)
            state["user_id"] = body["messageID"]
            return httpx.Response(204)
        if path == "/session/ses_ask/message":
            if not state.get("user_id"):
                return httpx.Response(200, json=[])
            info = {"id": "msg_a", "sessionID": "ses_ask", "role": "assistant",
                    "parentID": state.get("user_id"), "time": {"created": 2000}}
            if state["allowed"]:
                info["time"]["completed"] = 3000
                part = {"type": "text", "text": "done"}
            else:
                part = {"type": "text", "text": "waiting"}
            return httpx.Response(200, json=[
                {"info": {"id": "msg_user", "sessionID": "ses_ask", "role": "user",
                          "time": {"created": 1000}},
                 "parts": [{"type": "text", "text": "hi"}]},
                {"info": info, "parts": [part]},
            ])
        if path == "/permission":
            return httpx.Response(200, json=[{
                "id": "per2",
                "sessionID": "ses_ask",
                "permission": "external_directory",
                "patterns": [outside],
                "metadata": {},
                "always": [],
                "tool": {"messageID": "msg_user", "callID": "call2"},
            }])
        if path == "/permission/per2/reply":
            state["reply"] = json.loads(request.content.decode("utf-8"))
            state["allowed"] = True
            return httpx.Response(200, json=True)
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter(
                "oc", _settings(directory=str(tmp_path)), client=client,
            )

            async def ask(message: dict[str, Any]) -> dict[str, Any]:
                state["permission_tool"] = message["params"]["title"]
                return {"outcome": {"outcome": "selected", "optionId": "always"}}

            adapter.permission_handler = ask
            session_id = await adapter.create_session("run-ask")
            ref = await adapter.send_message(session_id, "hi")
            reply = await adapter.wait_response(ref, timeout=2)
            assert reply.text == "done"
            assert state["reply"] == {"reply": "always"}
            assert outside in state["permission_tool"]

    run(scenario())

def test_subagent_permission_is_handled_by_parent_run(tmp_path: Path) -> None:
    state: dict[str, Any] = {"allowed": False, "reply": None}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/session":
            return httpx.Response(200, json={"id": "ses_main"})
        if path == "/session/ses_main":
            return httpx.Response(200, json={"id": "ses_main"})
        if path == "/session/ses_sub":
            return httpx.Response(200, json={"id": "ses_sub", "parentID": "ses_main"})
        if path == "/session/ses_main/prompt_async":
            body = json.loads(request.content)
            state["user_id"] = body["messageID"]
            return httpx.Response(204)
        if path == "/session/ses_main/message":
            if not state.get("user_id"):
                return httpx.Response(200, json=[])
            info = {"id": "msg_a", "sessionID": "ses_main", "role": "assistant",
                    "parentID": state["user_id"], "time": {"created": 2000}}
            if state["allowed"]:
                info["time"]["completed"] = 3000
                part = {"type": "text", "text": "done"}
            else:
                part = {"type": "text", "text": "waiting"}
            return httpx.Response(200, json=[
                {"info": {"id": "msg_user", "sessionID": "ses_main", "role": "user",
                          "time": {"created": 1000}},
                 "parts": [{"type": "text", "text": "hi"}]},
                {"info": info, "parts": [part]},
            ])
        if path == "/permission":
            return httpx.Response(200, json=[{
                "id": "per-sub",
                "sessionID": "ses_sub",
                "permission": "external_directory",
                "patterns": [str(tmp_path / "reference" / "*")],
                "metadata": {},
                "always": [],
                "tool": {"messageID": "msg_sub", "callID": "call-sub"},
            }])
        if path == "/permission/per-sub/reply":
            state["reply"] = json.loads(request.content.decode("utf-8"))
            state["allowed"] = True
            return httpx.Response(200, json=True)
        return httpx.Response(404, json={"error": path})

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            adapter = OpenCodeAdapter(
                "oc", _settings(directory=str(tmp_path)), client=client,
            )
            session_id = await adapter.create_session("run-subagent")
            ref = await adapter.send_message(session_id, "hi")
            reply = await adapter.wait_response(ref, timeout=2)
            assert reply.text == "done"
            assert state["reply"] == {"reply": "once"}

    run(scenario())

def test_autonomy_profile_controls_bash_permission() -> None:
    from agentorchestrator.runtime import apply_autonomy

    adapter = OpenCodeAdapter("oc", _settings())
    apply_autonomy({"oc": adapter}, "workspace")
    assert adapter._permission_decision(
        "bash", [], {"command": "node --test tests/controls.test.mjs"},
    ) == "allow"
    assert adapter._permission_decision(
        "bash", [], {"command": "Remove-Item -Recurse F:\\data"},
    ) == "deny"
    apply_autonomy({"oc": adapter}, "full")
    # deny 是硬拦截：full 自治也不能绕过 delete 规则。
    assert adapter._permission_decision(
        "bash", [], {"command": "Remove-Item -Recurse F:\\data"},
    ) == "deny"
    assert adapter._permission_decision(
        "bash", [], {"command": "node --test"},
    ) == "allow"
    assert adapter._permission_decision(
        "bash", [], {"command": "git status && rm -rf /"},
    ) == "deny"
    apply_autonomy({"oc": adapter}, "supervised")
    assert adapter._permission_decision(
        "bash", [], {"command": "node --test"},
    ) == "ask"


def test_safe_command_whitelist_blocks_shell_and_script_injection() -> None:
    from agentorchestrator.adapters.opencode_permissions import safe_command

    assert safe_command("node --test tests/controls.test.mjs") is True
    assert safe_command("python -m pytest tests/test_a.py") is True
    assert safe_command("pytest -q") is True
    assert safe_command("npm test") is True
    assert safe_command("npm run lint") is True
    assert safe_command("ruff check src") is True
    assert safe_command("git diff --cached") is True

    for command in (
        "git status && rm -rf /",
        "pytest; whoami",
        "npm run test | sh",
        "bash rm -rf /",
        "git status > out.txt",
        "node --eval process.exit(1)",
        "node -e process.exit(1)",
        "node --test $(evil)",
        "python -c 'print(1)'",
        "python -m pytest -c evil.ini",
        "python -m os",
        "python script.py",
        "npm run dev",
        "npm run test -- evil.js",
        "npm run test -- --eval=x",
        "git diff --ext-diff",
        "C:/Windows/node.exe --test a.js",
    ):
        assert safe_command(command) is False, command


def test_permission_denies_even_without_metadata_and_empty_read_patterns() -> None:
    from agentorchestrator.runtime import apply_autonomy

    adapter = OpenCodeAdapter("oc", _settings())
    apply_autonomy({"oc": adapter}, "full")
    assert adapter._permission_decision("bash", ["rm -rf /"]) == "deny"
    assert adapter._permission_decision("bash", [], {"command": "git status && whoami"}) == "ask"
    assert adapter._permission_decision("read", []) == "ask"
    assert adapter._permission_decision("list", []) == "ask"
    assert adapter._permission_decision("glob", []) == "ask"
    assert adapter._permission_decision("grep", []) == "ask"
    # 危险命令即使携带合法元数据也不能在 full 下放行
    assert adapter._permission_decision(
        "bash", [], {"command": "npm test; rm -rf /"},
    ) == "deny"

def test_question_recommended_answer_prefers_marked_option() -> None:
    answers = OpenCodeAdapter._recommended_answers([{
        "question": "请选择路线",
        "options": [
            {"label": "路线 B：性能优先"},
            {"label": "路线 A：玩法优先 (Recommended)"},
        ],
    }])
    assert answers == [["路线 A：玩法优先 (Recommended)"]]
