from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse


from agentorchestrator.adapters.base import AdapterError, AdapterTimeout
from agentorchestrator.adapters.workbuddy_local import LocalAssistantGate, WorkBuddyLocalAdapter
from agentorchestrator.config import WorkBuddyLocalSettings

from conftest import FakeAuth, run
from fake_servers import FakeWorkBuddyHandler, LocalServer


def _settings(url: str, *, timeout: float = 5,
              lock_file: str | None = None) -> WorkBuddyLocalSettings:
    options = dict(base_url=url, poll_interval=0.01, timeout=timeout)
    if lock_file:
        options["lock_file"] = lock_file
    return WorkBuddyLocalSettings(**options)


class ToggleReplyHandler(FakeWorkBuddyHandler):
    """可通过 state["hide_reply"] 隐藏助理回复，模拟远端尚未完成。"""

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if (parsed.path == "/openapi/v2/localassistant/message"
                and self.server.state.get("hide_reply")):
            self._json(200, {"code": 0, "data": {"messages": []}})
            return
        super().do_GET()


def test_local_assistant_uses_shared_gate(tmp_path: Path) -> None:
    with LocalServer(FakeWorkBuddyHandler) as server:
        gate = LocalAssistantGate()
        first = WorkBuddyLocalAdapter("wb1", _settings(server.url), auth=FakeAuth(), gate=gate)
        second = WorkBuddyLocalAdapter("wb2", _settings(server.url), auth=FakeAuth(), gate=gate)

        async def scenario() -> tuple[str, str, str]:
            ref = await first.send_message("workbuddy-local", "第一条")
            error = ""
            try:
                await second.send_message("workbuddy-local", "第二条")
            except AdapterError as exc:
                error = str(exc)
            reply = await first.wait_response(ref, timeout=5)
            ref2 = await second.send_message("workbuddy-local", "第三条")
            reply2 = await second.wait_response(ref2, timeout=5)
            await first.aclose()
            await second.aclose()
            return error, reply.text, reply2.text

        error, first_reply, second_reply = run(scenario())

        assert "禁止并发" in error
        assert first_reply
        assert second_reply


def test_timeout_quarantines_and_blocks_new_messages(tmp_path: Path) -> None:
    with LocalServer(ToggleReplyHandler) as server:
        server.httpd.state["hide_reply"] = True
        gate = LocalAssistantGate()
        adapter = WorkBuddyLocalAdapter("wb", _settings(server.url, timeout=0.2),
                                        auth=FakeAuth(), gate=gate)

        async def scenario() -> str:
            ref = await adapter.send_message("workbuddy-local", "会超时")
            try:
                await adapter.wait_response(ref, timeout=0.05)
            except AdapterTimeout:
                pass
            assert adapter.state()["phase"] == "quarantined"
            error = ""
            try:
                await adapter.send_message("workbuddy-local", "应被拒绝")
            except AdapterError as exc:
                error = str(exc)
            await adapter.release_quarantine(force=True)
            assert adapter.state()["phase"] == "idle"
            await adapter.aclose()
            return error

        error = run(scenario())
        assert "隔离状态" in error


def test_recover_reply_clears_quarantine(tmp_path: Path) -> None:
    with LocalServer(ToggleReplyHandler) as server:
        server.httpd.state["hide_reply"] = True
        adapter = WorkBuddyLocalAdapter("wb", _settings(server.url, timeout=0.2),
                                        auth=FakeAuth())

        async def scenario() -> tuple[str, str]:
            ref = await adapter.send_message("workbuddy-local", "稍后完成")
            try:
                await adapter.wait_response(ref, timeout=0.05)
            except AdapterTimeout:
                pass
            assert adapter.state()["phase"] == "quarantined"
            server.httpd.state["hide_reply"] = False
            reply = await adapter.recover_reply("workbuddy-local", ref)
            state = adapter.state()["phase"]
            await adapter.aclose()
            assert reply is not None
            return state, reply.text

        state, text = run(scenario())
        assert state == "idle"
        assert text


