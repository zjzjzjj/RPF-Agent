# -*- coding: utf-8 -*-
"""动态上下文预算（2026-11-30）：批预算/图片容量按冻结上下文反推。"""
from __future__ import annotations


def test_text_budget_scales_with_context(monkeypatch) -> None:
    from app.llm.request_sizing import text_budget_chars

    monkeypatch.setenv("BID_EVAL_LLM_CONTEXT_TOKENS", "65536")
    base = text_budget_chars(images=0)
    assert 4000 <= base <= 48000
    # 图越多正文预算越小
    assert text_budget_chars(images=4) < base
    # 未配置上下文 → 旧口径（不超过 64000）
    monkeypatch.delenv("BID_EVAL_LLM_CONTEXT_TOKENS", raising=False)
    assert text_budget_chars(images=0) >= 8000


def test_image_capacity_fits_eight_images_with_small_reserve(monkeypatch) -> None:
    from app.llm.request_sizing import image_capacity

    monkeypatch.setenv("BID_EVAL_LLM_CONTEXT_TOKENS", "65536")
    monkeypatch.setenv("BID_EVAL_VISION_IMAGE_CONTEXT_RESERVE", "4096")
    assert image_capacity(max_images=8) == 8
    # 正文占满后装不下图
    assert image_capacity(text_bytes=60000, max_images=8) == 0


def test_image_capacity_shrinks_with_large_reserve(monkeypatch) -> None:
    from app.llm.request_sizing import image_capacity

    monkeypatch.setenv("BID_EVAL_LLM_CONTEXT_TOKENS", "65536")
    monkeypatch.setenv("BID_EVAL_VISION_IMAGE_CONTEXT_RESERVE", "16384")
    # 旧预留 16384 时 8 图必超限 → 自动缩到容量内（不再必然 400）
    assert 1 <= image_capacity(max_images=8) <= 3
