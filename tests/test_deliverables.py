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

    latest = find_latest_deliverable(store, str(workspace))
    assert latest is not None
    found_run, found_path, found_text = latest
    assert found_run.run_id == run.run_id
    assert found_path == path
    assert "上一次执行结果" in found_text
    assert "上一次执行结果" in read_deliverable(path)
    store.close()
