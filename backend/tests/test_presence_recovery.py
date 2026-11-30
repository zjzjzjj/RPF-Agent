# -*- coding: utf-8 -*-
"""absence 防线接入恢复链（2026-11-30）：presence_unverified 不再直接终态。"""
from __future__ import annotations


def test_page_refs_text_lists_document_pages() -> None:
    from app.services.automatic_scoring_service import _page_refs_text

    refs = [{"document_id": 66, "page_no": 179}, {"document_id": 66, "page_no": 180}]
    assert _page_refs_text(refs) == "文档66第179页、文档66第180页"
    many = [{"document_id": 1, "page_no": n} for n in range(1, 12)]
    text = _page_refs_text(many)
    assert "等 11 页" in text
    assert _page_refs_text([]) == "未定位到具体页"


def test_presence_outcome_unverified_biases_to_score() -> None:
    """非 material_review 路径保持 R3 偏向给分（既有语义不回归）。"""
    from types import SimpleNamespace

    from app.services.automatic_scoring_service import _presence_outcome

    result = SimpleNamespace(state="unverified", score=None, detail="窗口含未 OCR 扫描页",
                             windows=[], material_pages=[], years={})
    crit = {"name": "样品", "score_type": "count", "max_score": 4,
            "params": {"per_item": 2}}
    outcome = _presence_outcome(result, crit, [])
    assert outcome.score is not None and outcome.score > 0
    assert "按有利计入" in outcome.reasoning
