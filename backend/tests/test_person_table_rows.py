# -*- coding: utf-8 -*-
"""人员表「项目经历」行级案例（2026-11-30）：表头放宽 + 行拆分 + 计分。

2026-11-30 run214 对齐人工评分：软换行拼接、成员案例须有反映姓名的业绩证明、
负责人须有五年工作经验证明材料。宽口径行为由环境开关回退。
"""
from __future__ import annotations

from decimal import Decimal

from app.engine.facts import BidFacts
from app.engine.material_inventory import (
    MaterialInventory, PersonRecord, _split_experience_rows, _table_header_map,
)

_MEMBER_RULE = (
    "项目团队成员（除项目负责人外）有类似系统项目实施/服务经验的，每提供一个"
    "案例得1.5分，最高6分。【证明材料】1）须提供类似项目的实施/服务经验的业绩"
    "证明文件复印件并加盖投标人公章；2）业绩证明文件须能够反映项目负责人/项目"
    "团队成员姓名，若无法反映，则同时提供业主证明文件。"
)


def test_table_header_accepts_name_and_experience_only() -> None:
    header = _table_header_map(["序号", "姓名", "性别", "项目经历", "参与本项目的到位情况"])
    assert header is not None
    assert header["name"] == 1
    assert header["experience"] == 3
    # 只有姓名没有其它信息 → 仍拒绝（防花名册噪声）
    assert _table_header_map(["序号", "姓名"]) is None


def test_split_experience_rows_joins_soft_wrapped_project_name() -> None:
    # PyMuPDF 按版面列宽换行：同一项目名的三段视觉行不是三个案例。
    raw = "2022年公安交通集\n成指挥平台使用项\n目"
    rows = _split_experience_rows(raw, 179, 66)
    assert [row["name"] for row in rows] == ["2022年公安交通集成指挥平台使用项目"]
    assert rows[0]["page_no"] == 179 and rows[0]["document_id"] == 66
    assert rows[0]["quote"]


def test_split_experience_rows_splits_explicit_numbered_items() -> None:
    raw = ("1、浙江香溢控股有限公司全省协同\n办公系统运维服务维护合同（2019 年4 月1 日\n"
           "-2019 年12 月31 日）\n2、浙江香溢控股有限公司全省协同\n办公系统运维服务维护合同（2020 年）")
    rows = _split_experience_rows(raw, 211, 63)
    names = [row["name"] for row in rows]
    assert len(names) == 2
    assert all("浙江香溢控股" in name for name in names)
    assert names[0] != names[1]


def test_split_experience_rows_filters_noise() -> None:
    assert _split_experience_rows("无", 1, 1) == []
    assert _split_experience_rows("项目经历", 1, 1) == []
    assert _split_experience_rows("", 1, 1) == []


def _inventory_with_rows(rows: list[dict], extra_text: str = "") -> MaterialInventory:
    person = PersonRecord(name="邵逸超", role="运维人员", pages=[179], document_id=66,
                          project_rows=rows)
    pages = [{"document_id": 66, "page_no": 179,
              "text": "项目团队人员情况表 姓名 邵逸超 性别 男 年龄 40 职称 工程师 "
                      "本项目中职责 项目经理 项目经历 建行分行基础设施资源整合工作现场技术支持服务"},
             {"document_id": 66, "page_no": 217, "text": extra_text}]
    return MaterialInventory(bidder_id=1, pages=pages,
                             full_text="", facts=BidFacts(text=""),
                             contracts=[], persons=[person],
                             personnel_table_found=True, personnel_detail_found=True)


def test_person_table_rows_score_when_name_reflecting_proof_exists() -> None:
    from app.engine.vl_rescore import _rescore_person_cases

    criterion = {
        "code": "c59", "name": "项目团队成员有类似项目实施经验",
        "score_type": "count", "max_score": "6", "description": _MEMBER_RULE,
        "params": {"field": "performance", "person_scope": "member",
                   "per_item": "1.5", "max_items": 4},
    }
    rows = [
        {"name": "2022年公安交通集成指挥平台使用项目", "quote": "2022年公安交通集成指挥平台使用项目",
         "page_no": 179, "document_id": 66},
        {"name": "滨江交警大队交通事故“便捷通”平台日常维护和升级服务项目",
         "quote": "滨江交警大队交通事故“便捷通”平台日常维护和升级服务项目",
         "page_no": 179, "document_id": 66},
    ]
    proof = ("附件三、项目人员清单 姓名 邵逸超 2022年公安交通集成指挥平台使用项目；"
             "服务人员组成 邵逸超 滨江交警大队交通事故“便捷通”平台日常维护和升级服务项目")
    result = _rescore_person_cases(
        criterion, _inventory_with_rows(rows, proof), criterion["params"])
    assert result is not None
    assert result.score == Decimal("3.00")  # 2 案例 × 1.5
    assert "部分材料" in result.detail


