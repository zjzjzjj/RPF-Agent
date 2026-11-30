# -*- coding: utf-8 -*-
"""负责人情况表宽松口径的 prompt 契约（2026-11-02 → 2026-12-01 宽口径）。

锁 LEADER_TABLE_PROOF_CLAUSE 与主 prompt 的边界：④形态（正式情况表）
被认作 true；宽口径后主 prompt 不再有「简历自述不计分」硬条款——纯简历形态
仍判 wp=false 但只作完整度标注（不阻计分），简历/人员表的项目经历行算案例
描述照常计入。两边关键词都锁，防误删/误松。
"""
from __future__ import annotations

from app.rules import prompts


def test_clause_has_leader_table_true_form() -> None:
    """CLAUSE 含第④形态：项目负责人情况表 + 正式表格 + 所有 leader 案例 true。"""
    c = prompts.LEADER_TABLE_PROOF_CLAUSE
    assert "项目负责人情况表" in c
    assert "正式表格" in c
    assert "所有" in c and "true" in c


def test_clause_boundary_not_resume() -> None:
    """CLAUSE 与负面条款划界：负责人情况表不是简历自述；纯简历仍按原条款 false。"""
    c = prompts.LEADER_TABLE_PROOF_CLAUSE
    assert "不是简历自述" in c
    assert "纯简历表" in c  # 负面条款边界保留


def test_main_prompt_keeps_resume_boundary_wide_caliber() -> None:
    """主 prompt 的简历边界按宽口径（2026-12-01 R1）重写但未丢边界：
    纯简历形态仍判 wp=false（仅标注不阻计分）；简历/人员表项目经历行算
    案例描述照常计入并标「仅见描述未见原件」；岗位职责自述仍不算案例。"""
    p = prompts.MATERIAL_COUNT_SYSTEM_PROMPT
    assert "wp=false" in p
    assert "不阻计分" in p
    assert "项目经历行算案例描述" in p
    assert "仅见描述未见原件" in p
    assert "岗位职责自述不是案例" in p
    assert "简历自述不计分" not in p, "旧硬负面条款已按 R1 退役（宽口径不得复活）"


def test_clause_not_in_main_prompt_by_default() -> None:
    """CLAUSE 是独立常量，不默认并入主 prompt（拼接由 scoring_service 按开关控制）。"""
    assert "项目负责人情况表" not in prompts.MATERIAL_COUNT_SYSTEM_PROMPT
