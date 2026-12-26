from __future__ import annotations

import pytest

from agentorchestrator.review import ReviewParseError, parse_review_result


def test_parse_plain_json() -> None:
    result = parse_review_result(
        '{"decision": "approved", "summary": "ok", "findings": [], '
        '"evidence": ["pytest"], "confidence": 0.9}'
    )
    assert result.approved
    assert result.confidence == 0.9


def test_parse_fenced_json() -> None:
    text = """```
{"decision": "revision_required", "summary": "缺少测试",
 "findings": [{"severity": "high", "file": "a.py", "problem": "未覆盖异常分支",
               "suggested_action": "补充测试"}],
 "evidence": ["pytest -q"], "confidence": 0.8}
```"""
    result = parse_review_result(text)
    assert result.decision == "revision_required"
    assert result.findings[0].severity.value == "high"


def test_prose_before_fenced_json_is_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '审查如下：\n```json\n{"decision":"blocked","summary":"缺少信息",'
            '"evidence":[],"confidence":0.3}\n```'
        )


def test_multiple_objects_in_text_are_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '说明 {"decision":"blocked","summary":"x","evidence":[],"confidence":0.3} 结束'
        )


def test_approval_word_in_negation_is_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result("我不认为当前修改已经达到 APPROVED 的标准。")


def test_invalid_decision_is_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result('{"decision": "looks_good", "summary": "x"}')


def test_confidence_out_of_range_is_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result('{"decision": "approved", "confidence": 1.7}')


def test_wrapped_review_object_is_accepted() -> None:
    result = parse_review_result(
        '{"review": {"decision": "blocked", "summary": "信息不足",'
        ' "evidence": [], "confidence": 0.4}}'
    )
    assert result.decision == "blocked"


def test_approved_requires_evidence() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '{"decision": "approved", "summary": "ok", "evidence": [], "confidence": 0.95}'
        )


def test_approved_requires_confidence_threshold() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '{"decision": "approved", "summary": "ok",'
            ' "evidence": ["pytest"], "confidence": 0.5}'
        )


def test_unknown_field_is_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '{"decision": "blocked", "summary": "x", "evidence": [],'
            ' "confidence": 0.4, "extra": 1}'
        )


def test_minimal_approved_is_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result('{"decision": "approved"}')


def test_revision_required_needs_findings() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '{"decision": "revision_required", "summary": "有问题",'
            ' "evidence": [], "confidence": 0.7}'
        )


def test_approved_with_high_severity_finding_is_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '{"decision": "approved", "summary": "x", "evidence": ["e"],'
            ' "confidence": 0.95, "findings": ['
            '{"severity": "high", "problem": "严重问题"}]}'
        )


def test_unescaped_quotes_in_summary_are_rejected_not_repaired() -> None:
    text = (
        '{"decision":"approved","summary":"验证通过，满足用户"改到位"目标。",'
        '"user_summary":"原实现导致"左右板尾交替"并未生效。",'
        '"findings":[],"evidence":["npm test 75/75"],"confidence":0.82}'
    )
    with pytest.raises(ReviewParseError):
        parse_review_result(text)


def test_unescaped_quotes_in_nested_finding_are_rejected() -> None:
    text = (
        '{"decision":"revision_required","summary":"仍有残留",'
        '"findings":[{"severity":"medium","problem":"缺少"边界值"测试"}],'
        '"evidence":["tests 75/75"],"confidence":0.8}'
    )
    with pytest.raises(ReviewParseError):
        parse_review_result(text)


def test_structured_citations_are_optional_and_validated() -> None:
    result = parse_review_result(
        '{"decision":"approved","summary":"ok","findings":[],'
        '"evidence":["capture 通过"],"citations":['
        '{"type":"criterion","id":"visual_quality","passed":true},'
        '{"type":"artifact","path":"C:/eval/shot.png","sha256_prefix":"abcdef123456"}],'
        '"confidence":0.9}'
    )
    assert result.approved
    assert [item.type for item in result.citations] == ["criterion", "artifact"]
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '{"decision":"approved","summary":"ok","findings":[],'
            '"evidence":["x"],"citations":[{"type":"artifact"}],"confidence":0.9}'
        )


def test_structurally_broken_json_is_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '{"decision":"approved" "summary":"ok","evidence":["e"],"confidence":0.9}'
        )


def test_unrepaired_quotes_with_empty_evidence_still_rejected() -> None:
    with pytest.raises(ReviewParseError):
        parse_review_result(
            '{"decision":"approved","summary":"满足"要求"","evidence":[],"confidence":0.9}'
        )
