from __future__ import annotations

from pathlib import Path

from agentorchestrator.deliverables import (
    find_latest_deliverable,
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
    assert "上一次执行结果" in user_path.read_text(encoding="utf-8")

    latest = find_latest_deliverable(store, str(workspace))
    assert latest is not None
    found_run, found_path, found_text = latest
    assert found_run.run_id == run.run_id
    assert found_path == path
    assert "上一次执行结果" in found_text
    assert "上一次执行结果" in read_deliverable(path)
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
    assert path.stat().st_size < 120000
    store.close()
