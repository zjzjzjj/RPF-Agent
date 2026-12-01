"""run221 修复回归（2026-12-01）：准入估算、视觉候选页覆盖、结构化补评页号、451 脱敏摘要。

所有用例离线运行（不调用真实模型）。
"""
from __future__ import annotations

import pytest

from app.engine import auto_review as review
from app.llm import openai_compat
from app.llm.base import LLMError
from app.llm.request_sizing import (
    ReviewContextExceeded,
    assert_request_fits,
    estimate_text_tokens,
    request_usage,
)
from app.services import automatic_scoring_service as scoring
from app.services.execution_version import bind_run_execution


def _manifest(context_tokens: int = 65536, output: int = 8192) -> dict:
    return {"executor_version": 2, "scoring_config": {
        "llm_context_tokens": context_tokens, "llm_default_max_tokens": output}}


# ---- 1. 校准准入：中文直评请求能放行，超限仍被拒 ----

def test_calibrated_admission_accepts_24k_chinese_direct_payload():
    user = "投标文件正文。" * 4000  # 24k 个中文字符，旧字节口径会被误判为超限
    with bind_run_execution(_manifest()):
        usage = assert_request_fits("评审提示词", user, [])
    assert usage["text_token_estimate"] + usage["output_tokens"] + 1024 <= 65536
    assert usage["text_token_upper_bound"] > 65536  # 字节口径仅作审计对照


def test_calibrated_admission_still_rejects_genuine_overflow():
    user = "投标文件正文。" * 9000  # 约 54k 中文字符，校准估算超出 65536 上下文
    with bind_run_execution(_manifest()):
        with pytest.raises(ReviewContextExceeded):
            assert_request_fits("评审提示词", user, [])


def test_estimate_is_conservative_against_calibration_points():
    # 校准基准：1.3·CJK + 0.7·ASCII + 6000 ≥ 实测 0.745·CJK + 0.641·ASCII + 3946（余量为正）
    cjk, ascii_count = 10000, 3000
    text = "汉" * cjk + "a" * ascii_count
    actual_fit = 0.745 * cjk + 0.641 * ascii_count + 3946
    assert estimate_text_tokens(text) > actual_fit


# ---- 2. 视觉候选页：覆盖只针对候选盖章页 ----

def test_visual_candidate_requires_seal_term_and_form_term():
    assert review.is_visual_candidate_page({"text": "法定代表人授权书，加盖公章"})
    assert not review.is_visual_candidate_page({"text": "服务方案正文，未提及盖章"})
    assert not review.is_visual_candidate_page({"text": "投标函，正文如下，无需核验"})


def _page(number: int, text: str, **extra) -> dict:
    return {"document_id": 9, "page_no": number, "stored_path": "synthetic.pdf",
            "sha256": "b" * 64, "page_count": 60, "text": text, "source": "text",
            "has_text_layer": True, **extra}


@pytest.mark.parametrize(("texts", "expected_candidates"), [
    # 严格候选存在：只取盖章词 + 文件名词同时出现的页（第 1、3 页含文件名词与盖章词；第 2 页两者皆无）
    (["授权书，加盖公章", "服务方案正文", "投标函无盖章"], [1, 3]),
    # 无严格候选：退到任意含盖章词的页（不把无关页全部送渲染）
    (["服务方案正文，需加盖公章", "运维说明", "无关页面"], [1]),
    # 连盖章词都没有：才退回全部非空白页（旧口径兜底）
    (["服务方案正文", "运维说明", "无关页面"], [1, 2, 3]),
])
def test_visual_candidate_tiers_fall_back_strictly(monkeypatch, texts, expected_candidates):
    pages = [_page(n, t) for n, t in enumerate(texts, 1)]
    monkeypatch.setattr("app.evidence.renderer.render_page_png",
                        lambda *args, **kwargs: type("Img", (), {"read_bytes": lambda self: b"png"})())
    result = scoring._supplement_pages({}, pages, visual=True, exhaustive=True)
    marked = [p["page_no"] for p in result if p.get("visual_candidate")]
    assert marked == expected_candidates


def test_visual_exhaustive_renders_candidate_pages_in_capped_rounds(monkeypatch):
    monkeypatch.setenv("BID_EVAL_VISUAL_COVERAGE_MAX_PAGES", "48")
    pages = [_page(n, "投标函，加盖投标人公章。") for n in range(1, 61)]
    rendered = []

    class Image:
        def read_bytes(self):
            return b"synthetic rendered page"

    def render(sha256, path, page_no, **kwargs):
        rendered.append(page_no)
        return Image()

    monkeypatch.setattr("app.evidence.renderer.render_page_png", render)
    first = scoring._supplement_pages({}, pages, visual=True, exhaustive=True)
    assert len(rendered) == 48
    assert all(p.get("visual_candidate") for p in first)
    # 第二轮只补渲染未覆盖的候选页，已渲染页不重复渲染
    rendered.clear()
    second = scoring._supplement_pages({}, first, visual=True, exhaustive=True)
    assert len(rendered) == 12 and not set(rendered) & {p["page_no"] for p in first if p.get("image_url")}
    assert sum(1 for p in second if p.get("image_url")) == 60


def test_coverage_is_judged_over_candidate_pages_only():
    """绝对缺失结论：只要候选盖章页未全部渲染，即交补评轮（读取类标记 + 结构化页号）。"""
    candidate_unrendered = {**_page(2, "授权书，公章"), "visual_candidate": True}
    candidate_rendered = {**_page(1, "授权书，公章"), "visual_candidate": True,
                          "image_url": "data:image/png;base64,AAAA"}
    plain = _page(3, "服务方案正文")  # 非候选页：不参与覆盖判定
    result = review.AutoReviewDecision(verdict="fail", reasoning="未见盖章", confirmed_absent=True)
    with pytest.raises(LLMError) as raised:
        review.finish_decision(result, {"name": "签章与授权委托", "score_type": "veto",
                                        "description": "须加盖公章"},
                               [candidate_rendered, candidate_unrendered, plain],
                               selected=[candidate_rendered, candidate_unrendered, plain],
                               batches=[[candidate_rendered, candidate_unrendered, plain]],
                               full=True, use_vision=True)
    assert raised.value.reading_incomplete is True
    assert raised.value.visual_page_keys == [(9, 2)]


def test_structured_visual_page_keys_drive_next_round_without_regex():
    previous = {"error": "无关文案，没有页码", "visual_page_keys": [[9, 4], [9, 5]]}
    pages = [_page(n, "x") for n in range(1, 7)]
    flagged, keys = scoring._requested_visual_pages(previous, pages)
    assert flagged is True and keys == {(9, 4), (9, 5)}


# ---- 3. 451 诊断摘要：只进内部审计，必须脱敏并截断 ----

def test_provider_detail_is_redacted_and_truncated():
    exc = Exception("Error code: 451 - 身份证 110101199001010001 电话 13800138000 " + "A" * 80 + "尾" * 400)
    detail = openai_compat._sanitized_provider_detail(exc)
    assert "110101199001010001" not in detail and "13800138000" not in detail
    assert "A" * 40 not in detail
    assert len(detail) <= 300
