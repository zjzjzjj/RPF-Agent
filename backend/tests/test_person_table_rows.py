# -*- coding: utf-8 -*-
"""人员表「项目经历」行级案例（2026-11-30）：表头放宽 + 行拆分 + 计分。"""
from __future__ import annotations

from decimal import Decimal

from app.engine.facts import BidFacts
from app.engine.material_inventory import (
    MaterialInventory, PersonRecord, _split_experience_rows, _table_header_map,
)


def test_table_header_accepts_name_and_experience_only() -> None:
    header = _table_header_map(["序号", "姓名", "性别", "项目经历", "参与本项目的到位情况"])
    assert header is not None
    assert header["name"] == 1
    assert header["experience"] == 3
    # 只有姓名没有其它信息 → 仍拒绝（防花名册噪声）
    assert _table_header_map(["序号", "姓名"]) is None


def test_split_experience_rows_splits_and_dedupes() -> None:
    raw = "2022年公安交通集成指挥平台使用项目\n公安交通集成指挥平台使用项目\n某烟草决策支持系统运维项目；滨江交警事故便捷通平台日常维护项目"
    rows = _split_experience_rows(raw, 179, 66)
    names = [row["name"] for row in rows]
    assert "2022年公安交通集成指挥平台使用项目" in names
    # 归一化同名去重（年月前缀不同仍算同一项目）
    norm = [n.replace("2022年", "") for n in names]
    assert len(norm) == len(set(norm))
    assert all(row["page_no"] == 179 and row["document_id"] == 66 for row in rows)
    assert all(row["quote"] for row in rows)


def test_split_experience_rows_filters_noise() -> None:
    assert _split_experience_rows("无", 1, 1) == []
    assert _split_experience_rows("项目经历", 1, 1) == []
    assert _split_experience_rows("", 1, 1) == []


def _inventory_with_rows(rows: list[dict]) -> MaterialInventory:
    person = PersonRecord(name="邵逸超", role="运维人员", pages=[179], document_id=66,
                          project_rows=rows)
    return MaterialInventory(bidder_id=1, pages=[{"document_id": 66, "page_no": 179,
                                                  "text": "项目团队人员情况表"}],
                             full_text="", facts=BidFacts(text=""),
                             contracts=[], persons=[person],
                             personnel_table_found=True, personnel_detail_found=True)


def test_person_table_rows_score_as_description_cases() -> None:
    from app.engine.vl_rescore import _rescore_person_cases

    criterion = {
        "code": "c59", "name": "项目团队成员有类似项目实施经验",
        "score_type": "count", "max_score": "6",
        "description": "项目团队成员有类似系统项目实施/服务经验的，每提供一个案例得1.5分，最高6分。",
        "params": {"field": "performance", "person_scope": "member",
                   "per_item": "1.5", "max_items": 4},
    }
    rows = [
        {"name": "2022年公安交通集成指挥平台使用项目", "quote": "2022年公安交通集成指挥平台使用项目",
         "page_no": 179, "document_id": 66},
        {"name": "滨江交警事故便捷通平台日常维护项目", "quote": "滨江交警事故便捷通平台日常维护项目",
         "page_no": 179, "document_id": 66},
    ]
    result = _rescore_person_cases(criterion, _inventory_with_rows(rows), criterion["params"])
    assert result is not None
    assert result.score == Decimal("3.00")  # 2 案例 × 1.5
    assert "仅见描述未见原件" in result.detail  # 宽口径描述证据标注


def test_no_rows_and_no_proof_returns_none_not_zero() -> None:
    from app.engine.vl_rescore import _rescore_person_cases

    criterion = {
        "code": "c59", "name": "项目团队成员有类似项目实施经验",
        "score_type": "count", "max_score": "6",
        "description": "项目团队成员有类似系统项目实施/服务经验的，每提供一个案例得1.5分，最高6分。",
        "params": {"field": "performance", "person_scope": "member",
                   "per_item": "1.5", "max_items": 4},
    }
    result = _rescore_person_cases(criterion, _inventory_with_rows([]), criterion["params"])
    assert result is None
