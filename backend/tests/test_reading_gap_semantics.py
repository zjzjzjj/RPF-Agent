# -*- coding: utf-8 -*-
"""批次三 B-2/B-3/B-4：读取缺口的语义（2026-12-09）。

- B-2 直评覆盖守卫：未覆盖本格送审页时不得判「缺失」得 0
  （run3 派克 c23 0/4、航天 c23 0/6，合计 −10，占测试3 主观绝对误差约一半）。
- B-3 移除降档提示：「主观分按较低档给分」曾对该投标人全部主观格生效
  （run2 速腾 6 格合计 −5.09、西川 6 格 +0.46——方向与幅度不一，与单格证据无关）。
- B-4 读缺补注改格级：按本格送审页判，不再看整家页面列表（此前 86/93 格都带）。
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from app.engine import auto_review
from app.engine.auto_review import AutoReviewDecision, LLMError
from app.services import automatic_scoring_service as scoring

BACKEND = Path(__file__).resolve().parents[1]


def _page(no: int, *, readable: bool = True) -> dict:
    return {"document_id": 9, "page_no": no, "stored_path": "x.pdf", "sha256": "s",
            "text": "投标文件正文内容" * 20,
            "unreadable": None if readable else True,
            "requires_vision": None if readable else True}


RULE = {
    "code": "c23", "name": "故障响应流程、应急预案", "score_type": "subjective",
    "max_score": "6",
    "description": "投标人制定故障响应流程、应急预案情况。每缺少一项内容扣分。",
}


def _decision(**kw) -> AutoReviewDecision:
    base = dict(verdict="pass", reasoning="按送审内容给分", score=Decimal("3.00"),
                facts={}, evidence=[], sub_scores=[], missing_evidence=[],
                confidence=0.6, confirmed_absent=False)
    base.update(kw)
    return AutoReviewDecision(**base)


# ---- B-2 直评覆盖守卫 -------------------------------------------------------

def test_b2_direct_subjective_cannot_declare_absence_without_coverage():
    """未覆盖本格送审页时判「缺失」得 0 → 拒绝（与非直评分支一致）。"""
    pages = [_page(133, readable=False), _page(145)]
    decision = _decision(verdict="fail", score=Decimal("0"), confirmed_absent=True,
                         reasoning="未见故障响应流程")
    with pytest.raises(LLMError):
        auto_review.finish_decision(
            decision, {**RULE, "_subjective_direct": True}, pages,
            selected=pages, batches=[pages], full=False, use_vision=False)


def test_b2_absence_allowed_when_selected_pages_are_fully_covered():
    """本格送审页全部读到时，判缺失是合法结论。"""
    pages = [_page(145), _page(146)]
    decision = _decision(verdict="fail", score=Decimal("0"), confirmed_absent=True,
                         reasoning="送审页已完整查阅，未见该内容")
    out = auto_review.finish_decision(
        decision, {**RULE, "_subjective_direct": True}, pages,
        selected=pages, batches=[pages], full=True, use_vision=False)
    assert out.confirmed_absent is True


# ---- B-4 读缺补注格级 -------------------------------------------------------

def test_b4_gap_note_only_when_this_cells_own_pages_have_gaps():
    """本格送审页都读到 → 不加读缺注记（即使整家还有别的没读到）。"""
    selected = [_page(145), _page(146)]
    all_pages = selected + [_page(300, readable=False), _page(301, readable=False)]
    decision = _decision(reasoning="按送审内容给分")
    out = auto_review.finish_decision(
        decision, {**RULE, "_subjective_direct": True}, all_pages,
        selected=selected, batches=[selected], full=True, use_vision=False)
    assert "读取缺口" not in (out.reasoning or "")


def test_b4_gap_note_appears_when_this_cells_pages_have_gaps():
    selected = [_page(145), _page(146, readable=False)]
    decision = _decision(reasoning="按送审内容给分")
    out = auto_review.finish_decision(
        decision, {**RULE, "_subjective_direct": True}, selected,
        selected=selected, batches=[selected], full=False, use_vision=False)
    assert "本格送审页存在读取缺口" in (out.reasoning or ""), out.reasoning


# ---- B-3 移除降档提示 -------------------------------------------------------

def test_b3_downgrade_instruction_is_gone():
    source = (BACKEND / "app" / "engine" / "auto_review.py").read_text(encoding="utf-8")
    scoring_src = (BACKEND / "app" / "services" / "automatic_scoring_service.py").read_text(
        encoding="utf-8")
    for text in ("按较低档位给分", "主观分按较低档给分"):
        assert text not in source, f"auto_review 仍在降档：{text}"
        assert text not in scoring_src, f"automatic_scoring_service 仍在降档：{text}"


def test_b3_reading_caveat_never_downgrades_subjective():
    """读缺提示只限制「不得断定缺失」，不再要求主观分降档。"""
    import inspect

    src = inspect.getsource(scoring.execute_automatic_run) if hasattr(
        scoring, "execute_automatic_run") else ""
    assert "按较低档" not in src
