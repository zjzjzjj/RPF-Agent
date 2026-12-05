# -*- coding: utf-8 -*-
"""人员证据口径（2026-12-05 用户拍板）：情况表/简历 + 社保即可认定年限与案例。

真实形态锚：
- 龙即 王耘：劳动合同 2016 起 + 24 个月社保 + 情况表两个项目 → 负责人业绩 4 分；
- 派克 戴潮水：社保 60 个月 + 情况表“十多年” → 负责人业绩 4 分；
- 用友 金晓玲：团队情况表项目经历 + 社保 → 团队成员业绩 4 分；
- 诚道/先进：无社保且无姓名证明 → 0（确认缺锚不放水）。
"""
from decimal import Decimal

from app.engine.facts import BidFacts
from app.engine.material_inventory import (
    ContractRecord, MaterialInventory, PersonRecord,
)
from app.engine.vl_rescore import rescore_from_merged_facts


def _rule(code, name, maximum, description, params):
    return {"code": code, "name": name, "score_type": "count",
            "max_score": str(maximum), "description": description,
            "required_evidence": description, "params": params}


LEADER = _rule(
    "c27", "项目负责人业绩", 4,
    "项目负责人具有五年及以上工作经验且作为项目负责人具有类似系统运维项目的"
    "实施/服务经验的，每提供一个案例得2分，最高得4分。"
    "【证明材料】须提供业绩证明文件复印件；业绩证明反映姓名，否则提供业主证明；"
    "提供近六个月社保。",
    {"field": "performance", "person_scope": "leader", "per_item": "2", "max_items": 2},
)

MEMBER = _rule(
    "c28", "项目团队业绩", 4,
    "项目团队成员（除项目负责人外）有类似系统项目实施/服务经验的，每提供一个"
    "案例得2分，最高4分。"
    "【证明材料】须提供业绩证明文件复印件；业绩证明须反映人员姓名，否则提供"
    "业主证明；提供近六个月社保。",
    {"field": "performance", "person_scope": "member", "per_item": "2", "max_items": 2},
)


def _inventory(records, persons, pages):
    return MaterialInventory(
        bidder_id=1, pages=pages, full_text="", facts=BidFacts(text=""),
        contracts=records, persons=persons, personnel_table_found=True,
        personnel_detail_found=True,
    )


def _person(name, *, role="", months=None, social=None, years=None, rows=None):
    return PersonRecord(
        name=name, role=role, social_months=months, social_security=social,
        years=Decimal(str(years)) if years is not None else None,
        project_rows=list(rows or []),
    )


def test_leader_contract_start_year_with_social_passes():
    """龙即形态：劳动合同 2016 起 + 24 月社保 + 情况表两个项目 → 4 分。"""
    rows = [{"name": "香溢运维项目A", "page_no": 178},
            {"name": "香溢运维项目B", "page_no": 178}]
    pages = [
        {"document_id": 1, "page_no": 178,
         "text": "项目负责人情况表 姓名 王耘 项目经历 香溢运维项目A 香溢运维项目B"},
        {"document_id": 1, "page_no": 180,
         "text": "劳动合同 甲方 杭州龙即信息技术有限公司 乙方 王耘 "
                 "合同期限为无固定期限，自2016年04月起"},
        {"document_id": 1, "page_no": 210,
         "text": "浙江省社会保险参保证明 姓名王耘 参保单位杭州龙即信息技术有限公司 "
                 "2023年06月至2025年05月共24个月"},
    ]
    person = _person("王耘", role="项目负责人", months=24, social=True, rows=rows)
    result = rescore_from_merged_facts(
        LEADER, _inventory([], [person], pages))
    assert result is not None
    assert result.score == Decimal("4.00")
    assert result.zero_reason is None


def test_leader_sixty_social_months_passes():
    """派克形态：社保 60 个月（+情况表“十多年”）→ 4 分。"""
    rows = [{"name": "生产指挥系统运维2024", "page_no": 81},
            {"name": "生产指挥系统运维2025", "page_no": 81}]
    pages = [
        {"document_id": 1, "page_no": 81,
         "text": "项目负责人情况表 姓名 戴潮水 工作经验 十多年软件开发、运维管理经验 "
                 "生产指挥系统运维2024 生产指挥系统运维2025"},
        {"document_id": 1, "page_no": 90,
         "text": "参保人员城镇职工基本养老保险缴费情况表 姓名戴潮水 "
                 "缴费起止时间2020年06月-2025年04月 共60个月"},
    ]
    person = _person("戴潮水", role="项目负责人", months=60, social=True, rows=rows)
    result = rescore_from_merged_facts(
        LEADER, _inventory([], [person], pages))
    assert result is not None
    assert result.score == Decimal("4.00")


def test_leader_without_social_or_proof_stays_zero():
    """诚道形态：情况表有姓名但无社保、文档无社保页/合同 → 0。"""
    rows = [{"name": "某公安平台运维", "page_no": 175}]
    pages = [
        {"document_id": 1, "page_no": 175,
         "text": "项目负责人情况表 姓名 邵梦洁 毕业时间2010.06 业绩 某公安平台运维"},
    ]
    person = _person("邵梦洁", role="项目负责人", social=False, rows=rows)
    result = rescore_from_merged_facts(
        LEADER, _inventory([], [person], pages))
    assert result is not None
    assert result.score == Decimal("0")
    assert result.zero_reason == "rule_zero"


