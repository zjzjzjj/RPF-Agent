from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from app.engine.auto_review import AutoReviewDecision, _validate_subjective_score
from app.llm.base import LLMError


ROOT = Path(__file__).resolve().parents[2]
INPUTS = Path(__file__).parent / "fixtures" / "test6_subjective_inputs.json"
MANUAL = Path(__file__).parent / "fixtures" / "test6_manual_scores.json"
DEFAULT_CALIBRATION = ROOT / "data" / "calibration" / "default.json"
RUN176 = Path(__file__).parent / "fixtures" / "test6_subjective_run176.json"


def _load_inputs() -> list[dict]:
    return json.loads(INPUTS.read_text(encoding="utf-8"))["cases"]


def _rule_for(case: dict) -> dict:
    sub_scores = case["sub_scores"]
    description = "；".join(
        f'{item["name"]}（0-{item["max"]}分）' for item in sub_scores
    )
    maximum = sum(Decimal(str(item["max"])) for item in sub_scores)
    return {
        "name": case["criterion"],
        "score_type": "subjective",
        "max_score": str(maximum),
        "description": description,
        "_subjective_direct": True,
    }


def _decision(items, evidence=None):
    return AutoReviewDecision(
        verdict="pass",
        reasoning="逐子项核验",
        score=None,
        evidence=evidence or [],
        sub_scores=items,
    )


RULE = {
    "name": "运维方案",
    "score_type": "subjective",
    "max_score": "6",
    "description": "服务目标（0-2分）；服务计划（0-2分）；巡检方案（0-2分）",
    "_subjective_direct": True,
}


def test_direct_subjective_requires_each_frozen_subitem_and_sums() -> None:
    decision = _decision([
        {"name": "服务目标", "score": "1.5"},
        {"name": "服务计划", "score": "1.0"},
        {"name": "巡检方案", "score": "2.0"},
    ])
    _validate_subjective_score(decision, RULE)
    assert decision.score == Decimal("4.5")
    assert decision.sub_score_calculation.startswith("1.5 + 1.0 + 2.0 = 4.5")


@pytest.mark.parametrize("items", [
    [{"name": "服务目标", "score": "1"}, {"name": "服务计划", "score": "1"}],
    [{"name": "服务目标", "score": "1"}, {"name": "服务计划", "score": "1"},
     {"name": "新增项", "score": "1"}],
])
def test_direct_subjective_rejects_missing_unknown_or_out_of_range_subitems(items) -> None:
    with pytest.raises(LLMError):
        _validate_subjective_score(_decision(items), RULE)


def test_direct_subjective_clamps_out_of_range_subitem_instead_of_failing() -> None:
    decision = _decision([
        {"name": "服务目标", "score": "3"}, {"name": "服务计划", "score": "1"},
        {"name": "巡检方案", "score": "1"},
    ])
    _validate_subjective_score(decision, RULE)
    assert decision.score == Decimal("4")


def test_direct_subjective_selects_evidence_for_every_subitem() -> None:
    from app.engine.auto_review import direct_subjective_pages

    pages = [
        {"document_id": 1, "page_no": 1, "text": "服务目标：明确量化目标和保障逻辑"},
        {"document_id": 1, "page_no": 2, "text": "服务计划：阶段划分、责任分工和进度管控"},
        {"document_id": 1, "page_no": 3, "text": "巡检方案：监控、巡检、事件分析和问题识别"},
        {"document_id": 1, "page_no": 4, "text": "无关的公司简介"},
    ]
    selected = direct_subjective_pages(RULE, pages)
    assert {(page["document_id"], page["page_no"]) for page in selected} >= {
        (1, 1), (1, 2), (1, 3),
    }


def test_subitem_sum_is_never_post_processed():
    """2026-12-09：主观分以冻结子项求和为准，不得再过任何评分后校准层。

    此处原有 5 项校准测试（含 test_test6_subitem_calibration_meets_manual_tolerance
    ——直接断言校准后与人工分的容差，属对答案拟合）。三层评分后校准
    （跨项目偏差 / 同项横向 / 通用特征 subjective_models）已于 2026-12-09
    全部移除，见 docs/执行方案-20261209-读取与口径.md。
    """
    from app.engine import auto_review

    for name in ("_calibrate_subjective_total", "_legacy_subjective_calibration",
                 "_subjective_calibration_features", "_model_maxima_match",
                 "_subjective_evidence_count"):
        assert not hasattr(auto_review, name), f"{name} 被重新引入"


