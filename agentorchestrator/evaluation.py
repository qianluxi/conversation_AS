from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PROJECT_TYPES = ("auto", "generic", "game", "web", "data", "quant", "writing")
ProjectType = Literal["auto", "generic", "game", "web", "data", "quant", "writing"]
ArtifactKind = Literal["none", "any", "visual"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _basename(path: str | Path) -> str:
    return Path(str(path)).name


class EvaluationCommandSettings(BaseModel):
    """协调器独立执行的实测命令；不通过 shell 解析，命令来自可信配置而非 Agent。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    label: str = ""
    command: list[str] | str
    timeout: float = Field(default=180.0, gt=0, le=3600)
    required: bool = True
    criterion: str | None = None
    criteria: list[str] = Field(default_factory=list)
    artifacts: list[str] = Field(default_factory=list)
    expected_exit_codes: list[int] = Field(default_factory=lambda: [0], min_length=1)
    cwd: str | None = None

    @field_validator("id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("评估命令 id 不能为空")
        if any(ch.isspace() for ch in cleaned):
            raise ValueError("评估命令 id 不能包含空白字符")
        return cleaned

    @field_validator("command")
    @classmethod
    def _normalize_command(cls, value: list[str] | str) -> list[str]:
        if isinstance(value, str):
            parts = shlex.split(value, posix=os.name != "nt")
            if os.name == "nt":
                # shlex(posix=False) 会保留环绕引号；统一去掉最外层成对引号。
                parts = [
                    part[1:-1]
                    if len(part) >= 2 and part[0] == part[-1] and part[0] in {"'", '"'}
                    else part
                    for part in parts
                ]
        else:
            parts = [str(item) for item in value]
        parts = [part for part in parts if part != ""]
        if not parts:
            raise ValueError("评估命令不能为空")
        return parts

    @field_validator("criteria", "artifacts", "expected_exit_codes", mode="before")
    @classmethod
    def _list_default(cls, value: Any) -> Any:
        return [] if value is None else value

    @model_validator(mode="after")
    def _valid_criteria(self) -> "EvaluationCommandSettings":
        for item in self.criteria + ([self.criterion] if self.criterion else []):
            if not str(item).strip():
                raise ValueError("评估命令 criteria 中不能有空字符串")
        for pattern in self.artifacts:
            if not str(pattern).strip():
                raise ValueError("评估命令 artifacts 中不能有空模式")
        return self

    def criterion_ids(self, default: str | None = None) -> list[str]:
        merged: list[str] = []
        for item in [*self.criteria, self.criterion]:
            if item and item.strip() and item.strip() not in merged:
                merged.append(item.strip())
        if not merged and default:
            merged.append(default)
        return merged


class EvaluationCriterion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str
    artifact_kind: ArtifactKind = "any"
    required: bool = True


class EvaluationProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_type: str
    label: str
    criteria: list[EvaluationCriterion]
    guidance: str


class EvaluationSettings(BaseModel):
    """产品实测评估配置；配置了 commands（或要求产品证据）即启用独立验收门禁。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    project_type: ProjectType = "auto"
    commands: list[EvaluationCommandSettings] = Field(default_factory=list)
    artifact_dir: str = "data/evaluations"
    require_fresh_artifacts: bool = True
    max_log_chars: int = Field(default=12000, ge=256, le=200000)
    max_artifacts: int = Field(default=200, ge=1, le=5000)


EVALUATION_PROFILES: dict[str, EvaluationProfile] = {
    "generic": EvaluationProfile(
        project_type="generic",
        label="通用产品评估器",
        criteria=[
            EvaluationCriterion(
                id="runtime_execution",
                label="真实执行",
                description="实际运行产品入口/命令并取得可核对退出状态与控制台输出，而不是只跑静态检查。",
                artifact_kind="none",
            ),
            EvaluationCriterion(
                id="product_evidence",
                label="产品产物证据",
                description="保存能证明产品行为的实际产物（输出文件、报告或截图）并记录哈希。",
                artifact_kind="any",
            ),
        ],
        guidance=(
            "至少执行一次真实产品流程并保存可复核的运行产物（可用项目已有 smoke/capture、"
            "无头浏览器/CDP 或等价命令行实测）；单元测试不能替代产品运行。"
        ),
    ),
    "game": EvaluationProfile(
        project_type="game",
        label="3D/游戏产品评估器",
        criteria=[
            EvaluationCriterion(
                id="runtime_stability",
                label="运行稳定性",
                description="实际启动并运行游戏，控制台零致命错误、流程可完成。",
                artifact_kind="none",
            ),
            EvaluationCriterion(
                id="visual_quality",
                label="画面质量",
                description="采集起点/中段/关键状态/终点截图，检查构图、材质、光照、纵深与明显穿帮。",
                artifact_kind="visual",
            ),
            EvaluationCriterion(
                id="interaction_flow",
                label="动态与操控体验",
                description="用固定输入轨迹或回放验证转向、跳跃、落地、镜头和喷雪等动态反馈。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="performance",
                label="性能",
                description="采集帧时间/绘制调用/负载等实际性能数据，不能以类型检查替代。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="gameplay_flow",
                label="玩法完整性",
                description="从开始到终点完成完整玩法流程，并覆盖碰撞/重置等异常场景。",
                artifact_kind="any",
            ),
        ],
        guidance=(
            "必须用项目自带 capture/visual:diff/bench/smoke 或无头浏览器 CDP 实际运行游戏，"
            "采集截图、输入回放/遥测、性能数据和完整流程证据；不能用单元测试或截图自述替代。"
        ),
    ),
    "web": EvaluationProfile(
        project_type="web",
        label="Web 产品评估器",
        criteria=[
            EvaluationCriterion(
                id="runtime_stability",
                label="运行稳定性",
                description="实际启动并访问页面，控制台零致命错误。",
                artifact_kind="none",
            ),
            EvaluationCriterion(
                id="visual_quality",
                label="页面视觉",
                description="桌面与窄屏截图，检查布局、层次、溢出与可读性。",
                artifact_kind="visual",
            ),
            EvaluationCriterion(
                id="interaction_flow",
                label="交互流程",
                description="用浏览器自动化完成关键用户操作并留存结果/截图。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="accessibility_responsive",
                label="可访问性与响应式",
                description="检查键盘/语义/对比度/窄屏布局并保存可复核产物。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="performance",
                label="性能",
                description="记录加载与交互性能观测数据。",
                artifact_kind="any",
            ),
        ],
        guidance="用无头浏览器实际访问页面并完成关键交互，保存桌面/窄屏截图与性能记录。",
    ),
    "data": EvaluationProfile(
        project_type="data",
        label="数据分析评估器",
        criteria=[
            EvaluationCriterion(
                id="data_integrity",
                label="数据完整性",
                description="对真实数据运行校验并保存校验报告。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="reproducibility",
                label="结果可复现",
                description="固定种子/输入重复运行并保存可比对的输出产物。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="result_quality",
                label="结果质量",
                description="保存指标计算与样本核对结果。",
                artifact_kind="any",
            ),
        ],
        guidance="在真实数据上执行流程并保存可复算指标与校验产物。",
    ),
    "quant": EvaluationProfile(
        project_type="quant",
        label="量化策略评估器",
        criteria=[
            EvaluationCriterion(
                id="reproducibility",
                label="回测可复现",
                description="固定数据/参数重复运行并保存结果产物。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="out_of_sample",
                label="样本外表现",
                description="保存样本外净值/交易明细/指标。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="risk_drawdown",
                label="成本与回撤",
                description="保存包含交易成本、最大回撤和风险指标的产物。",
                artifact_kind="any",
            ),
        ],
        guidance="实际运行回测并保存样本外、成本与风险产物，不能只报告样本内收益。",
    ),
    "writing": EvaluationProfile(
        project_type="writing",
        label="写作/内容工具评估器",
        criteria=[
            EvaluationCriterion(
                id="structure_quality",
                label="结构完整性",
                description="生成实际内容成品并保存。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="consistency",
                label="一致性",
                description="检查人物/设定/逻辑一致性并保存检查产物。",
                artifact_kind="any",
            ),
            EvaluationCriterion(
                id="readability",
                label="可读性",
                description="保存面向读者的校阅结论或可读性指标。",
                artifact_kind="any",
            ),
        ],
        guidance="实际生成内容成品并保存结构与一致性检查证据。",
    ),
}

_VISUAL_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".mp4", ".webm", ".mov",
}


class ArtifactEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: str
    size: int
    modified_at: float
    fresh: bool
    artifact_kind: str
    command_id: str


class CommandEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    command: list[str]
    criterion_ids: list[str]
    expected_exit_codes: list[int]
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    passed: bool
    required: bool
    stdout_path: str
    stderr_path: str
    stdout_tail: str
    stderr_tail: str
    artifacts: list[ArtifactEvidence] = Field(default_factory=list)
    error: str | None = None


class CriterionEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str
    required: bool
    passed: bool
    artifact_kind: str
    command_ids: list[str] = Field(default_factory=list)
    artifacts: list[ArtifactEvidence] = Field(default_factory=list)
    detail: str = ""


class ProductEvaluationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active: bool
    status: Literal["skipped", "passed", "failed", "unavailable"]
    passed: bool
    project_type: str
    profile_label: str
    summary: str
    run_id: str | None = None
    round: int | None = None
    criteria: list[CriterionEvidence] = Field(default_factory=list)
    commands: list[CommandEvidence] = Field(default_factory=list)
    artifacts: list[ArtifactEvidence] = Field(default_factory=list)
    manifest_path: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    unavailable_reason: str | None = None


def _safe_package_json(workspace: Path) -> dict[str, Any]:
    try:
        raw = json.loads((workspace / "package.json").read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def detect_project_type(workspace: str | Path | None) -> str:
    """按工作区可观察文件选择评估器；无法判断时回退 generic。"""
    if not workspace:
        return "generic"
    root = Path(workspace).expanduser()
    if not root.is_dir():
        return "generic"
    package = _safe_package_json(root)
    deps: dict[str, Any] = {}
    for key in ("dependencies", "devDependencies"):
        value = package.get(key)
        if isinstance(value, dict):
            deps.update(value)
    scripts = package.get("scripts")
    script_text = " ".join(str(value) for value in scripts.values()).lower() if isinstance(scripts, dict) else ""
    dep_text = " ".join(str(name) for name in deps).lower()
    if any(token in dep_text for token in ("three", "babylon", "phaser", "pixi", "unity-webgl")):
        return "game"
    if any(token in script_text for token in ("capture", "visual:diff", "bench", "smoke:high")):
        return "game"
    if any(token in dep_text for token in ("react", "vue", "svelte", "next", "nuxt", "vite")):
        return "web"
    try:
        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8").lower()
        if any(token in pyproject for token in ("pandas", "polars", "jupyter", "dask")):
            return "data"
        if any(token in pyproject for token in ("backtrader", "vectorbt", "zipline", "quant")):
            return "quant"
    except OSError:
        pass
    if (root / "index.html").is_file():
        return "web"
    return "generic"


def resolve_evaluation_profile(
    settings: EvaluationSettings | None, workspace: str | Path | None,
) -> EvaluationProfile:
    requested = settings.project_type if settings else "auto"
    if requested == "auto":
        requested = detect_project_type(workspace)
    return EVALUATION_PROFILES.get(requested, EVALUATION_PROFILES["generic"])


def evaluation_required(
    settings: EvaluationSettings | None, requirements: dict[str, Any] | None = None,
) -> bool:
    requirements = requirements or {}
    if requirements.get("require_product_evidence"):
        return True
    if settings is None or not settings.enabled:
        return False
    return bool(settings.commands)


def evaluation_guidance(
    settings: EvaluationSettings | None, workspace: str | Path | None,
) -> str:
    profile = resolve_evaluation_profile(settings, workspace)
    lines = [
        f"【产品验收维度（{profile.label}，project_type={profile.project_type}）】",
        profile.guidance,
    ]
    for criterion in profile.criteria:
        artifact = {
            "none": "真实运行输出",
            "visual": "本次新生成的截图/录像",
            "any": "本次新生成的产物文件",
        }[criterion.artifact_kind]
        lines.append(
            f"- {criterion.id}（{criterion.label}，{artifact}）：{criterion.description}"
        )
    return "\n".join(lines) + "\n"


def _substitute(value: str, mapping: dict[str, str]) -> str:
    for key, replacement in mapping.items():
        value = value.replace("{" + key + "}", replacement)
    return value


def _has_glob(pattern: str) -> bool:
    return any(token in pattern for token in ("*", "?", "["))


def _resolve_artifact_paths(pattern: str, workspace: Path, out_dir: Path) -> list[Path]:
    import glob

    workspace_root = workspace.resolve()
    out_root = out_dir.resolve()

    def _allowed(path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return resolved.is_relative_to(workspace_root) or resolved.is_relative_to(out_root)

    candidates: list[Path] = []
    expanded = Path(pattern).expanduser()
    if expanded.is_absolute():
        if _has_glob(pattern):
            candidates.extend(Path(item) for item in glob.glob(pattern, recursive=True))
        elif expanded.is_file():
            candidates.append(expanded)
    else:
        for base in (out_dir, workspace):
            combined = base / pattern
            if _has_glob(str(combined)):
                candidates.extend(Path(item) for item in glob.glob(str(combined), recursive=True))
            elif combined.is_file():
                candidates.append(combined)
    result: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            if not path.is_file() or not _allowed(path):
                continue
            resolved = str(path.resolve())
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            result.append(path)
    return sorted(result)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _artifact_kind(path: str | Path) -> str:
    return "visual" if Path(str(path)).suffix.lower() in _VISUAL_SUFFIXES else "file"


def _artifact_allowed(kind: str, artifact_kind: str) -> bool:
    if artifact_kind == "none":
        return True
    if artifact_kind == "visual":
        return kind == "visual"
    return True


def _write_manifest(out_dir: Path, result: ProductEvaluationResult) -> str | None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / "evaluation.json"
        temp = target.with_suffix(".json.tmp")
        temp.write_text(
            json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temp.replace(target)
        return str(target.resolve())
    except OSError:
        return None


def _trim(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit // 2] + "\n…（已截断）…\n" + text[-(limit // 2):]


async def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
    """终止整棵子进程树（POSIX 进程组 / Windows taskkill /T）。"""
    if process.returncode is not None:
        return
    if os.name == "nt":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/T", "/F", "/PID", str(process.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5)
        except (OSError, asyncio.TimeoutError):
            try:
                process.kill()
            except ProcessLookupError:
                pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except asyncio.TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass


async def _collect_killed_output(
    process: asyncio.subprocess.Process,
) -> tuple[bytes, bytes]:
    try:
        return await asyncio.wait_for(process.communicate(), timeout=5)
    except (asyncio.TimeoutError, ValueError):
        return b"", b""


async def _execute_command(
    command: EvaluationCommandSettings,
    *,
    workspace: Path,
    out_dir: Path,
    mapping: dict[str, str],
    settings: EvaluationSettings,
    round_no: int,
) -> CommandEvidence:
    criterion_ids = command.criterion_ids()
    argv = [_substitute(part, mapping) for part in command.command]
    cwd_text = _substitute(command.cwd, mapping) if command.cwd else str(workspace)
    cwd = Path(cwd_text).expanduser()
    if not cwd.is_absolute():
        cwd = workspace / cwd

    safe_id = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in command.id)
    stdout_path = out_dir / f"{safe_id}.stdout.log"
    stderr_path = out_dir / f"{safe_id}.stderr.log"
    patterns = [_substitute(pattern, mapping) for pattern in command.artifacts]
    preexisting: dict[str, tuple[int, int]] = {}
    for pattern in patterns:
        for path in _resolve_artifact_paths(pattern, workspace, out_dir):
            try:
                stat = path.stat()
                preexisting[str(path.resolve())] = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                continue
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    stdout_text = ""
    stderr_text = ""
    error: str | None = None

    try:
        if not cwd.is_dir():
            raise FileNotFoundError(f"工作目录不存在: {cwd}")
        env = dict(os.environ)
        env.update(
            EVAL_ARTIFACT_DIR=str(out_dir),
            EVAL_WORKSPACE=str(workspace),
            EVAL_RUN_ID=mapping["run_id"],
            EVAL_ROUND=str(round_no),
        )
        exec_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            exec_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            exec_kwargs["start_new_session"] = True
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **exec_kwargs,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(), timeout=command.timeout,
            )
        except asyncio.CancelledError:
            await _terminate_process_tree(process)
            await _collect_killed_output(process)
            raise
        except asyncio.TimeoutError:
            timed_out = True
            await _terminate_process_tree(process)
            stdout_bytes, stderr_bytes = await _collect_killed_output(process)
            error = f"命令超时（{command.timeout}s）"
        exit_code = process.returncode
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    except (OSError, ValueError) as exc:
        error = f"{type(exc).__name__}: {exc}"

    stdout_path.write_text(stdout_text, encoding="utf-8", errors="replace")
    stderr_path.write_text(stderr_text, encoding="utf-8", errors="replace")
    duration = round(time.monotonic() - started, 3)
    passed = not timed_out and exit_code in command.expected_exit_codes
    artifacts: list[ArtifactEvidence] = []
    for pattern in patterns:
        for path in _resolve_artifact_paths(pattern, workspace, out_dir):
            try:
                stat = path.stat()
                modified = stat.st_mtime
                resolved = str(path.resolve())
                signature = (stat.st_mtime_ns, stat.st_size)
                fresh = (
                    resolved not in preexisting
                    or preexisting[resolved] != signature
                )
                artifacts.append(
                    ArtifactEvidence(
                        path=resolved,
                        sha256=_sha256_file(path),
                        size=stat.st_size,
                        modified_at=modified,
                        fresh=fresh,
                        artifact_kind=_artifact_kind(path),
                        command_id=command.id,
                    )
                )
            except OSError as exc:
                error = error or f"产物读取失败: {path}: {exc}"
            if len(artifacts) >= settings.max_artifacts:
                break
        if len(artifacts) >= settings.max_artifacts:
            break

    if not passed and error is None:
        error = f"退出码 {exit_code}，期望 {command.expected_exit_codes}"
    return CommandEvidence(
        id=command.id,
        label=command.label or command.id,
        command=argv,
        criterion_ids=criterion_ids,
        expected_exit_codes=list(command.expected_exit_codes),
        exit_code=exit_code,
        timed_out=timed_out,
        duration_seconds=duration,
        passed=passed,
        required=command.required,
        stdout_path=str(stdout_path.resolve()),
        stderr_path=str(stderr_path.resolve()),
        stdout_tail=_trim(stdout_text, min(settings.max_log_chars, 2000)),
        stderr_tail=_trim(stderr_text, min(settings.max_log_chars, 1200)),
        artifacts=artifacts,
        error=error,
    )


def _unavailable_result(
    *,
    project_type: str,
    profile: EvaluationProfile,
    summary: str,
    run_id: str | None,
    round_no: int | None,
    started_at: str,
    out_dir: Path | None = None,
) -> ProductEvaluationResult:
    result = ProductEvaluationResult(
        active=True,
        status="unavailable",
        passed=False,
        project_type=project_type,
        profile_label=profile.label,
        summary=summary,
        run_id=run_id,
        round=round_no,
        started_at=started_at,
        finished_at=_utc_now(),
        unavailable_reason=summary,
    )
    if out_dir is not None:
        result.manifest_path = _write_manifest(out_dir, result)
    return result


async def run_product_evaluation(
    *,
    workspace: str | Path | None,
    settings: EvaluationSettings | None,
    requirements: dict[str, Any] | None,
    run_id: str,
    round_no: int,
    artifact_root: str | Path | None = None,
) -> ProductEvaluationResult:
    """独立运行产品实测命令并生成可核查证据报告（失败关闭）。"""
    requirements = requirements or {}
    effective_settings = settings or EvaluationSettings()
    profile = resolve_evaluation_profile(effective_settings, workspace)
    project_type = profile.project_type
    started_at = _utc_now()

    if not evaluation_required(effective_settings, requirements):
        return ProductEvaluationResult(
            active=False,
            status="skipped",
            passed=True,
            project_type=project_type,
            profile_label=profile.label,
            summary="未配置产品实测评估器，也未要求产品实测证据。",
            run_id=run_id,
            round=round_no,
            started_at=started_at,
            finished_at=_utc_now(),
        )

    if not effective_settings.enabled:
        return _unavailable_result(
            project_type=project_type,
            profile=profile,
            summary="评估器已禁用（evaluation.enabled=false），但任务要求产品实测证据。",
            run_id=run_id,
            round_no=round_no,
            started_at=started_at,
        )

    out_root = Path(effective_settings.artifact_dir).expanduser()
    if artifact_root is not None:
        out_root = Path(artifact_root).expanduser()
    if not out_root.is_absolute():
        out_root = Path.cwd() / out_root
    out_dir = out_root / run_id / f"round-{round_no}"

    if not workspace:
        return _unavailable_result(
            project_type=project_type,
            profile=profile,
            summary="未指定工作区，无法运行产品实测评估器。",
            run_id=run_id,
            round_no=round_no,
            started_at=started_at,
            out_dir=out_dir,
        )
    workspace_path = Path(workspace).expanduser()
    if not workspace_path.is_dir():
        return _unavailable_result(
            project_type=project_type,
            profile=profile,
            summary=f"工作区不存在或不是目录：{workspace}",
            run_id=run_id,
            round_no=round_no,
            started_at=started_at,
            out_dir=out_dir,
        )
    workspace_path = workspace_path.resolve()

    if not effective_settings.commands:
        return _unavailable_result(
            project_type=project_type,
            profile=profile,
            summary="任务要求产品实测证据，但未在 evaluation.commands 配置任何实测命令。",
            run_id=run_id,
            round_no=round_no,
            started_at=started_at,
            out_dir=out_dir,
        )

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _unavailable_result(
            project_type=project_type,
            profile=profile,
            summary=f"无法创建实测产物目录 {out_dir}: {exc}",
            run_id=run_id,
            round_no=round_no,
            started_at=started_at,
        )

    criterion_by_id = {item.id: item for item in profile.criteria}
    default_criterion = next(
        (item.id for item in profile.criteria if not item.required), profile.criteria[0].id,
    )
    command_ids = [item.id for item in effective_settings.commands]
    if len(command_ids) != len(set(command_ids)):
        return _unavailable_result(
            project_type=project_type,
            profile=profile,
            summary="evaluation.commands 中存在重复的命令 id。",
            run_id=run_id,
            round_no=round_no,
            started_at=started_at,
            out_dir=out_dir,
        )
    normalized_commands: list[EvaluationCommandSettings] = []
    for command in effective_settings.commands:
        ids = command.criterion_ids(default_criterion)
        unknown = [item for item in ids if item not in criterion_by_id]
        if unknown:
            return _unavailable_result(
                project_type=project_type,
                profile=profile,
                summary=f"验收命令 {command.id} 引用了未知验收维度：{', '.join(unknown)}",
                run_id=run_id,
                round_no=round_no,
                started_at=started_at,
                out_dir=out_dir,
            )
        normalized_commands.append(
            command.model_copy(update={"criteria": ids, "criterion": None}),
        )

    mapped_criteria = {cid for command in normalized_commands for cid in command.criteria}
    missing_criteria = [
        item.id for item in profile.criteria
        if item.required and item.id not in mapped_criteria
    ]
    if missing_criteria:
        return _unavailable_result(
            project_type=project_type,
            profile=profile,
            summary=(
                "评估配置缺少必需验收维度的实测命令："
                + ", ".join(missing_criteria)
            ),
            run_id=run_id,
            round_no=round_no,
            started_at=started_at,
            out_dir=out_dir,
        )

    mapping = {
        "workspace": str(workspace_path),
        "artifact_dir": str(out_dir),
        "run_id": run_id,
        "round": str(round_no),
        "python": sys.executable,
    }
    command_results: list[CommandEvidence] = []
    for command in normalized_commands:
        command_results.append(
            await _execute_command(
                command,
                workspace=workspace_path,
                out_dir=out_dir,
                mapping=mapping,
                settings=effective_settings,
                round_no=round_no,
            )
        )

    all_artifacts: list[ArtifactEvidence] = []
    for command in command_results:
        all_artifacts.extend(command.artifacts)

    criteria_results: list[CriterionEvidence] = []
    for criterion in profile.criteria:
        mapped = [
            command for command in command_results
            if criterion.id in command.criterion_ids
        ]
        required_mapped = [command for command in mapped if command.required]
        arts = [
            artifact
            for command in mapped
            for artifact in command.artifacts
            if _artifact_allowed(artifact.artifact_kind, criterion.artifact_kind)
            and (artifact.fresh or not effective_settings.require_fresh_artifacts)
        ]
        detail = ""
        passed = True
        if not mapped:
            passed = False
            detail = "没有配置针对该验收维度的实测命令"
        elif any(not command.passed for command in required_mapped):
            passed = False
            failed = [
                f"{command.id}(exit={command.exit_code}, timed_out={command.timed_out})"
                for command in required_mapped if not command.passed
            ]
            detail = "实测命令失败：" + ", ".join(failed)
        elif criterion.artifact_kind != "none" and not arts:
            passed = False
            stale = [
                artifact
                for command in mapped for artifact in command.artifacts
                if _artifact_allowed(artifact.artifact_kind, criterion.artifact_kind)
                and not artifact.fresh
            ]
            if stale:
                detail = f"产物不是本次实测新生成的（已过期）：{len(stale)} 个"
            elif criterion.artifact_kind == "visual":
                detail = "缺少本次实测新生成的截图/录像产物"
            else:
                detail = "缺少本次实测新生成的产物文件"
        elif required_mapped:
            detail = (
                f"命令通过（{', '.join(command.id for command in required_mapped)}）；"
                f"新产物 {len(arts)} 个"
            )
        else:
            detail = f"仅可选命令覆盖；新产物 {len(arts)} 个"

        criteria_results.append(
            CriterionEvidence(
                id=criterion.id,
                label=criterion.label,
                description=criterion.description,
                required=criterion.required,
                passed=passed,
                artifact_kind=criterion.artifact_kind,
                command_ids=[command.id for command in mapped],
                artifacts=arts,
                detail=detail,
            )
        )

    required_command_failed = [
        command for command in command_results if command.required and not command.passed
    ]
    passed = (
        all(item.passed for item in criteria_results if item.required)
        and not required_command_failed
    )
    if passed:
        summary = (
            f"产品实测通过：{len(criteria_results)} 个验收维度均有实测命令与产物证据。"
        )
    else:
        failed_labels = [item.label for item in criteria_results if item.required and not item.passed]
        parts: list[str] = []
        if failed_labels:
            parts.append("未通过验收维度：" + "、".join(failed_labels))
        if required_command_failed:
            parts.append(
                "失败命令：" + ", ".join(
                    f"{command.id}(exit={command.exit_code}, timeout={command.timed_out})"
                    for command in required_command_failed
                )
            )
        summary = "；".join(parts) or "产品实测未通过"
    result = ProductEvaluationResult(
        active=True,
        status="passed" if passed else "failed",
        passed=passed,
        project_type=project_type,
        profile_label=profile.label,
        summary=summary,
        run_id=run_id,
        round=round_no,
        criteria=criteria_results,
        commands=command_results,
        artifacts=all_artifacts,
        started_at=started_at,
        finished_at=_utc_now(),
    )
    result.manifest_path = _write_manifest(out_dir, result)
    if result.manifest_path is None:
        result.status = "unavailable"
        result.passed = False
        result.unavailable_reason = "无法写入产品实测报告 evaluation.json"
        result.summary = result.unavailable_reason
    return result


def evaluation_prompt(report: ProductEvaluationResult | dict[str, Any] | None) -> str:
    """把协调器实测报告渲染为 Reviewer/Worker 可引用的结构化证据。"""
    if not report:
        return ""
    if isinstance(report, dict):
        try:
            report = ProductEvaluationResult.model_validate(report)
        except Exception:  # noqa: BLE001
            return "【产品实测报告】\n（报告结构无法解析）\n"
    lines = [
        "【协调器独立执行的产品实测报告（真实命令/产物证据，不是 Agent 自述）】",
        f"- 项目评估器：{report.profile_label}（project_type={report.project_type}）",
        f"- 状态：{report.status}；通过：{report.passed}",
        f"- 摘要：{report.summary}",
    ]
    if report.manifest_path:
        lines.append(f"- 报告清单：{report.manifest_path}")
    if report.criteria:
        lines.append("- 验收维度：")
        for item in report.criteria:
            mark = "PASS" if item.passed else "FAIL"
            lines.append(
                f"  - [{mark}] {item.id}（{item.label}，required={item.required}）：{item.detail}"
            )
            for artifact in item.artifacts[:8]:
                lines.append(
                    f"    - 产物 {artifact.path} | sha256={artifact.sha256[:16]}… | "
                    f"bytes={artifact.size} | fresh={artifact.fresh}"
                )
    if report.commands:
        lines.append("- 实测命令：")
        for command in report.commands:
            lines.append(
                f"  - {command.id} `{' '.join(command.command)}` → exit={command.exit_code}, "
                f"timed_out={command.timed_out}, passed={command.passed}, "
                f"{command.duration_seconds}s；stdout={command.stdout_path}；stderr={command.stderr_path}"
            )
            if command.error:
                lines.append(f"    - 错误：{command.error}")
            if command.stdout_tail.strip():
                lines.append(f"    - stdout: {_trim(command.stdout_tail, 500)}")
            if command.stderr_tail.strip():
                lines.append(f"    - stderr: {_trim(command.stderr_tail, 500)}")
            if command.artifacts:
                for artifact in command.artifacts[:8]:
                    lines.append(
                        f"    - 产物 {artifact.path} | sha256={artifact.sha256[:16]}… | "
                        f"fresh={artifact.fresh}"
                    )
    return "\n".join(lines) + "\n"


def _citation_dict(item: Any) -> dict[str, Any] | None:
    if isinstance(item, dict):
        return item
    if hasattr(item, "model_dump"):
        value = item.model_dump(mode="json")
        return value if isinstance(value, dict) else None
    return None


def _citation_valid(citation: dict[str, Any], report: ProductEvaluationResult) -> bool:
    kind = str(citation.get("type") or "").strip().lower()
    ident = citation.get("id")
    path = citation.get("path")
    sha_prefix = citation.get("sha256_prefix")
    passed = citation.get("passed")
    if kind == "criterion":
        if not ident:
            return False
        match = next((item for item in report.criteria if item.id == str(ident)), None)
        if match is None or not match.passed:
            return False
        return passed is None or passed is True
    if kind == "command":
        if not ident:
            return False
        match = next((item for item in report.commands if item.id == str(ident)), None)
        if match is None or not match.passed:
            return False
        return passed is None or passed is True
    if kind == "artifact":
        if not path and not sha_prefix:
            return False
        for artifact in report.artifacts:
            path_ok = path is None or str(path) == artifact.path
            prefix_text = str(sha_prefix) if sha_prefix is not None else ""
            if path_ok and (sha_prefix is None or (
                len(prefix_text) >= 12 and artifact.sha256.startswith(prefix_text)
            )):
                return passed is None or passed is True
        return False
    return False


def _strict_id_with_state(evidence_text: str, ident: str) -> bool:
    token = re.escape(ident)
    boundary = r"(?<![A-Za-z0-9_.-])" + token + r"(?![A-Za-z0-9_.-])"
    patterns = (
        rf"\[PASS\]\s*{token}(?![A-Za-z0-9_.-])",
        rf"{boundary}[^\n]{{0,200}}\b(?:PASS|passed\s*=\s*True|passed=True)\b",
        rf"\b(?:criterion|command):{token}(?![A-Za-z0-9_.-])[^\n]{{0,200}}\bPASS\b",
    )
    return any(re.search(pattern, evidence_text, re.IGNORECASE) for pattern in patterns)


def review_cites_evaluation(
    evidence: Any, report: ProductEvaluationResult | dict[str, Any] | None,
) -> bool:
    """严格校验 Reviewer 证据引用：结构化 citations 逐项匹配；旧格式仅接受哈希/清单/带状态 ID。"""
    if not report:
        return True
    if isinstance(report, dict):
        try:
            report = ProductEvaluationResult.model_validate(report)
        except Exception:  # noqa: BLE001
            return False
    if hasattr(evidence, "evidence"):
        evidence_items = list(getattr(evidence, "evidence") or [])
        citations = list(getattr(evidence, "citations", []) or [])
    else:
        evidence_items = list(evidence or [])
        citations = []
    if citations:
        parsed = [_citation_dict(item) for item in citations]
        if any(item is None for item in parsed):
            return False
        return all(_citation_valid(item, report) for item in parsed if item is not None)

    haystack = "\n".join(str(item) for item in evidence_items)
    for command in report.commands:
        if command.passed and _strict_id_with_state(haystack, command.id):
            return True
    for criterion in report.criteria:
        if criterion.passed and _strict_id_with_state(haystack, criterion.id):
            return True
    for artifact in report.artifacts:
        if artifact.sha256[:12] in haystack:
            return True
    if report.manifest_path and _basename(report.manifest_path) in haystack:
        return True
    return False
