from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .messaging.schema import TERMINAL_STATUSES

MAX_DELIVERABLE_CHARS = 120000
MAX_PART_CHARS = 80000
INHERITED_CONTEXT_CHARS = 4000
WORKSPACE_ARTIFACT_DIR = ".conversation_as"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _workspace_key(workspace: str | None) -> str:
    if not workspace:
        return "default"
    normalized = os.path.normcase(os.path.realpath(workspace))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _central_dir(store: Any, workspace: str | None) -> Path:
    return (
        store.path.parent / "deliverables" / _workspace_key(workspace)
    ).resolve()


def _output_dir(store: Any, workspace: str | None) -> Path:
    if workspace:
        workspace_path = Path(workspace).expanduser()
        try:
            if workspace_path.is_dir():
                return (workspace_path / WORKSPACE_ARTIFACT_DIR).resolve()
        except OSError:
            pass
    return _central_dir(store, workspace)


def deliverable_path(store: Any, run_id: str, workspace: str | None) -> Path:
    return _output_dir(store, workspace) / f"{run_id}.md"


def user_deliverable_path(store: Any, run_id: str, workspace: str | None) -> Path:
    return _output_dir(store, workspace) / f"{run_id}.user.md"


def read_deliverable(path: str | Path, limit: int = 20000) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""
    if len(text) > limit:
        return text[:limit] + "\n\n…（交付物过长，已截断）\n"
    return text


def find_latest_deliverable(
    store: Any, workspace: str | None, *, exclude_run_id: str | None = None,
) -> tuple[Any, Path, str] | None:
    """返回同工作区最近一个可直接读取的 md 交付物。"""
    desired = _workspace_key(workspace)
    for run in store.list_runs(limit=100):
        if run.run_id == exclude_run_id:
            continue
        if run.status not in TERMINAL_STATUSES:
            continue
        metadata = run.metadata or {}
        run_workspace = metadata.get("workspace")
        if _workspace_key(run_workspace) != desired:
            continue
        candidates: list[Path] = []
        if metadata.get("deliverable_path"):
            candidates.append(Path(str(metadata["deliverable_path"])))
        candidates.append(deliverable_path(store, run.run_id, workspace))
        legacy = _central_dir(store, workspace) / f"{run.run_id}.md"
        if legacy not in candidates:
            candidates.append(legacy)
        for path in candidates:
            if not path.is_file():
                continue
            text = read_deliverable(path)
            if text:
                return run, path, text
    return None


def find_latest_inheritable_deliverable(
    store: Any, workspace: str | None, *, exclude_run_id: str | None = None,
) -> tuple[Any, Path, str] | None:
    """返回同工作区最近一个用于继承的摘要，优先用户摘要而非完整内部报告。"""
    desired = _workspace_key(workspace)
    for run in store.list_runs(limit=100):
        if run.run_id == exclude_run_id:
            continue
        if run.status not in TERMINAL_STATUSES:
            continue
        metadata = run.metadata or {}
        run_workspace = metadata.get("workspace")
        if _workspace_key(run_workspace) != desired:
            continue
        user_candidates: list[Path] = []
        if metadata.get("user_deliverable_path"):
            user_candidates.append(Path(str(metadata["user_deliverable_path"])))
        user_candidates.append(user_deliverable_path(store, run.run_id, workspace))
        legacy_user = _central_dir(store, workspace) / f"{run.run_id}.user.md"
        if legacy_user not in user_candidates:
            user_candidates.append(legacy_user)
        for path in user_candidates:
            if not path.is_file():
                continue
            text = read_deliverable(path, limit=INHERITED_CONTEXT_CHARS)
            if text:
                return run, path, text

        report_candidates: list[Path] = []
        if metadata.get("deliverable_path"):
            report_candidates.append(Path(str(metadata["deliverable_path"])))
        report_candidates.append(deliverable_path(store, run.run_id, workspace))
        legacy_report = _central_dir(store, workspace) / f"{run.run_id}.md"
        if legacy_report not in report_candidates:
            report_candidates.append(legacy_report)
        for path in report_candidates:
            if not path.is_file():
                continue
            text = read_deliverable(path, limit=INHERITED_CONTEXT_CHARS)
            if text:
                return run, path, text
    return None


