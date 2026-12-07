# -*- coding: utf-8 -*-
"""恢复链（2026-11-30）：视觉优先 → OCR 兜底 → 诚实终态；开关默认值。"""
from __future__ import annotations

from decimal import Decimal


def test_recovery_switches_default_on() -> None:
    from app import config

    assert config.recovery_visual_first_enabled()
    assert config.supplement_ocr_max_pages() == 40
    assert config.recovery_ocr_max_pages_per_bidder() == 80
    assert config.stop_cell_isolation_enabled()
    assert config.person_merge_enabled()
    assert config.source_rebind_enabled()
    assert config.person_table_rows_enabled()


def test_recovery_pending_outcome_is_not_terminal() -> None:
    from app.services.automatic_scoring_service import _material_review_pending

    crit = {"name": "项目团队", "score_type": "count", "max_score": 6}
    outcome = _material_review_pending(
        crit, [], "技术原因：关联材料存在未完成识别的整页扫描件（文档66第179页）",
        recovery_pending=True)
    assert outcome.basis == "fallback"
    fb = outcome.raw["fallback"]
    assert fb.get("terminal") is False
    assert "已转原页视觉核验/OCR 恢复" in outcome.reasoning
    assert "按已见材料与描述计 0 分" not in outcome.reasoning


def test_unverified_scan_pages_are_top_recovery_priority() -> None:
    from app.services.automatic_scoring_service import _material_recovery_pages

    pages = [
        {"document_id": 66, "page_no": 150, "text": "普通页" * 50, "source": "text"},
        {"document_id": 66, "page_no": 179, "text": "项目团队人员情况表", "source": "text"},
        {"document_id": 66, "page_no": 180, "text": "", "source": "text"},
    ]
    crit = {"name": "项目团队", "score_type": "count", "max_score": 6,
            "params": {"person_scope": "member"}}
    fallback = {"kind": "material_review_pending",
                "unverified_scan_pages": [{"document_id": 66, "page_no": 180}],
                "unreadable_pages": [{"document_id": 66, "page_no": 150}]}
    ranked = _material_recovery_pages(crit, pages, fallback, None)
    assert ranked and (ranked[0]["document_id"], ranked[0]["page_no"]) == (66, 180)


def test_cell_level_failure_classification() -> None:
    from app.errors import LLMNotConfigured
    from app.llm.base import LLMError
    from app.services.automatic_scoring_service import _cell_level_failure

    assert _cell_level_failure(LLMError("bounded recovery exhausted")) is True
    assert _cell_level_failure(LLMNotConfigured("未配置 LLM provider")) is False


def test_duplicate_person_merge_unions_fields() -> None:
    from app.services.automatic_scoring_service import _merge_person_attributes

    merged, audit = _merge_person_attributes([
        {"name": "张 三", "years": "10", "certs": ["电工证"], "evidence": [{"page_no": 1}]},
        {"name": "张三", "title": "高级工程师", "certs": ["高处作业"], "evidence": [{"page_no": 2}]},
    ])
    assert len(merged) == 1
    person = merged[0]
    assert person["years"] == "10"
    assert person["title"] == "高级工程师"
    assert set(person["certs"]) == {"电工证", "高处作业"}
    assert len(person["evidence"]) == 2
    assert audit["merged"] == 1


def test_personnel_pages_outrank_generic_pages_for_member_scope() -> None:
    """P1-5：人员格尾部排序——人员表/社保页先于产品介绍页（组内权重）。"""
    from app.services.automatic_scoring_service import _material_recovery_pages

    pages = [
        {"document_id": 1, "page_no": 10,
         "text": "产品介绍：我公司主营网络设备销售与系统集成服务。" * 20,
         "source": "text"},
        {"document_id": 1, "page_no": 20,
         "text": "社保缴费明细 张三 202401至202412 养老保险参保记录",
         "source": "text"},
        {"document_id": 1, "page_no": 30,
         "text": "项目团队人员情况表 姓名 张三 上岗证书 职称 高级工程师",
         "source": "text"},
    ]
    crit = {"name": "驻场运维人员", "score_type": "count", "max_score": 6,
            "description": "具有社保及类似项目经验",
            "params": {"person_scope": "member"}}
    ranked = _material_recovery_pages(crit, pages, {}, None)
    order = [(p["document_id"], p["page_no"]) for p in ranked]
    # 人员表(30) > 社保页(20) > 产品介绍页(10)
    assert order.index((1, 30)) < order.index((1, 20)) < order.index((1, 10)), order
