"""run222 回归（2026-12-01）：视觉/证据核验得出的否决项「存疑」是终态结论，不得被收尾覆盖。

事故：北京云锦「签章与盖单位公章要求」在 05:30:20 先正常落库为 verdict=concern（视觉核验，
304 页送审，理由完整），随后 closure 把它覆盖成「材料采集或自动评审已按当前材料形成最终结果」
的通过结论。根因：_valid_cell 对否决类只接受 lightweight/fallback/auto_finalized 下的 concern，
视觉/证据基础的存疑被判为未完成，于是收尾重写。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.automation_service import _valid_cell


def _veto_score(basis: str, machine_status: str = "concern"):
    """与 run222 原始落库形状一致：review_status=auto_confirmed、auto_finalized=False、
    visual 基础带页图观察（document_id/page_no/observation）。"""
    meta = {"state": "completed", "basis": basis, "attempts": 2, "auto_finalized": False,
            "coverage_complete": True,
            "reasoning": "视觉/模型线索存疑，不作为确定性否决点：综合送审材料核验。"}
    if basis == "visual":
        meta["visual_evidence"] = [{"document_id": 58, "page_no": 231,
                                    "observation": "乙方签署处盖有圆形红色印章"}]
    return SimpleNamespace(
        ai_raw_json={"auto_review": meta},
        ai_reasoning="视觉/模型线索存疑，不作为确定性否决点：综合送审材料核验。",
        review_status="auto_confirmed",
        machine_status=machine_status,
        final_score=None,
        warnings_json=[{"message": "存疑", "verdict_source": "visual"}],
    )


VETO = {"name": "签章与盖单位公章要求", "score_type": "veto", "max_score": None}
VERIFIED_QUOTE = SimpleNamespace(verified=True, document_id=58, page_no=231, quote="乙方签署处盖有印章")


def test_concern_from_visual_basis_is_settled():
    assert _valid_cell(_veto_score("visual"), VETO, []) is True


def test_concern_from_evidence_basis_is_settled():
    assert _valid_cell(_veto_score("evidence"), VETO, [VERIFIED_QUOTE]) is True


def test_concern_from_deterministic_basis_is_settled():
    """2026-12-10（测试7 run11 c8「公章、签字及授权委托书」实证）：确定性检查
    得出的存疑是终态结论（授权委托书未识别到日期→存疑转人工，用户拍板
    2026-12-09「判定格读不全改判存疑，不判通过」）——与视觉/证据同口径计完成。
    旧口径（deterministic 的 concern 永不计完成）让这类格收不了口、
    run 置 failed（「自动评审尚有 1 项未完成」）。"""
    assert _valid_cell(_veto_score("deterministic"), VETO, []) is True


def test_concern_without_reasoning_remains_unsettled():
    """防幻觉闸门不变：无任何 reasoning 的存疑仍不计完成（纯结论无据）。"""
    score = _veto_score("deterministic")
    score.ai_reasoning = None
    score.ai_raw_json["auto_review"]["reasoning"] = None
    assert _valid_cell(score, VETO, []) is False


@pytest.mark.parametrize("status", ["need_human", "conflict_flagged", "execution_failed"])
def test_human_or_failure_states_remain_unsettled_for_visual_basis(status):
    assert _valid_cell(_veto_score("visual", machine_status=status), VETO, []) is False


def test_fail_and_pass_verdicts_for_visual_basis_remain_settled():
    assert _valid_cell(_veto_score("visual", machine_status="pass"), VETO, []) is True
    assert _valid_cell(_veto_score("visual", machine_status="fail"), VETO, []) is True
