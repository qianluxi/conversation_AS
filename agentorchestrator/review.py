from __future__ import annotations

import json
import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class ReviewParseError(ValueError):
    """审查结果不是合法结构。协调器不得据此自动批准。"""


class Severity(str, Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    severity: Severity = Severity.MEDIUM
    file: str | None = None
    location: str | None = None
    problem: str = Field(min_length=1)
    suggested_action: str | None = None


class Citation(BaseModel):
    """Reviewer 对协调器实测证据的结构化引用；协调器逐项严格校验。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["criterion", "command", "artifact"]
    id: str | None = None
    path: str | None = None
    sha256_prefix: str | None = None
    passed: bool | None = None

    @model_validator(mode="after")
    def _has_identifier(self) -> "Citation":
        if not any((self.id, self.path, self.sha256_prefix)):
            raise ValueError("citation 至少需要 id、path 或 sha256_prefix")
        return self


MIN_APPROVAL_CONFIDENCE = 0.8


class ReviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "revision_required", "blocked"]
    summary: str = Field(min_length=1)
    user_summary: str | None = None
    findings: list[Finding] = Field(default_factory=list)
    evidence: list[str]
    citations: list[Citation] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _self_consistent(self) -> "ReviewResult":
        if any(not item.strip() for item in self.evidence):
            raise ValueError("evidence 中不能有空字符串")
        if self.decision == "revision_required" and not self.findings:
            raise ValueError("revision_required 必须至少包含一条 findings")
        if self.decision == "approved":
            if not self.evidence:
                raise ValueError("approved 必须至少提供一条 evidence")
            if self.confidence < MIN_APPROVAL_CONFIDENCE:
                raise ValueError(
                    f"approved 的 confidence 不得低于 {MIN_APPROVAL_CONFIDENCE}"
                )
            severe = [f for f in self.findings
                      if f.severity in (Severity.HIGH, Severity.CRITICAL)]
            if severe:
                raise ValueError("存在 high/critical finding 时不能 approved")
        return self

    @property
    def approved(self) -> bool:
        return self.decision == "approved"


REVIEW_CONTRACT = f"""只输出一个 JSON 对象，不要输出 JSON 之外的任何文字。格式：
{{
  "decision": "approved" | "revision_required" | "blocked",
  "summary": "一句话结论（不能为空）",
  "user_summary": "面向用户的简短结论/要点/建议，可选，最多 500 字",
  "findings": [
    {{
      "severity": "info" | "low" | "medium" | "high" | "critical",
      "file": "相对路径或 null",
      "location": "行号/函数名或 null",
      "problem": "问题描述",
      "suggested_action": "建议修改方式或 null"
    }}
  ],
  "evidence": ["可复核的证据，例如命令、文件片段、测试结果（approved 时不能为空）"],
  "citations": [
    {{
      "type": "criterion" | "command" | "artifact",
      "id": "验收维度 id 或命令 id（criterion/command 时必需）",
      "path": "产物绝对路径（artifact 时必需）",
      "sha256_prefix": "产物 SHA-256 前 12 位（artifact 时可提供）",
      "passed": true
    }}
  ],
  "confidence": 0.0
}}
规则：只有证据充分且确认满足要求时才允许 approved；approved 至少需要一条
evidence 且 confidence >= {MIN_APPROVAL_CONFIDENCE}；存在 high/critical finding
时不能 approved；revision_required 必须至少有一条 finding；无法完成审查或缺少
关键信息时用 blocked。不得输出未定义的字段。
存在协调器产品实测报告时：必须只引用报告中真实存在且通过的 criterion/command/artifact；
citations 可选但一旦提供必须逐项严格匹配；无 citations 时 evidence 也必须包含
产物 SHA-256 前 12 位、报告清单文件名，或带 PASS 状态的精确 criterion/command id，
禁止仅凭模糊关键词审批。"""

_FENCE_FULL = re.compile(r"\A```(?:json)?\s*(\{.*\})\s*```\Z", re.DOTALL | re.IGNORECASE)


def _extract_json(text: str) -> Any:
    stripped = text.strip()
    match = _FENCE_FULL.fullmatch(stripped)
    payload_text = match.group(1) if match else stripped
    try:
        return json.loads(payload_text)
    except json.JSONDecodeError as exc:
        raise ReviewParseError(f"审查回复不是合法 JSON：{exc}") from exc


def parse_review_result(text: str) -> ReviewResult:
    payload = _extract_json(text)
    if not isinstance(payload, dict):
        raise ReviewParseError("审查结果必须是 JSON 对象")
    if isinstance(payload.get("review"), dict):
        payload = payload["review"]
    try:
        return ReviewResult.model_validate(payload)
    except ValidationError as exc:
        raise ReviewParseError(f"审查结果字段不合法：{exc}") from exc


def review_as_prompt(result: ReviewResult) -> str:
    return json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2)
