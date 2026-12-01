# -*- coding: utf-8 -*-
"""宽口径 R1-R4 不变量测试（2026-12-01 用户拍板）：必出分、禁人工、禁暂定。

不变量：
①终态构造器不产生 provisional/need_human；②理由含给分依据+材料完整度标注；
③无材料且无描述=终态 0（no_evidence）；④description_only 计入+标注；
⑤部分材料计入+缺项标注；⑥类型歧义偏向给分+裁量注记；
⑦管线故障出终态分、崩溃小计只入审计；⑧社保缺不再全员硬 0；
⑨细则「不提供不得分」明文条款按描述算已提供；⑩前端/模板禁词扫描
（白名单仅资格「建议否决（需人工确认）」）；⑪提示词宽口径段+版本 bump。
"""
from __future__ import annotations

import os
from decimal import Decimal

from app.engine.facts import BidFacts

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _count_crit(**kw) -> dict:
    base = {
        "name": "项目团队成员（除项目负责人外）有类似项目经验",
        "max_score": Decimal("6"),
        "required_artifacts": "合同复印件、发票复印件、验收材料",
        "params": {"field": "performance", "per_item": "1.5", "max_items": "4",
                   "person_scope": "member"},
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# ④⑤③⑨ 案例证据分级（score_count 宽口径闸门）
# ---------------------------------------------------------------------------
def test_description_only_case_scores_with_annotation() -> None:
    """④⑨：材料全 None 但有描述引文 → 全额计入，标注「仅见描述未见原件」。"""
    from app.engine.objective import score_count

    crit = _count_crit(verified_cases=[
        {"name": "国网陕西渭南供电公司2024年信息系统运维服务项目", "role": "member",
         "contract": None, "invoice": None, "acceptance": None,
         "quote": "项目名称：国网陕西渭南供电公司2024年信息系统运维服务项目",
         "sanitized": "ok"},
    ])
    result = score_count(crit, crit["params"], BidFacts(text=""))
    assert result.score == Decimal("1.50")
    case = crit["verified_cases"][0]
    assert case["evidence_level"] == "description_only"
    assert "仅见描述未见原件" in case["material_note"]


def test_partial_material_scores_and_notes_missing() -> None:
    """⑤：合同 True、发票/验收 False → 全额计入，缺项进标注不剔除。"""
    from app.engine.objective import score_count

    crit = _count_crit(
        params={"field": "performance", "per_item": "1.5", "max_items": "4"},
        verified_cases=[
            {"name": "A 运维项目",
             "contract": True, "invoice": False, "acceptance": False,
             "quote": "2023年6月签订合同，金额80万元", "sanitized": "ok"},
        ])
    result = score_count(crit, crit["params"], BidFacts(text=""))
    assert result.score == Decimal("1.50")
    case = crit["verified_cases"][0]
    assert case["evidence_level"] == "partial_material"
    assert "部分材料" in case["material_note"]


def test_full_material_note() -> None:
    """⑤：三件套全 True → 标注「证明材料齐全」。"""
    from app.engine.objective import score_count

    crit = _count_crit(
        params={"field": "performance", "per_item": "1.5", "max_items": "4"},
        verified_cases=[
            {"name": "A 运维项目",
             "contract": True, "invoice": True, "acceptance": True,
             "quote": "2023年6月签订合同，金额80万元", "sanitized": "ok"},
        ])
    result = score_count(crit, crit["params"], BidFacts(text=""))
    assert result.score == Decimal("1.50")
    case = crit["verified_cases"][0]
    assert case["evidence_level"] == "full_material"
    assert "证明材料齐全" in case["material_note"]


def test_no_material_no_description_is_terminal_zero() -> None:
    """③：无材料 True 且无描述证据 → 不计入，终态 0 + zero_reason=no_evidence。"""
    from app.engine.objective import score_count

    crit = _count_crit(verified_cases=[
        {"name": "A", "role": "member",
         "contract": False, "invoice": False, "acceptance": False,
         "quote": "", "sanitized": "quote_too_short"},
    ])
    result = score_count(crit, crit["params"], BidFacts(text=""))
    assert result.score == Decimal("0")
    assert result.zero_reason == "no_evidence"
    assert crit["verified_cases"][0]["evidence_level"] == "none"
    assert crit["verified_cases"][0]["material_note"] == "未见相关材料与描述"


def test_hard_clause_description_counts_as_provided() -> None:
    """⑨：细则明文「未提供的不得分」——描述算已提供，照常计入（宽口径）。"""
    from app.engine.objective import score_count

    crit = _count_crit(
        required_artifacts="合同复印件、发票复印件、验收材料，以上资料未提供的不得分",
        verified_cases=[
            {"name": "A 运维项目", "role": "member",
             "contract": None, "invoice": None, "acceptance": None,
             "quote": "类似项目一览表：A 运维项目，2023 年，80 万元", "sanitized": "ok"},
        ])
    result = score_count(crit, crit["params"], BidFacts(text=""))
    assert result.score == Decimal("1.50")


def test_cheat_quote_has_no_description_evidence() -> None:
    """反作弊红线保留：requirement_shadow 无描述证据 → 落 none 不计。"""
    from app.engine.objective import score_count

    crit = _count_crit(verified_cases=[
        {"name": "A", "role": "member",
         "contract": None, "invoice": None, "acceptance": None,
         "quote": "须提供合同复印件、发票复印件、验收材料", "sanitized": "requirement_shadow"},
    ])
    result = score_count(crit, crit["params"], BidFacts(text=""))
    assert result.score == Decimal("0")
    assert crit["verified_cases"][0]["evidence_level"] == "none"


# ---------------------------------------------------------------------------
# ⑥ 类型歧义偏向给分
# ---------------------------------------------------------------------------
def test_type_ambiguity_biases_score_with_discretion_note() -> None:
    """⑥：type_eligible=None（无法确认）→ 计入 + 裁量注记，不再 raise/剔除。"""
    from app.engine.objective import score_count

    crit = _count_crit(
        name="项目负责人具有类似系统运维项目经验",
        max_score=Decimal("4"),
        required_artifacts="合同复印件",
        params={"field": "performance", "per_item": "2", "max_items": "2",
                "person_scope": "leader"},
        verified_facts={},
        verified_cases=[
            {"name": "某某平台运维项目", "role": "leader", "type_eligible": None,
             "contract": True,
             "quote": "项目名称：某某平台运维项目", "sanitized": "ok"},
        ])
    result = score_count(crit, crit["params"], BidFacts(text=""))
    assert result.score == Decimal("2")
    case = crit["verified_cases"][0]
    assert "按类似运维项目计入" in str(case.get("discretion_note") or "")


# ---------------------------------------------------------------------------
# ①②③ 终态出分构造器（原「材料核验挂起」收口）
# ---------------------------------------------------------------------------
def test_terminal_constructor_zero_without_subtotal() -> None:
    """①②③：无小计的计分格 → 终态 0、auto_finalized、无 provisional、理由注明。"""
    from app.services.automatic_scoring_service import _material_review_pending

    crit = {"name": "项目负责人", "score_type": "count", "max_score": 4,
            "description": "提供类似运维案例"}
    outcome = _material_review_pending(crit, [], "未能定位案例证明材料原页",
                                       missing=["合同金额"])
    assert outcome.score == Decimal("0")
    assert outcome.verdict == "fail"
    raw = outcome.raw
    assert raw.get("auto_finalized") is True
    assert not raw.get("provisional")
    assert not raw.get("resumable")
    fb = raw["fallback"]
    assert fb.get("terminal") is True
    assert "合同金额" in fb["required_materials"]
    assert "按已见材料与描述计 0 分" in outcome.reasoning
    assert "暂定" not in outcome.reasoning and "待人工" not in outcome.reasoning


def test_terminal_constructor_with_subtotal_scores_it() -> None:
    """①：有确定性小计 → 终态计该分（pass）。"""
    from app.services.automatic_scoring_service import _material_review_pending

    crit = {"name": "项目负责人", "score_type": "count", "max_score": 4}
    outcome = _material_review_pending(crit, [], "部分材料已核验", subtotal=Decimal("2.5"))
    assert outcome.score == Decimal("2.5")
    assert outcome.verdict == "pass"
    assert outcome.raw.get("auto_finalized") is True
    assert "按已见材料与描述计 2.5 分" in outcome.reasoning


def test_value_extraction_unresolved_is_terminal_zero() -> None:
    """③：承诺值抽取未果 → 终态 0「未见相关承诺描述」。"""
    from app.services.automatic_scoring_service import (
        _value_extraction_unresolved_outcome,
    )

    crit = {"name": "响应时间承诺", "score_type": "subjective", "max_score": 2}
    outcome = _value_extraction_unresolved_outcome(crit, [], "残差抽取未果")
    assert outcome.score == Decimal("0")
    assert outcome.verdict == "fail"
    assert "未见相关承诺描述" in outcome.reasoning
    assert outcome.raw.get("auto_finalized") is True


# ---------------------------------------------------------------------------
# ⑥ 材料存在性 unverified → 偏向给分
# ---------------------------------------------------------------------------
def test_presence_unverified_biases_to_score() -> None:
    """⑥：存在性未能机器确认 → 按有利计入 + 裁量注记（不再挂暂定）。"""
    from types import SimpleNamespace

    from app.services.automatic_scoring_service import _presence_outcome

    result = SimpleNamespace(state="unverified", score=None, detail="窗口含未 OCR 扫描页",
                             windows=[], material_pages=[], years={})
    crit = {"name": "样品", "score_type": "count", "max_score": 4,
            "params": {"per_item": 2}}
    outcome = _presence_outcome(result, crit, [])
    assert outcome.score == Decimal("2")
    assert outcome.verdict == "pass"
    assert "按有利计入" in outcome.reasoning
    assert "按有利计入" in str(outcome.raw.get("discretion_note") or "")


# ---------------------------------------------------------------------------
# ⑧ 社保缺不再全员硬 0
# ---------------------------------------------------------------------------
def test_social_security_absent_no_longer_hard_zero() -> None:
    """⑧：全文无社保材料 → social_security=None（标注），不再全员 False。"""
    from app.services.scoring_service import _overlay_social_security

    cases = [{"name": "A", "person_name": "张三", "social_security": None}]
    _overlay_social_security(cases, [(1, "项目团队表：张三 运维工程师", "text")])
    assert cases[0]["social_security"] is None


# ---------------------------------------------------------------------------
# ⑪ 提示词宽口径段 + 版本 bump
# ---------------------------------------------------------------------------
def test_prompt_wide_clause_and_version_bump() -> None:
    from app import config
    from app.rules import prompts

    assert "宽口径计分（2026-12-01）" in prompts.MATERIAL_COUNT_SYSTEM_PROMPT
    assert "描述即算已提供" in prompts.MATERIAL_COUNT_SYSTEM_PROMPT
    assert "不确定时偏向给分" in prompts.MATERIAL_COUNT_SYSTEM_PROMPT
    assert "简历自述不计分" not in prompts.MATERIAL_COUNT_SYSTEM_PROMPT
    assert config.llm_prompt_version() >= "2026-12-01"


# ---------------------------------------------------------------------------
# ⑦ 配置开关退役
# ---------------------------------------------------------------------------
def test_provisional_switches_removed() -> None:
    """⑦：暂定/续核/严口径开关函数已删除，不留回滚分支。"""
    from app import config

    for name in ("case_unverified_count_enabled", "technical_provisional_enabled",
                 "technical_auto_retry_enabled", "technical_auto_retry_limit"):
        assert not hasattr(config, name), f"{name} 应已退役"


# ---------------------------------------------------------------------------
# 对外文案终态化
# ---------------------------------------------------------------------------
def test_public_output_terminal_wording() -> None:
    """历史「暂定/待人工/续核」文案对外转终态；资格「建议否决（需人工确认）」保留。"""
    from app.services.public_output import sanitize_public_text

    out = sanitize_public_text("自动核验未形成可核验终态，暂定 0 分（待人工确认，续核后可重算）")
    assert "暂定" not in out and "待人工确认" not in out and "续核" not in out
    keep = sanitize_public_text("资格审核：存疑（建议否决（需人工确认））")
    assert "建议否决（需人工确认）" in keep


# ---------------------------------------------------------------------------
# ⑩ 禁词扫描（前端 + 报告模板）；白名单仅资格「建议否决（需人工确认）」
# ---------------------------------------------------------------------------
BANNED_STRINGS = ("暂定", "待人工确认", "续核后可重算", "继续核验材料", "未定分",
                  "技术未完成", "本项未经完整核验")  # 2026-12-01：用户明确禁止的文案


def test_banned_ui_strings() -> None:
    hits: list[str] = []
    for root, exts, skip_comments in (
        (os.path.join(_REPO_ROOT, "frontend", "src"), (".ts", ".tsx"), True),
        (os.path.join(_REPO_ROOT, "backend", "app", "report", "templates"), (".j2",), False),
    ):
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in ("node_modules", "dist", ".git")]
            for fn in files:
                if not any(fn.endswith(e) for e in exts):
                    continue
                path = os.path.join(dirpath, fn)
                with open(path, encoding="utf-8", errors="replace") as fh:
                    for lineno, line in enumerate(fh, 1):
                        stripped = line.strip()
                        if skip_comments and (
                            stripped.startswith("//") or stripped.startswith("*")
                            or stripped.startswith("/*")
                        ):
                            continue
                        for banned in BANNED_STRINGS:
                            if banned in line:
                                hits.append(f"{path}:{lineno}: {banned}")
    assert not hits, "禁词残留（前端/模板不得出现暂定/待人工/续核类措辞）：\n" + "\n".join(hits[:20])
