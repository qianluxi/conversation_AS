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


MIN_APPROVAL_CONFIDENCE = 0.8


class ReviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "revision_required", "blocked"]
    summary: str = Field(min_length=1)
    user_summary: str | None = None
    findings: list[Finding] = Field(default_factory=list)
    evidence: list[str]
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
  "confidence": 0.0
}}
规则：只有证据充分且确认满足要求时才允许 approved；approved 至少需要一条
evidence 且 confidence >= {MIN_APPROVAL_CONFIDENCE}；存在 high/critical finding
时不能 approved；revision_required 必须至少有一条 finding；无法完成审查或缺少
关键信息时用 blocked。不得输出未定义的字段。
JSON 字符串值内部的双引号必须转义为 \\" 或改用中文引号“”，禁止直接嵌套未转义的英文双引号。"""

_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_MAX_QUOTE_REPAIRS = 64
_MAX_REPAIR_CANDIDATES = 64


def _decode_repaired_json(candidate: str) -> Any | None:
    """解析候选文本，并逐个转义字符串值内未转义的英文双引号。"""
    repaired = candidate.lstrip()
    for _ in range(_MAX_QUOTE_REPAIRS):
        try:
            value, _end = json.JSONDecoder().raw_decode(repaired)
            return value
        except json.JSONDecodeError as exc:
            if not exc.msg.startswith("Expecting ',' delimiter"):
                return None
            cut = exc.pos - 1
            if cut < 0 or repaired[cut] != '"' or (cut > 0 and repaired[cut - 1] == "\\"):
                return None
            repaired = repaired[:cut] + "\\" + repaired[cut:]
    return None


def _extract_json(text: str) -> Any:
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    fenced = _FENCE.search(text)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _end = decoder.raw_decode(text[index:])
            return value
        except json.JSONDecodeError:
            continue

    candidates = [stripped]
    if fenced:
        candidates.append(fenced.group(1))
    candidates.extend(text[index:] for index, char in enumerate(text) if char == "{")
    for candidate in candidates[:_MAX_REPAIR_CANDIDATES]:
        value = _decode_repaired_json(candidate)
        if value is not None:
            return value
    raise ReviewParseError("审查回复中没有可解析的 JSON 对象")


def parse_review_result(text: str) -> ReviewResult:
    payload = _extract_json(text)
    if not isinstance(payload, dict):
        raise ReviewParseError("审查结果必须是 JSON 对象")
    if isinstance(payload.get("review"), dict):
        payload = payload["review"]
    try:
        return ReviewResult.model_validate(payload)
    except ValidationError as exc:
        raise ReviewParseError(f"审查结果字段不合法：{exc.errors()}") from exc


def review_as_prompt(result: ReviewResult) -> str:
    return json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2)
