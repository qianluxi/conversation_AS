from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from agentorchestrator.config import EvaluationSettings, load_config
from agentorchestrator.evaluation import (
    EvaluationCommandSettings,
    detect_project_type,
    evaluation_guidance,
    evaluation_prompt,
    evaluation_required,
    resolve_evaluation_profile,
    review_cites_evaluation,
    run_product_evaluation,
)


def run(coro):
    return asyncio.run(coro)


def _game_command(script: str = "", *, timeout: float = 10.0) -> EvaluationCommandSettings:
    code = script or (
        "from pathlib import Path; import sys; "
        "out = Path(sys.argv[1]); "
        "out.mkdir(parents=True, exist_ok=True); "
        "(out / 'frame.png').write_bytes(b'fake-png'); "
        "(out / 'metrics.json').write_text('{\"fps\": 60}', encoding='utf-8')"
    )
    return EvaluationCommandSettings(
        id="capture",
        label="采集画面与数据",
        command=[sys.executable, "-c", code, "{artifact_dir}"],
        criteria=[
            "runtime_stability", "visual_quality", "interaction_flow",
            "performance", "gameplay_flow",
        ],
        artifacts=["frame.png", "metrics.json"],
        timeout=timeout,
    )


def _settings(tmp_path: Path, command: EvaluationCommandSettings | None = None) -> EvaluationSettings:
    return EvaluationSettings(
        project_type="game",
        artifact_dir=str(tmp_path / "evaluations"),
        commands=[command or _game_command()],
    )