def test_person_table_rows_without_name_proof_are_zero() -> None:
    from app.engine.vl_rescore import _rescore_person_cases

    criterion = {
        "code": "c59", "name": "项目团队成员有类似项目实施经验",
        "score_type": "count", "max_score": "6", "description": _MEMBER_RULE,
        "params": {"field": "performance", "person_scope": "member",
                   "per_item": "1.5", "max_items": 4},
    }
    rows = [{"name": "建行分行基础设施资源整合工作现场技术支持服务",
             "quote": "建行分行基础设施资源整合工作现场技术支持服务",
             "page_no": 179, "document_id": 66}]
    result = _rescore_person_cases(
        criterion, _inventory_with_rows(
            rows, "项目团队人员情况表 姓名 邵逸超 性别 男 年龄 40 职称 工程师 "
                  "本项目中职责 项目经理 项目经历 建行分行基础设施资源整合工作现场技术支持服务"),
        criterion["params"])
    assert result is not None
    assert result.score == Decimal("0")
    assert "反映人员姓名" in result.detail


def test_no_rows_and_no_proof_returns_none_when_rule_has_no_name_gate() -> None:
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


def test_leader_five_year_gate_requires_proof() -> None:
    from app.engine.vl_rescore import _rescore_person_cases

    criterion = {
        "code": "c58", "name": "项目负责人",
        "score_type": "count", "max_score": "4",
        "description": "项目负责人具有五年及以上工作经验且作为项目负责人具有类似系统运维项目的实施/服务经验的，"
                       "每提供一个案例得2分，最高得4分。",
        "params": {"field": "performance", "person_scope": "leader",
                   "per_item": "2", "max_items": 2},
    }
    person = PersonRecord(name="王耘", role="项目负责人", years=Decimal("19"), pages=[178],
                          document_id=63,
                          project_rows=[{"name": "浙江香溢控股有限公司全省协同办公系统运维服务维护合同",
                                         "quote": "浙江香溢控股有限公司全省协同办公系统运维服务维护合同",
                                         "page_no": 178, "document_id": 63}])
    pages = [{"document_id": 63, "page_no": 178, "text": "项目负责人情况表 姓名 王耘"},
             {"document_id": 63, "page_no": 180,
              "text": "10.1.1.3 5 年以上工作经验证明-劳动合同 姓名 王耘 初次工作时间 2008.5"}]
    inventory = MaterialInventory(bidder_id=1, pages=pages, full_text="",
                                  facts=BidFacts(text=""), contracts=[], persons=[person],
                                  personnel_table_found=True)
    result = _rescore_person_cases(criterion, inventory, criterion["params"])
    assert result is not None and result.score == Decimal("2.00")

    # 只有表单声明、无证明 → 0 分（诚道/先进数通人工评分口径）
    inventory_no_proof = MaterialInventory(
        bidder_id=1, pages=[{"document_id": 66, "page_no": 175,
                             "text": "项目负责人情况表 姓名 邵逸超 性别 男 年龄 40 职称 工程师 "
                                     "毕业时间 2010.06 项目经历 建行分行基础设施资源整合工作现场技术支持服务"}],
        full_text="", facts=BidFacts(text=""), contracts=[],
        persons=[PersonRecord(name="邵逸超", role="项目负责人", years=Decimal("22"),
                              pages=[175], document_id=66,
                              project_rows=[{"name": "2022年公安交通集成指挥平台使用项目",
                                             "quote": "2022年公安交通集成指挥平台使用项目",
                                             "page_no": 175, "document_id": 66}])],
        personnel_table_found=True,
    )
    zero = _rescore_person_cases(criterion, inventory_no_proof, criterion["params"])
    assert zero is not None and zero.score == Decimal("0")
    assert "五年及以上工作经验" in zero.detail
