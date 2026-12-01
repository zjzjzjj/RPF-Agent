"""技术未完成 ≠ 材料缺口描述兜底：对外标签与口径必须分开（2026-11-30，测试5 run221 实证）。

run 221 的 8 格全部是系统原因未走完核验（模型输出不完整 / 执行中断 / 上下文超限 /
服务商拒绝），却沿用 material_review_pending 形状，被展示为「材料完整度与描述兜底
（终态已定分）」且没有任何材料缺口条目。两类都是终态已定分，但含义不同，必须分开。
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from app.api.scores import _public_technical_warnings
from app.services.automation_service import (
    TECHNICAL_REASON_CODES,
    public_auto_review,
    technical_fallback,
    technical_public_message,
)
from app.services.report_service import _fallback_row


def _technical_fallback(score_type: str, reason_code: str = "model_output_incomplete",
                        value: str | None = None) -> dict:
    """与 automatic_scoring_service._persist_cell 技术失败分支的落库形状一致。"""
    return {
        "kind": "material_review_pending",
        "reason_code": reason_code,
        "value": value,
        "value_role": "verified_subtotal",
        "value_source": "unverified",
        "basis": "machine_fallback",
        "reason": "自动评审已按当前材料形成最终结果",
        "score_type": score_type,
        "technical_error": True,
        "error_code": "LLMError",
        "required_materials": [],
        "technical_note": "模型输出不完整（重新核验未通过）",
        "candidate_pages": [],
        "terminal": True,
    }


def _material_fallback(score_type: str = "subjective", value: str = "2") -> dict:
    """与 automatic_scoring_service._material_review_pending 的材料缺口形状一致（无 reason_code）。"""
    return {
        "kind": "material_review_pending",
        "basis": "machine_fallback",
        "value": value,
        "reason": "验收报告未见原页",
        "score_type": score_type,
        "required_materials": ["验收报告"],
        "candidate_pages": [{"document_id": 1, "page_no": 3}],
        "unverified_records": [],
        "terminal": True,
    }


def _score(fallback: dict, *, final: Decimal | None = None, machine_status: str = "pass"):
    return SimpleNamespace(
        ai_raw_json={"auto_review": {
            "state": "completed", "basis": "fallback", "fallback": fallback,
            "auto_finalized": True, "coverage_complete": False,
            # 历史落库的计分复算仍是材料口径（旧措辞），对外必须被改写
            "calculation": "自动核验受限（自动评审已按当前材料形成最终结果），按已见材料与描述计 0 分",
        }},
        ai_reasoning="自动评审已按当前材料形成最终结果",
        final_score=final,
        machine_status=machine_status,
        warnings_json=None,
    )


def test_technical_failure_is_marked_technical_not_material_gap():
    score = _score(_technical_fallback("veto"))
    assert technical_fallback(score) is True
    out = public_auto_review(score)
    pending = out["material_review_pending"]
    assert pending["technical"] is True
    assert pending["technical_note"] == "模型输出不完整（重新核验未通过）"
    # 技术格的任何对外文本都不得再以「材料完整度」口径描述
    assert "材料完整度" not in str(out) and "按已见材料与描述计" not in str(out)


def test_technical_scoring_cell_calculation_is_rewritten_for_public_output():
    score = _score(_technical_fallback("subjective", reason_code="execution_incomplete"),
                   final=Decimal("0"))
    meta = public_auto_review(score)
    assert meta["material_review_pending"]["technical"] is True
    assert meta["calculation"] == "自动核验执行中断，未走完全部核验步骤；按当前材料计 0 分"


def test_material_gap_fallback_stays_material_wording():
    score = _score(_material_fallback("subjective", "2"), final=Decimal("2"))
    assert technical_fallback(score) is False
    pending = public_auto_review(score)["material_review_pending"]
    assert pending["technical"] is False
    assert "technical_note" not in pending
    assert pending["required_materials"] == ["验收报告"]


def test_presence_unverified_with_technical_error_flag_is_still_material():
    """presence/value 类兜底虽带 technical_error=True，但属于材料缺口，不是系统原因。"""
    fallback = _material_fallback("count", "3")
    fallback.update(reason_code="presence_unverified", technical_error=True)
    score = _score(fallback, final=Decimal("3"))
    assert technical_fallback(score) is False
    assert public_auto_review(score)["material_review_pending"]["technical"] is False


def test_technical_reason_codes_are_the_four_system_failures():
    assert TECHNICAL_REASON_CODES == {
        "evidence_binding", "reading_incomplete", "model_output_incomplete", "execution_incomplete",
    }


def test_public_message_uses_amount_for_scoring_and_pass_wording_for_judgement():
    scoring = _technical_fallback("subjective", value="4")
    judgement = _technical_fallback("match")
    assert technical_public_message(scoring) == "模型输出不完整（重新核验未通过）；按当前材料计 4 分"
    assert technical_public_message(judgement) == (
        "模型输出不完整（重新核验未通过）；未见确定性否决依据，按通过计入"
    )


def test_workbench_warnings_of_technical_cell_are_rewritten_without_touching_db_row():
    fallback = _technical_fallback("subjective", value="0")
    score = _score(fallback, final=Decimal("0"))
    stored = [{"message": "自动评审已按当前材料形成最终结果（自动核验受限（…），按已见材料与描述计 0 分）",
               "fallback_score": fallback, "technical_error": True}]
    out = _public_technical_warnings(score, stored)
    assert out[0]["message"] == technical_public_message(fallback)
    assert "按已见材料与描述计" not in out[0]["message"]
    assert stored[0]["message"].startswith("自动评审已按当前材料形成最终结果")  # 原列表未被改写


def test_report_fallback_row_lists_technical_cell_as_its_own_kind():
    fallback = _technical_fallback("match")
    score = SimpleNamespace(warnings_json=[{"message": "旧", "fallback_score": fallback}], final_score=None)
    crit = SimpleNamespace(code="C1", name="驻厂负责人")
    bidder = SimpleNamespace(name="北京云锦", id=44)
    row = _fallback_row(score, crit, bidder)
    assert row["kind"] == "technical_incomplete"
    assert row["kind_label"] == "技术未完成"
    assert row["machine_message"] == technical_public_message(fallback)


def test_report_fallback_row_keeps_material_gap_kind_unchanged():
    fallback = _material_fallback("subjective", "2")
    score = SimpleNamespace(warnings_json=[{"message": "x", "fallback_score": fallback}],
                            final_score=Decimal("2"))
    row = _fallback_row(score, SimpleNamespace(code="C2", name="方案"), SimpleNamespace(name="B", id=1))
    assert row["kind"] == "material_review_pending"
    assert row["kind_label"] is None