def test_evaluation_runs_real_command_and_writes_hashed_manifest(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    report = run(run_product_evaluation(
        workspace=str(workspace),
        settings=settings,
        requirements={},
        run_id="run_eval",
        round_no=1,
    ))

    assert report.active is True
    assert report.status == "passed"
    assert report.passed is True
    assert report.project_type == "game"
    assert len(report.criteria) == 5
    assert all(item.passed for item in report.criteria)
    assert len(report.commands) == 1
    assert report.commands[0].passed is True
    assert report.commands[0].exit_code == 0
    assert {Path(item.path).name for item in report.artifacts} == {"frame.png", "metrics.json"}
    assert all(item.fresh for item in report.artifacts)
    assert all(len(item.sha256) == 64 for item in report.artifacts)
    assert report.manifest_path is not None
    manifest = json.loads(Path(report.manifest_path).read_text(encoding="utf-8"))
    assert manifest["status"] == "passed"
    assert manifest["commands"][0]["id"] == "capture"

    prompt = evaluation_prompt(report)
    assert "产品实测报告" in prompt
    assert "visual_quality" in prompt
    assert "frame.png" in prompt
    assert "sha256=" in prompt
    sha_prefix = report.artifacts[0].sha256[:12]
    assert review_cites_evaluation([f"[PASS] visual_quality sha256={sha_prefix}"], report) is True
    assert review_cites_evaluation(["只看代码风格"], report) is False
    assert review_cites_evaluation(["visual_quality 看起来不错"], report) is False

    def cited(citations: list[dict]) -> object:
        from agentorchestrator.review import ReviewResult
        return ReviewResult(
            decision="approved", summary="ok", findings=[],
            evidence=["evidence"], citations=citations, confidence=0.9,
        )

    assert review_cites_evaluation(cited([
        {"type": "criterion", "id": "visual_quality", "passed": True},
        {"type": "command", "id": "capture", "passed": True},
    ]), report) is True
    assert review_cites_evaluation(cited([
        {"type": "artifact", "path": report.artifacts[0].path,
         "sha256_prefix": sha_prefix},
    ]), report) is True
    assert review_cites_evaluation(cited([
        {"type": "criterion", "id": "visual_quality", "passed": False},
    ]), report) is False
    assert review_cites_evaluation(cited([
        {"type": "command", "id": "capture", "passed": True},
        {"type": "criterion", "id": "unknown", "passed": True},
    ]), report) is False
    assert review_cites_evaluation(["short"], report) is False


def test_failed_command_fails_criteria_and_records_exit_code(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    command = EvaluationCommandSettings(
        id="run",
        command=[sys.executable, "-c", "import sys; sys.exit(7)"],
        criteria=[
            "runtime_stability", "visual_quality", "interaction_flow",
            "performance", "gameplay_flow",
        ],
        artifacts=["missing.png"],
    )
    report = run(run_product_evaluation(
        workspace=str(workspace),
        settings=_settings(tmp_path, command),
        requirements={},
        run_id="run_failed",
        round_no=1,
    ))
    assert report.status == "failed"
    assert report.passed is False
    assert report.commands[0].exit_code == 7
    assert "visual_quality" in {item.id for item in report.criteria if not item.passed}
    assert report.summary
    assert report.manifest_path and Path(report.manifest_path).is_file()


def test_stale_or_missing_visual_artifact_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old = workspace / "old.png"
    old.write_bytes(b"old screenshot")
    old_time = time.time()
    os.utime(old, (old_time, old_time))
    command = EvaluationCommandSettings(
        id="capture",
        command=[sys.executable, "-c", "print('no new artifact')"],
        criteria=[
            "runtime_stability", "visual_quality", "interaction_flow",
            "performance", "gameplay_flow",
        ],
        artifacts=[str(old)],
    )
    report = run(run_product_evaluation(
        workspace=str(workspace),
        settings=_settings(tmp_path, command),
        requirements={},
        run_id="run_stale",
        round_no=1,
    ))
    assert report.status == "failed"
    visual = next(item for item in report.criteria if item.id == "visual_quality")
    assert visual.passed is False
    assert "过期" in visual.detail or "没有" in visual.detail
    assert report.artifacts and report.artifacts[0].fresh is False


def test_command_timeout_is_failure_not_success(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    command = _game_command(
        "import time; time.sleep(5)", timeout=0.15,
    )
    report = run(run_product_evaluation(
        workspace=str(workspace),
        settings=_settings(tmp_path, command),
        requirements={},
        run_id="run_timeout",
        round_no=1,
    ))
    assert report.status == "failed"
    assert report.commands[0].timed_out is True
    assert report.commands[0].passed is False
    assert "超时" in (report.commands[0].error or "")


def test_artifact_paths_cannot_escape_workspace_or_output_dir(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")
    parent_secret = tmp_path / "parent-secret.png"
    parent_secret.write_bytes(b"secret")
    symlink = workspace / "link.png"
    symlink_created = False
    try:
        os.symlink(outside, symlink)
        symlink_created = True
    except (OSError, NotImplementedError):
        pass
    artifacts = [str(outside), "../parent-secret.png"]
    if symlink_created:
        artifacts.append("link.png")
    command = EvaluationCommandSettings(
        id="capture",
        command=[sys.executable, "-c", "print('no artifacts')"],
        criteria=[
            "runtime_stability", "visual_quality", "interaction_flow",
            "performance", "gameplay_flow",
        ],
        artifacts=artifacts,
    )
    report = run(run_product_evaluation(
        workspace=str(workspace),
        settings=_settings(tmp_path, command),
        requirements={},
        run_id="run_sandbox",
        round_no=1,
    ))
    assert report.status == "failed"
    assert report.artifacts == []
    visual = next(item for item in report.criteria if item.id == "visual_quality")
    assert visual.passed is False


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, check=False,
        )
        return str(pid) in (result.stdout or "")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _force_kill_pid(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                       capture_output=True, check=False)
    else:
        import signal
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def test_timeout_kills_child_process_tree(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pid_file = workspace / "child.pid"
    script = workspace / "spawn_child.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    command = EvaluationCommandSettings(
        id="capture",
        command=[sys.executable, "spawn_child.py", str(pid_file)],
        criteria=[
            "runtime_stability", "visual_quality", "interaction_flow",
            "performance", "gameplay_flow",
        ],
        timeout=1.5,
    )
    child_pid: int | None = None
    try:
        report = run(run_product_evaluation(
            workspace=str(workspace),
            settings=_settings(tmp_path, command),
            requirements={},
            run_id="run_tree",
            round_no=1,
        ))
        assert report.commands[0].timed_out is True
        assert pid_file.is_file()
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.time() + 3
        while time.time() < deadline and _pid_alive(child_pid):
            time.sleep(0.1)
        assert _pid_alive(child_pid) is False
    finally:
        if child_pid is not None and _pid_alive(child_pid):
            _force_kill_pid(child_pid)


def test_required_evidence_without_commands_fails_closed(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    settings = EvaluationSettings(project_type="game", commands=[])
    report = run(run_product_evaluation(
        workspace=str(workspace),
        settings=settings,
        requirements={"require_product_evidence": True},
        run_id="run_missing",
        round_no=1,
    ))
    assert report.active is True
    assert report.status == "unavailable"
    assert report.passed is False
    assert "未在 evaluation.commands 配置" in report.summary
    assert report.manifest_path and Path(report.manifest_path).is_file()


def test_unmapped_required_criterion_is_configuration_failure(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    command = EvaluationCommandSettings(
        id="only-visual",
        command=[sys.executable, "-c", "print('ok')"],
        criteria=["visual_quality"],
    )
    settings = EvaluationSettings(project_type="game", commands=[command])
    report = run(run_product_evaluation(
        workspace=str(workspace),
        settings=settings,
        requirements={},
        run_id="run_unmapped",
        round_no=1,
    ))
    assert report.status == "unavailable"
    assert "runtime_stability" in report.summary


def test_unconfigured_evaluator_is_skipped_unless_required() -> None:
    settings = EvaluationSettings(project_type="auto", commands=[])
    assert evaluation_required(settings, {}) is False
    assert evaluation_required(settings, {"require_product_evidence": True}) is True
    report = run(run_product_evaluation(
        workspace=None,
        settings=settings,
        requirements={},
        run_id="run_skip",
        round_no=1,
    ))
    assert report.active is False
    assert report.status == "skipped"


def test_project_type_detection_and_guidance(tmp_path: Path) -> None:
    workspace = tmp_path / "game"
    workspace.mkdir()
    (workspace / "package.json").write_text(
        json.dumps({"dependencies": {"three": "^0.180.0"}, "scripts": {"capture": "node c.mjs"}}),
        encoding="utf-8",
    )
    assert detect_project_type(workspace) == "game"
    profile = resolve_evaluation_profile(None, workspace)
    assert profile.project_type == "game"
    guidance = evaluation_guidance(None, workspace)
    assert "画面质量" in guidance
    assert "无头浏览器" in guidance

    web = tmp_path / "web"
    web.mkdir()
    (web / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^19.0.0"}}), encoding="utf-8",
    )
    assert detect_project_type(web) == "web"


def test_config_loads_evaluation_commands(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "agents: {}\n"
        "evaluation:\n"
        "  enabled: true\n"
        "  project_type: generic\n"
        "  artifact_dir: data/eval-test\n"
        "  commands:\n"
        "    - id: smoke\n"
        "      command: [python, -c, \"print('ok')\"]\n"
        "      criteria: [runtime_execution, product_evidence]\n"
        "      artifacts: [\"*.txt\"]\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert config.evaluation.project_type == "generic"
    assert len(config.evaluation.commands) == 1
    assert config.evaluation.commands[0].id == "smoke"
    assert config.evaluation.commands[0].criterion_ids() == [
        "runtime_execution", "product_evidence",
    ]