def test_member_table_rows_with_social_score(monkeypatch):
    """用友形态：团队情况表项目经历 + 社保 → 4 分（不要求合同体现姓名）。"""
    monkeypatch.setenv("BID_EVAL_PERSON_EVIDENCE_POLICY", "table_social")
    rows = [{"name": "江苏中烟财务管控平台标段一", "page_no": 73},
            {"name": "江苏中烟财务管控平台标段二", "page_no": 73}]
    pages = [
        {"document_id": 1, "page_no": 73,
         "text": "项目团队情况以及分工 姓名 金晓玲 项目经历 江苏中烟财务管控平台标段一 "
                 "江苏中烟财务管控平台标段二"},
        {"document_id": 1, "page_no": 94,
         "text": "社会保险参保缴费情况证明 参保人姓名 金晓玲 费款所属期 "
                 "2024-12至2025-05"},
    ]
    person = _person("金晓玲", role="实施顾问", months=6, social=True, rows=rows)
    result = rescore_from_merged_facts(
        MEMBER, _inventory([], [person], pages))
    assert result is not None
    assert result.score == Decimal("4.00")
    assert result.zero_reason is None


def test_member_without_social_stays_zero():
    """先进数通形态：团队表项目经历但无社保、无姓名证明 → 0。"""
    rows = [{"name": "某维保项目", "page_no": 1}]
    pages = [
        {"document_id": 1, "page_no": 1,
         "text": "项目团队人员情况表 姓名 张三 驻场运维工程师 项目经历 某维保项目"},
    ]
    person = _person("张三", role="驻场运维工程师", social=False, rows=rows)
    result = rescore_from_merged_facts(
        MEMBER, _inventory([], [person], pages))
    assert result is not None
    assert result.score == Decimal("0")
    assert result.zero_reason == "rule_zero"


def test_person_cert_plus_experience_tier():
    """测试4 c24：证书门槛 + 4 个经验案例 → 2 分（不是数证书本数）。"""
    from app.engine.objective_fastpath import build_objective_plan, score_objective

    criterion = _rule(
        "c24", "项目负责人资质与业绩", 2,
        "项目负责人具有项目经理PMP证书或工程师职称证书，且具有2个及以上信息系统"
        "项目实施经验，得1分；项目负责人具有项目经理PMP证书或工程师职称证书，"
        "且具有4个及以上信息系统项目实施经验，得2分。",
        # 冻结包 v1 形态：field=certificates（旧编译），build_objective_plan
        # 依据“经验案例”重路由为 field=performance；score_objective 必须使用
        # plan.params 而不是 criterion.params。
        {"engine": "count_tier", "field": "certificates", "person_scope": "leader",
         "tiers": [{"min_count": 2, "score": "1"},
                   {"min_count": 4, "score": "2"}]},
    )
    rows = [{"name": f"信息系统项目{i}", "page_no": 1} for i in range(4)]
    pages = [{"document_id": 1, "page_no": 1,
              "text": "项目负责人情况表 姓名 张三 信息系统项目0 信息系统项目1 "
                      "信息系统项目2 信息系统项目3"}]
    person = PersonRecord(name="张三", role="项目负责人", certs=["PMP"],
                          social_security=True, project_rows=rows,
                          in_personnel_table=True)
    inventory = _inventory([], [person], pages)
    plan = build_objective_plan(criterion)
    assert plan is not None and plan.kind == "person_certs"
    result = score_objective(criterion, inventory)
    assert result is not None
    assert result.score == Decimal("2.00")

    no_cert = PersonRecord(name="李四", role="项目负责人", certs=[],
                           social_security=True, project_rows=rows)
    result2 = score_objective(
        criterion, _inventory([], [no_cert], pages))
    assert result2 is not None
    assert result2.score == Decimal("0")


def test_resident_person_requires_cloud_cert_social_and_case():
    """测试4 c27：驻厂人员云平台证书+社保+项目经验，每人1分，上限3。"""
    from app.engine.objective_fastpath import build_objective_plan, score_objective

    criterion = _rule(
        "c27", "驻厂运维人员配置", 3,
        "驻厂运维人员具有本项目运维所需云平台的产品认证或培训证书，并有信息系统项目"
        "实施经验的人员，同时具备以上条件的驻场运维人员每1人得1分，最高不超过3分；"
        "【证明材料】须为投标人员工，提供近6个月社保证明；须提供业绩证明。",
        {"field": "certificates", "per_item": "1", "max_items": "3"},
    )
    qualified = [
        PersonRecord(name=f"驻厂{i}", role="驻场运维工程师",
                     certs=["阿里云ACP认证"], social_security=True,
                     project_rows=[{"name": "某信息系统项目", "page_no": 1}])
        for i in range(3)
    ]
    no_cert = PersonRecord(
        name="无证", role="驻场运维工程师", certs=["电工证"],
        social_security=True, project_rows=[{"name": "某项目", "page_no": 1}])
    inventory = _inventory([], qualified + [no_cert], [])
    plan = build_objective_plan(criterion)
    assert plan is not None and plan.kind == "resident_person_tier"
    result = score_objective(criterion, inventory)
    assert result is not None
    assert result.score == Decimal("3.00")