def _section(value: Any, empty: str = "（无）") -> str:
    if value is None:
        return empty
    if isinstance(value, str):
        return value.strip() or empty
    return json.dumps(value, ensure_ascii=False, indent=2)


def render_deliverable(store: Any, run_id: str) -> Path:
    """为一次 run 生成/刷新 md 交付物，并写回 run.metadata。"""
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(f"未知 run_id: {run_id}")
    metadata = dict(run.metadata or {})
    workspace = metadata.get("workspace")
    workflow = dict(metadata.get("workflow") or {})
    messages = store.list_messages(run_id)
    steps = store.list_steps(run_id)

    worker_name = metadata.get("worker") or "worker"
    plan = str(workflow.get("plan") or "")
    work = ""
    for message in messages:
        if message.from_agent == worker_name and message.reply_to and message.content:
            work = message.content
    if not work:
        work = str(workflow.get("work") or "")
    review = str(workflow.get("review") or "")
    review_result = workflow.get("review_result") or metadata.get("review")

    verification = workflow.get("verification") or {}
    before = verification.get("before") or {}
    after = verification.get("after") or {}
    verify_lines = [
        f"- 工作区：`{workspace or '未指定'}`",
        f"- 校验模式：`{before.get('vcs') or 'unknown'}`",
        f"- 是否发生变化：`{verification.get('changed')}`",
    ]
    for label, snapshot in (("执行前", before), ("执行后", after)):
        if snapshot:
            verify_lines.append(
                f"- {label}：available={snapshot.get('available')}，"
                f"files={snapshot.get('files', 0)}，bytes={snapshot.get('bytes', 0)}，"
                f"reason={snapshot.get('reason') or '无'}"
            )

    inherited_from = metadata.get("inherited_from_run_id")
    inherited_path = metadata.get("inherited_deliverable_path")
    step_lines = [
        f"- {step.role}: `{step.state.value}` "
        f"({step.started_at.isoformat() if step.started_at else '?'} → "
        f"{step.finished_at.isoformat() if step.finished_at else '?'})"
        for step in steps
    ]

    lines = [
        f"# 任务交付物：{run_id}",
        "",
        f"- 目标：{run.goal or '（无）'}",
        f"- 状态：`{run.status.value}` / `{run.phase.value}`",
        f"- 工作区：`{workspace or '未指定'}`",
        f"- OpenCode 模型：`{metadata.get('opencode_model') or '配置默认'}`"
        f"（角色：`{metadata.get('opencode_agent') or '配置默认'}`）",
        f"- WorkBuddy 模型：`{metadata.get('workbuddy_model') or '配置默认'}`",
        f"- 自治级别：`{metadata.get('autonomy_profile') or 'workspace'}`",
        f"- 验收要求：`{metadata.get('requirements') or {}}`",
        f"- Reviewer 模式：`{metadata.get('reviewer_mode') or workflow.get('reviewer_mode') or 'unknown'}`",
        f"- 创建时间：{run.created_at.isoformat()}",
        f"- 更新时间：{run.updated_at.isoformat()}",
        f"- 生成时间：{_utc_now()}",
    ]
    if inherited_from:
        lines.append(f"- 继承自：`{inherited_from}`")
    if inherited_path:
        lines.append(f"- 继承文件：`{inherited_path}`")
    lines += [
        "",
        "## 步骤",
        "",
        "\n".join(step_lines) if step_lines else "（无）",
        "",
        "## 任务方案",
        "",
        _section(plan),
        "",
        "## 执行结果",
        "",
        _section(work),
        "",
        "## 审查结果",
        "",
        _section(review),
        "",
        "### 结构化审查",
        "",
        "```json",
        _section(review_result),
        "```",
        "",
        "## 工作区验证",
        "",
        "\n".join(verify_lines),
        "",
    ]

    evaluation = workflow.get("evaluation") or {}
    if isinstance(evaluation, dict) and evaluation.get("active"):
        eval_lines = [
            f"- 项目评估器：{evaluation.get('profile_label') or evaluation.get('project_type') or ''}",
            f"- 状态：`{evaluation.get('status')}`；通过：`{evaluation.get('passed')}`",
            f"- 摘要：{evaluation.get('summary') or ''}",
        ]
        if evaluation.get("manifest_path"):
            eval_lines.append(f"- 报告清单：`{evaluation.get('manifest_path')}`")
        for criterion in evaluation.get("criteria") or []:
            mark = "PASS" if criterion.get("passed") else "FAIL"
            eval_lines.append(
                f"- [{mark}] {criterion.get('id')}（{criterion.get('label')}）："
                f"{criterion.get('detail') or ''}"
            )
        for command in evaluation.get("commands") or []:
            eval_lines.append(
                f"- 命令 `{command.get('id')}`：exit={command.get('exit_code')}，"
                f"timed_out={command.get('timed_out')}，"
                f"passed={command.get('passed')}，{command.get('duration_seconds')}s"
            )
        for artifact in evaluation.get("artifacts") or []:
            eval_lines.append(
                f"- 产物：`{artifact.get('path')}`，sha256=`{artifact.get('sha256')}`，"
                f"fresh={artifact.get('fresh')}"
            )
        lines += ["## 产品实测验收（协调器独立执行）", "", "\n".join(eval_lines), ""]

    path = deliverable_path(store, run_id, workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(lines)
    parts: list[Path] = []
    if len(content) > MAX_DELIVERABLE_CHARS:
        part_dir = path.parent / f"{run_id}.parts"
        part_dir.mkdir(parents=True, exist_ok=True)
        for old in part_dir.glob("part-*.md"):
            old.unlink(missing_ok=True)
        chunks: list[str] = []
        current: list[str] = []
        size = 0
        for line in lines:
            addition = len(line) + 1
            if current and size + addition > MAX_PART_CHARS:
                chunks.append("\n".join(current))
                current = []
                size = 0
            current.append(line)
            size += addition
        if current:
            chunks.append("\n".join(current))
        for index, chunk in enumerate(chunks, start=1):
            part = part_dir / f"part-{index:02d}.md"
            part.write_text(chunk + "\n", encoding="utf-8")
            parts.append(part)
        header = lines[:9]
        links = [
            f"- [part-{index:02d}]({part.relative_to(path.parent).as_posix()})"
            for index, part in enumerate(parts, start=1)
        ]
        content = "\n".join([
            *header,
            "",
            f"> 交付物超过 {MAX_DELIVERABLE_CHARS} 字符，已拆分为 {len(parts)} 个文件。",
            "",
            "## 拆分文件",
            "",
            *links,
            "",
        ])
        metadata["deliverable_parts"] = [str(part) for part in parts]
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(content, encoding="utf-8")
    temp.replace(path)

    review_text = review_result.get("summary") if isinstance(review_result, dict) else None
    reviewer_summary = (
        review_result.get("user_summary") if isinstance(review_result, dict) else None
    )
    user_body = (reviewer_summary or work or "").strip()
    if len(user_body) > 20000:
        user_body = user_body[:20000] + "\n\n…（摘要过长，完整内容见内部报告）\n"
    user_lines = [
        f"# 用户交付摘要：{run_id}",
        "",
        f"- 目标：{run.goal or '（无）'}",
        f"- 状态：`{run.status.value}` / `{run.phase.value}`",
        f"- 内部报告：`{path}`",
        "",
        "## 结论 / 要点 / 建议",
        "",
        user_body or "本次没有产生面向用户的交付内容；详见内部报告。",
        "",
    ]
    if user_body and review_text:
        user_lines += ["## 审查结论", "", str(review_text).strip(), ""]
    user_path = user_deliverable_path(store, run_id, workspace)
    user_temp = user_path.with_suffix(user_path.suffix + ".tmp")
    user_temp.write_text("\n".join(user_lines), encoding="utf-8")
    user_temp.replace(user_path)

    metadata["deliverable_path"] = str(path)
    metadata["user_deliverable_path"] = str(user_path)
    metadata["deliverable_generated_at"] = _utc_now()
    store.update_run(run_id, metadata=metadata)
    return path