def test_calibration_profile_exposes_no_fitted_models():
    """calibration_profile 只保留 scale_text（纯文字评分标尺），不带拟合模型。"""
    from app import config

    profile = config.calibration_profile()
    assert "subjective_models" not in profile, "拟合模型随主观分校准层一并移除"
    assert set(profile) <= {"version", "scale_text"}


# --- C1/C2（run261 测试5）：同名子项消歧 + 细则档位锚 -----------------------

def test_c1_checklist_same_prefix_items_disambiguated():
    """C1：同名开头子项（"系统维护服务方案，能结合…"×2）取前两分句消歧。

    run261 c19 实证：旧实现首分句重名判 None → 整项判读丢子项结构。"""
    from app.rules.check_infer import checklist_subitems

    desc = ("1.系统维护服务方案，能结合先进的运维管理理论与方法，方案有针对性(得2 分)；"
            "一般(得0.5-1.5 分)；没有(得0 分)。"
            "2.系统维护服务方案，能结合项目实际需求，精准体现业务特性(得2 分)；"
            "一般(得0.5-1.5 分)；没有(得0 分)。")
    items = checklist_subitems(desc)
    assert items is not None
    assert len(items) == 2
    assert items[0][0] != items[1][0]


def test_c2_tier_levels_from_rule_text():
    """C2：细则散文档位（"…（得2 分）；…（得0.5-1.5 分）；…（得0 分）"）生成档位锚。

    只读细则原文，无任何人工数值（no-fitting）。"""
    from app.engine.subjective import tier_levels_from_text

    desc = ("质量保障措施详细，人员按需精准配备（得2 分）；"
            "质量保障措施不清晰，培训没有针对性（得0.5-1.5 分）；"
            "无质量保障措施和运维人员培训计划（得0 分）。")
    levels = tier_levels_from_text(desc)
    assert len(levels) == 3
    assert Decimal(str(levels[0]["min"])) == Decimal("0")
    assert Decimal(str(levels[1]["min"])) == Decimal("0.5")
    assert Decimal(str(levels[1]["max"])) == Decimal("1.5")
    assert Decimal(str(levels[2]["min"])) == Decimal("2")
    # 单档或无括注分值 → 空
    assert tier_levels_from_text("无任何档位括注的描述") == []
    assert tier_levels_from_text("只有一档（得2 分）。") == []


def test_e3_bare_tier_clauses_build_levels():
    """E3：裸分句「…，得N 分」档位表（run262 c25 项目技术负责人实证）。

    只读细则原文；计数语（"每提供一个案例得1.5分"）不入表。"""
    from app.engine.subjective import tier_levels_from_text

    desc = ("项目技术负责人具有软考高级证书，且具备1 年及以上信息系统项目实施经验，得1 分；"
            "项目技术负责人具有软考高级证书，且具备3 年及以上信息系统项目实施经验，得2 分；"
            "项目技术负责人具有软考高级证书，且具备5 年及以上信息系统项目实施经验，得3 分。")
    levels = tier_levels_from_text(desc)
    assert [lv["min"] for lv in levels] == ["1", "2", "3"]
    assert "3 年及以上" in levels[1]["criteria"] or "3年及以上" in levels[1]["criteria"]
    # 计数语不入表（无逗号前置 + 每字护栏）
    assert tier_levels_from_text("每提供一个案例得1.5分，最高6分。") == []


def test_c2_effective_levels_prefers_frozen_then_text():
    from app.engine.subjective import effective_levels

    frozen = [{"label": "优", "min": 0, "max": 5, "criteria": "x"}]
    assert effective_levels({"levels": frozen, "description": "（得1 分）（得2 分）"}) == frozen
    derived = effective_levels({"description": "甲（得1 分）；乙（得2 分）。"})
    assert len(derived) == 2
