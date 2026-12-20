from __future__ import annotations

from pathlib import Path

from agentorchestrator.deliverables import (
    find_latest_deliverable,
    find_latest_inheritable_deliverable,
    read_deliverable,
    render_deliverable,
)
from agentorchestrator.messaging.schema import RunPhase, RunStatus
from agentorchestrator.storage.database import Store


def test_render_and_find_latest_deliverable(tmp_path: Path) -> None:
    store = Store(tmp_path / "deliverables.db")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    run = store.create_run("继续上一次的改进")
    store.update_run(run.run_id, metadata={
        "workspace": str(workspace),
        "worker": "opencode",
        "reviewer": "workbuddy",
        "workflow": {
            "plan": "上一次方案",
            "work": "上一次执行结果",
            "review": "上一次审查结果",
            "review_result": {"decision": "approved"},
            "verification": {"changed": True},
        },
    })
    store.update_run(
        run.run_id, status=RunStatus.COMPLETED, phase=RunPhase.COMPLETED,
    )

    path = render_deliverable(store, run.run_id)
    assert path.is_file()
    assert path == workspace / ".conversation_as" / f"{run.run_id}.md"
    assert not (tmp_path / "deliverables").exists()
    text = path.read_text(encoding="utf-8")
    assert "上一次方案" in text
    assert "上一次执行结果" in text
    assert "上一次审查结果" in text
    assert "交付物" in text

    refreshed = store.get_run(run.run_id)
    assert refreshed is not None
    assert refreshed.metadata["deliverable_path"] == str(path)
    user_path = Path(refreshed.metadata["user_deliverable_path"])
    assert user_path.is_file()
    assert user_path == workspace / ".conversation_as" / f"{run.run_id}.user.md"
    assert "上一次执行结果" in user_path.read_text(encoding="utf-8")

    latest = find_latest_deliverable(store, str(workspace))
    assert latest is not None
    found_run, found_path, found_text = latest
    assert found_run.run_id == run.run_id
    assert found_path == path
    assert "上一次执行结果" in found_text
    assert "上一次执行结果" in read_deliverable(path)
    store.close()

def test_inheritable_deliverable_prefers_user_summary(tmp_path: Path) -> None:
    store = Store(tmp_path / "inherit.db")
    workspace = tmp_path / "workspace-inherit"
    workspace.mkdir()
    run = store.create_run("继承摘要")
    store.update_run(run.run_id, metadata={
        "workspace": str(workspace),
        "worker": "opencode",
        "workflow": {
            "plan": "这是很长的内部方案" * 1000,
            "work": "这是很长的内部执行结果" * 1000,
            "review": "内部审查",
            "review_result": {
                "decision": "approved",
                "summary": "内部总结",
                "user_summary": "上一次的用户摘要：完成了核心功能。",
            },
        },
    })
    store.update_run(run.run_id, status=RunStatus.COMPLETED, phase=RunPhase.COMPLETED)
    render_deliverable(store, run.run_id)

    inherited = find_latest_inheritable_deliverable(store, str(workspace))
    assert inherited is not None
    found_run, path, text = inherited
    assert found_run.run_id == run.run_id
    assert path.name == f"{run.run_id}.user.md"
    assert "上一次的用户摘要" in text
    assert "这是很长的内部方案" not in text
    assert len(text) < 4000
    store.close()


def test_large_deliverable_is_split_into_parts(tmp_path: Path) -> None:
    store = Store(tmp_path / "large.db")
    workspace = tmp_path / "workspace-large"
    workspace.mkdir()
    run = store.create_run("大交付物")
    store.update_run(run.run_id, metadata={
        "workspace": str(workspace),
        "worker": "opencode",
        "reviewer": "workbuddy",
        "workflow": {
            "plan": "方案",
            "work": "内容" * 100000,
            "review": "审查",
        },
    })
    path = render_deliverable(store, run.run_id)
    refreshed = store.get_run(run.run_id)
    parts = refreshed.metadata.get("deliverable_parts") or []
    assert parts
    assert all(Path(part).is_file() for part in parts)
    assert path == workspace / ".conversation_as" / f"{run.run_id}.md"
    assert all(Path(part).parent == workspace / ".conversation_as" / f"{run.run_id}.parts" for part in parts)
    assert path.stat().st_size < 120000
    store.close()


def test_without_workspace_deliverable_falls_back_to_data_dir(tmp_path: Path) -> None:
    store = Store(tmp_path / "fallback.db")
    run = store.create_run("无工作区交付物")
    store.update_run(run.run_id, metadata={"workflow": {"work": "内容"}})

    path = render_deliverable(store, run.run_id)

    assert path == tmp_path / "deliverables" / "default" / f"{run.run_id}.md"
    assert path.is_file()
    user_path = Path(store.get_run(run.run_id).metadata["user_deliverable_path"])
    assert user_path.parent == path.parent
    store.close()