def test_remote_abort_is_explicitly_unsupported(tmp_path: Path) -> None:
    with LocalServer(FakeWorkBuddyHandler) as server:
        adapter = WorkBuddyLocalAdapter("wb", _settings(server.url), auth=FakeAuth())

        async def scenario() -> None:
            try:
                await adapter.send_message("workbuddy-local", "第一条")
                try:
                    await adapter.remote_abort("workbuddy-local")
                except AdapterError as exc:
                    assert "remote_abort" in str(exc)
                await adapter.cancel_wait("workbuddy-local")
                await adapter.release_quarantine(force=True)
            finally:
                await adapter.aclose()

        run(scenario())

def test_aclose_keeps_quarantine_lock_and_persists_state(tmp_path: Path) -> None:
    with LocalServer(ToggleReplyHandler) as server:
        server.httpd.state["hide_reply"] = True
        lock_file = tmp_path / "assistant.lock"
        settings = _settings(server.url, timeout=0.2, lock_file=str(lock_file))
        first = WorkBuddyLocalAdapter(
            "wb1", settings, auth=FakeAuth(), gate=LocalAssistantGate(),
        )

        async def scenario() -> tuple[str, str]:
            ref = await first.send_message("workbuddy-local", "会超时并隔离")
            try:
                await first.wait_response(ref, timeout=0.05)
            except AdapterTimeout:
                pass
            assert first.state()["phase"] == "quarantined"
            await first.aclose()
            # aclose 处于隔离态不得释放跨进程锁
            second = WorkBuddyLocalAdapter(
                "wb2", settings, auth=FakeAuth(), gate=LocalAssistantGate(),
            )
            lock_error = ""
            try:
                await second.send_message("workbuddy-local", "应被锁拦截")
            except AdapterError as exc:
                lock_error = str(exc)
            finally:
                await second.aclose()

            # 模拟进程重启：旧进程 fd 释放后，新实例从锁元数据恢复隔离态并重新持锁
            first._file_lock.release()
            third = WorkBuddyLocalAdapter(
                "wb3", settings, auth=FakeAuth(), gate=LocalAssistantGate(),
            )
            assert third.state()["phase"] == "quarantined"
            quarantine_error = ""
            try:
                await third.send_message("workbuddy-local", "隔离态仍应拒绝")
            except AdapterError as exc:
                quarantine_error = str(exc)
            await third.release_quarantine(force=True)
            assert third.state()["phase"] == "idle"
            await third.aclose()
            return lock_error, quarantine_error

        lock_error, quarantine_error = run(scenario())
        assert "另一个协调器进程" in lock_error
        assert "隔离状态" in quarantine_error


def test_cross_process_lock_blocks_second_adapter(tmp_path: Path) -> None:
    with LocalServer(FakeWorkBuddyHandler) as server:
        lock_file = tmp_path / "assistant.lock"
        first = WorkBuddyLocalAdapter(
            "wb1", _settings(server.url, lock_file=str(lock_file)), auth=FakeAuth(),
            gate=LocalAssistantGate(),
        )
        second = WorkBuddyLocalAdapter(
            "wb2", _settings(server.url, lock_file=str(lock_file)), auth=FakeAuth(),
            gate=LocalAssistantGate(),
        )

        async def scenario() -> str:
            ref = await first.send_message("workbuddy-local", "第一条")
            error = ""
            try:
                await second.send_message("workbuddy-local", "第二条")
            except AdapterError as exc:
                error = str(exc)
            await first.wait_response(ref, timeout=5)
            ref2 = await second.send_message("workbuddy-local", "第三条")
            await second.wait_response(ref2, timeout=5)
            await first.aclose()
            await second.aclose()
            return error

        error = run(scenario())
        assert "另一个协调器进程" in error
