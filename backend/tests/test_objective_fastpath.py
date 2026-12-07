# -*- coding: utf-8 -*-
"""Deterministic objective scoring from page-bound materials."""
from decimal import Decimal

from app.engine.material_inventory import build_inventory
from app.engine.objective_fastpath import (
    _amount_tiers, _contract_rate, build_objective_plan, score_objective,
)


def _pages():
    pages = []
    for index, (year, page_no) in enumerate(((2022, 47), (2023, 52), (2024, 57)), 1):
        pages.append({
            "document_id": 1, "page_no": page_no, "source": "text",
            "text": (
                f"{index}、{year} 年某研究所维保合同\n（1）合同\n"
                "某会议系统、展厅及大屏维保合同\n"
                "委托方(甲方)：某研究所\n维保方(乙方)：某公司\n"
                f"合同执行期限：{year}年6月1日至{year + 1}年5月31日。\n"
                "合同价款：人民币57万元。\n"
            ),
        })
        pages.append({"document_id": 1, "page_no": page_no + 1, "source": "text",
                      "text": "（2）验收单\n"})
    pages.append({
        "document_id": 1, "page_no": 64, "source": "text",
        "text": (
            "项目团队人员情况表\n姓名 性别 年龄 学历 上岗证书 职称 本项目中的职责 项目经历\n"
            "1 张三 男 54 大专（P68） 二级建造师（P70） 工程师（P69） 总负责人 百余场 P71介绍\n"
            "2 李四 男 59 研究生（P72） 高级工程师（P72） 高级工程师（P72） 项目顾问 百余场 P73介绍\n"
            "3 王五 男 44 大专（P74） 高级音响调音员（P75） 高级电气工程师（P77） 维保负责人 百余场 P78介绍\n"
            "4 赵六 男 41 专科（P80） 工程师（P81） 工程师（P81） 维保驻场 百余场 P82介绍\n"
            "5 孙八 男 28 大专（P87） 助理工程师（P88） 电工证（P89） 维保驻场 几十场 P91介绍\n"
            "6 吴十 男 49 本科（P95） 高处作业（P97） 工程师（P96） 维保驻场 百余场 P98介绍\n"
            "7 徐二 男 44 大专 投影机维修工程师（P105） 投影机维修工程师（P105） 视频设备维修 百余场 P106介绍\n"
        ),
    })
    pages.append({
        "document_id": 1, "page_no": 170, "source": "text",
        "text": "2.11.4 增值服务\n1、系统优化调整配合\n2、音响学会专家固定上门服务\n3、咨询非维保设备服务\n",
    })
    pages.extend([
        {"document_id": 1, "page_no": 38, "source": "text",
         "text": "质量管理体系认证证书\n质量管理体系符合GB/T19001-2016/ISO9001:2015标准\n"},
        {"document_id": 1, "page_no": 39, "source": "text",
         "text": "环境管理体系认证证书\n环境管理体系符合GB/T24001-2016/ISO14001:2015标准\n"},
        {"document_id": 1, "page_no": 40, "source": "text",
         "text": "职业健康安全管理体系认证证书\n职业健康安全管理体系符合GB/T45001-2020/ISO45001:2018标准\n"},
        {"document_id": 1, "page_no": 41, "source": "text",
         "text": "附 全国认证认可信息公共服务平台查询截图\n"},
        {"document_id": 1, "page_no": 42, "source": "text",
         "text": "资质类别及等级：\n电子与智能化工程专业承包贰级\n"},
    ])
    return pages


def _criterion(code, name, score_type, max_score, description):
    return {"code": code, "name": name, "score_type": score_type,
            "max_score": max_score, "description": description, "params": {}}


def test_material_inventory_reads_contracts_personnel_certificates_and_services():
    inventory = build_inventory(7, _pages())
    assert len(inventory.contracts) == 3
    assert {str(c.amount_yuan) for c in inventory.contracts} == {"570000"}
    assert len(inventory.persons) == 7
    assert len(inventory.value_items) == 3
    assert {c.normalized for c in inventory.certs} >= {"ISO9001", "ISO14001", "ISO45001"}
    assert any(c.level == "二级" for c in inventory.certs)


def _person_inventory(monkeypatch):
    from app.engine import material_inventory as mi
    from app.engine.material_inventory import PersonRecord

    monkeypatch.setattr(mi, "_persons_from_tables", lambda pages, path: [
        PersonRecord(name="张三", role="驻场运维工程师", certs=["ITIL Foundation 证书"]),
        PersonRecord(name="李四", role="项目负责人", certs=["PMP 证书"]),
    ])
    pages = [
        {"document_id": 1, "page_no": 3, "source": "ocr_img",
         "text": "This is to certify that Zhang San has achieved the ITIL Foundation Certificate, number 123."},
        {"document_id": 1, "page_no": 5, "source": "ocr_img",
         "text": "This is to certify that Li Si has achieved the PMP Certificate, number 456."},
    ]
    return mi.build_inventory(7, pages)


def test_person_scope_certificates_plan_counts_team_members(monkeypatch):
    inventory = _person_inventory(monkeypatch)
    criterion = {
        "code": "c27", "name": "拟派运维工程师ITIL Foundation认证",
        "score_type": "count", "max_score": "2",
        "description": "拟派运维工程师具有ITIL Foundation 认证得2 分。【证明材料】提供证书复印件，原件备查。",
        "params": {"field": "certificates", "per_item": "2", "min_count": "1",
                   "person_scope": "member", "max_items": "1", "_objective_form": "existence"},
    }
    assert build_objective_plan(criterion).kind == "person_certs"
    result = score_objective(criterion, inventory)
    assert result.score == Decimal("2")
    assert "张三" in result.detail


def test_person_scope_certificates_plan_counts_leader_targets(monkeypatch):
    inventory = _person_inventory(monkeypatch)
    criterion = {
        "code": "c28", "name": "项目经理（项目负责人）认证",
        "score_type": "count", "max_score": "2",
        "description": "项目经理（项目负责人）具有PMP 证书得1 分；"
                       "具有系统集成项目管理工程师认证得1 分，最高得2 分。",
        "params": {"field": "certificates", "per_item": "1", "max_items": "2",
                   "person_scope": "leader", "_objective_form": "existence"},
    }
    result = score_objective(criterion, inventory)
    assert result.score == Decimal("1")
    assert "PMP" in result.detail


def test_person_scope_performance_plan_defers_to_llm():
    """人员级业绩须逐案例核验人员归属，不得退回公司级合同桶（run128 c29）。"""
    criterion = _criterion(
        "c29", "服务团队技术力量", "count", "2",
        "拟派运维工程师具有IT运维管理系统维护项目服务经验得1分。"
        "【证明材料】业绩证明以提供合同的复印件为准。")
    criterion["params"] = {"field": "performance", "per_item": "1",
                           "person_scope": "member"}
    assert build_objective_plan(criterion) is None


def test_objective_fastpath_scores_all_supported_plans():
    inventory = build_inventory(7, _pages())
    criteria = {
        "c39": _criterion(
            "c39", "投标人业绩实力", "count", "6",
            "合同金额50 万及以上的业绩的，每个得2 分；年维护合同金额超100 万，每个得3 分；"
            "最高不超过6 分。【证明材料】：合同复印件及发票或验收材料。"),
        "c52": _criterion(
            "c52", "驻场人员会议及多媒体维护经验", "count", "3",
            "驻场人员具有3 年以上会议及多媒体维护经验的，每人得1 分，最高得3 分"),
        "c53": _criterion(
            "c53", "特种作业操作证", "count", "2",
            "服务团队成员具有特种作业操作证（电工作业和登高作业证），每人得1 分，最高不超2 分"),
        "c54": _criterion(
            "c54", "职称等级", "count", "2",
            "具备高级工程师或以上等级职称的每位得1 分，具有工程师中级职称的每位得0.5 分，最高得2 分"),
        "c55": _criterion(
            "c55", "行业认证维修工程师", "count", "3",
            "大屏、中控、投影机、调音台、音箱、功放、数字音频处理器、灯光系统中，"
            "具有其中一项设备的行业认证维修工程师得1 分，最高不超过3 分"),
        "c57": _criterion(
            "c57", "增值服务", "count", "3",
            "提供针对本项目切实可行并具有价值的其它增值服务；每条得1 分，最高得3 分"),
        "c61": _criterion(
            "c61", "投标人资质实力（1）ISO9001 质量管理、环境管理及职业健康安全管理体系认证、"
                    "信息技术服务认证两项得1 分，三项得2 分", "subjective", "2",
            "投标人具有 ISO9001 质量管理、环境管理及职业健康安全管理体系认证、"
            "信息技术服务认证两项得1 分，三项得2 分。"),
        "c62": _criterion(
            "c62", "投标人资质实力（2）电子与智能化工程专业承包", "subjective", "2",
            "有效期内的电子与智能化工程专业承包贰级得0.5 分，壹级得1 分；"
            "具有音视频集成工程能力证书贰级得0.5 分，壹级得1 分。"),
    }
    expected = {"c39": "6.00", "c52": "3.00", "c53": "2.00", "c54": "2.00",
                "c55": "3.00", "c57": "3.00", "c61": "1.00", "c62": "0.50"}
    for code, criterion in criteria.items():
        assert build_objective_plan(criterion) is not None, code
        result = score_objective(criterion, inventory)
        assert result is not None, code
        assert str(result.score) == expected[code], (code, result.detail)
        assert result.verdict == "pass"


def test_response_commitment_is_binary_rule_not_response_hour_tier():
    inventory = build_inventory(7, [{
        "document_id": 1, "page_no": 8, "source": "text",
        "text": "非招标人工作时间应急响应承诺：我方提供值班电话和远程支持方式，响应时间优于招标人要求响应时间一半。",
    }])
    criterion = _criterion(
        "c56", "应急响应时间承诺", "subjective", "2",
        "承诺在非招标人工作时间应急响应优于招标人要求响应时间一半的（要求提供可行的方式能够实现该项服务承诺的响应时间，且得到评标委员的认可）得2分，其它不得分。",
    )
    assert build_objective_plan(criterion) is not None
    result = score_objective(criterion, inventory)
    assert result is not None
    assert result.score == Decimal("2.00")
    assert result.verdict == "pass"


def test_objective_fastpath_reports_zero_with_reason_when_absent():
    inventory = build_inventory(7, [{"page_no": 1, "source": "text", "text": "无关材料"}])
    criterion = _criterion("c57", "增值服务", "count", "3",
                           "提供增值服务；每条得1 分，最高得3 分")
    result = score_objective(criterion, inventory)
    assert result is not None
    assert result.score == Decimal("0.00")
    assert result.zero_reason in ("no_facts", "confirmed_absent")


def test_documented_operations_scope_beats_generic_development_label() -> None:
    from app.engine.objective import documented_project_type_state

    rule = "类似信息系统运维项目实施/服务经验"
    assert documented_project_type_state(
        "软件开发", "数据工厂数据审计功能开发及数据工厂运维服务项目", rule,
    ) is True
    assert documented_project_type_state(
        "软件开发", "中通服创立公司关于承揽2024年AI能力运维系统开发业务外包采购项目", rule,
    ) is True
    assert documented_project_type_state(
        "软件开发", "某软件开发项目", rule,
    ) is False


def test_value_added_service_whitelist_excludes_ordinary_commitments() -> None:
    from app.engine.material_inventory import _value_item_category

    assert _value_item_category("驻场服务及驻场人员餐饮") is None
    assert _value_item_category("运维服 户需求书 服务团队 离") is None
    assert _value_item_category("电话支持及远程服务") is None
    assert _value_item_category("应急服务") is None
    assert _value_item_category("系统性能优化专项服务") is None
    assert _value_item_category("增值服务") is None
    assert _value_item_category("数据安全加固") == "security"
    assert _value_item_category("再增加1名远程支持技术人员") == "extra_staff"


# ==== P0-5（测试10 run113）：三件套材料链（细则"未提供的不得分"制裁句）====

from decimal import Decimal as _D  # noqa: E402

from app.engine.facts import BidFacts  # noqa: E402
from app.engine.material_inventory import ContractRecord, MaterialInventory  # noqa: E402

RULE10 = (
    "投标产品业绩：根据投标人提供自2022年1月1日（合同签订时间为准）至今的同类产品业绩，"
    "要求合同金额100万及以上，每个得1分，最高得2分。"
    "【证明材料】须提供业绩合同、验收证明材料及合同配套的至少一张发票复印件并加盖投标人公章，"
    "以上资料未提供的不得分。"
)


def _contract_inv(records):
    return MaterialInventory(
        bidder_id=1, pages=[], full_text="", facts=BidFacts(text=""),
        contracts=records, performance_section_found=True,
    )


def _perf_rule(description, **param_changes):
    params = {"field": "performance", "per_item": "1",
              "min_amount_yuan": "1000000", **param_changes}
    return {"code": "c25", "name": "投标产品业绩", "score_type": "count",
            "max_score": "2", "description": description, "params": params}


def test_hard_sanction_confirmed_missing_zeroed_by_strict_proof():
    """细则三件套制裁句 + **可读确认缺**验收/发票 → 严格口径不计分
    （2026-11-30 对齐人工评分；先进数通人工 c50=0 实证），0 分理由注明材料不全。
    """
    record = ContractRecord(name="某研究所维保", amount_yuan=_D("1200000"),
                            pages=[1], materials={"contract": [1]}, source="table",
                            materials_state={"contract": True, "invoice": False,
                                             "acceptance": False})
    result = score_objective(_perf_rule(RULE10), _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("0")
    assert result.zero_reason == "rule_zero"
    assert "证明材料不全" in result.detail
    assert "验收证明/发票" in result.detail


def test_strict_proof_switch_off_restores_gap_annotation(monkeypatch):
    """BID_EVAL_STRICT_MATERIAL_PROOF=0 回退宽口径：缺件只标注、照计。"""
    monkeypatch.setenv("BID_EVAL_STRICT_MATERIAL_PROOF", "0")
    record = ContractRecord(name="某研究所维保", amount_yuan=_D("1200000"),
                            pages=[1], materials={"contract": [1]}, source="table",
                            materials_state={"contract": True, "invoice": False,
                                             "acceptance": False})
    result = score_objective(_perf_rule(RULE10), _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("1.00")
    assert "计入并标注" in result.detail
    assert any(w.get("code") == "material_gap" for w in result.warnings)


def test_hard_sanction_unverified_materials_route_to_recovery(monkeypatch):  # noqa: ANN001
    """policy=case（旧严格口径）：材料未知且案例块不可读/未绑上 → 不计分但
    不落终态 0，转原页视觉/OCR 恢复（material_unverified）。

    2026-12-05 用户拍板后默认 table_document 已改为“未核验计分”；本用例显式
    回退 case，保留旧严格锚。
    """
    monkeypatch.setenv("BID_EVAL_COMPANY_EVIDENCE_POLICY", "case")
    record = ContractRecord(name="某研究所维保", amount_yuan=_D("1200000"),
                            pages=[1], materials={"contract": [1]}, source="table")
    result = score_objective(_perf_rule(RULE10), _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("0")
    assert result.zero_reason == "material_unverified"
    assert "未核实" in result.detail
    assert len(result.facts["pending_records"]) == 1


def test_hard_sanction_gap_cases_pending_alongside_verified(monkeypatch):  # noqa: ANN001
    """policy=case：三件套齐全的案例照计；缺件案例块不可读/未绑上 → 转恢复。"""
    monkeypatch.setenv("BID_EVAL_COMPANY_EVIDENCE_POLICY", "case")
    ok = ContractRecord(name="某研究所维保", amount_yuan=_D("1200000"), pages=[1, 2, 3],
                        materials={"contract": [1], "acceptance": [2], "invoice": [3]},
                        source="table")
    bad = ContractRecord(name="某局运维", amount_yuan=_D("1500000"), pages=[4],
                         materials={"contract": [4]}, source="table")
    result = score_objective(_perf_rule(RULE10), _contract_inv([ok, bad]))
    assert result is not None
    assert result.score == Decimal("1.00"), "只计三件套齐全的案例"
    assert result.verdict == "pass"
    assert "某研究所维保" in result.detail
    assert "材料待核验" in result.detail
    assert len(result.facts["pending_records"]) == 1


def test_unverified_scan_materials_count_under_default_policy(monkeypatch):  # noqa: ANN001
    """table_document（2026-12-05 默认）：扫描/不可读块的材料缺口 → 计分并标注
    “未核验”，不再整案归 0/pending。"""
    monkeypatch.delenv("BID_EVAL_COMPANY_EVIDENCE_POLICY", raising=False)
    monkeypatch.delenv("BID_EVAL_STRICT_MATERIAL_PROOF", raising=False)
    record = ContractRecord(name="某研究所维保", amount_yuan=_D("1200000"),
                            pages=[1], materials={"contract": [1]}, source="table")
    result = score_objective(_perf_rule(RULE10), _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("1.00")
    assert result.zero_reason is None
    assert "未核验" in result.detail or "扫描" in result.detail
    assert not result.facts["pending_records"]


def test_hard_sanction_counts_case_with_full_three_piece_chain():
    """三件套齐全（合同+验收+发票≥1）+签订时间在窗内的案例照计（三闸全过）。"""
    record = ContractRecord(
        name="某研究所维保", amount_yuan=_D("1200000"), signed_date="2024-01-25",
        pages=[1, 2, 3],
        materials={"contract": [1], "acceptance": [2], "invoice": [3]}, source="table")
    result = score_objective(_perf_rule(RULE10), _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("1.00")
    assert result.verdict == "pass"


def test_hard_sanction_accepts_text_contract_block_as_contract_copy():
    """正文合同块（source=text）本身就是提供的合同复印件；仍需验收+发票。"""
    record = ContractRecord(
        name="某研究所维保", amount_yuan=_D("1200000"), pages=[1, 2, 3],
        materials={"acceptance": [2], "invoice": [3]}, source="text")
    result = score_objective(_perf_rule(RULE10), _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("1.00")


def test_or_material_group_needs_only_one():
    """"发票或验收材料"+制裁句：OR 组任一即可（不误杀）。"""
    rule_text = ("同类产品业绩，合同金额100万及以上每个得1分，最高得2分。"
                 "【证明材料】须提供合同复印件及发票或验收材料，未提供的不得分。")
    record = ContractRecord(name="某维保", amount_yuan=_D("1200000"), pages=[1, 2],
                            materials={"contract": [1], "acceptance": [2]}, source="table")
    result = score_objective(_perf_rule(rule_text), _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("1.00")


def test_no_sanction_keeps_legacy_lenient_material_gate():
    """无制裁句的细则不设硬闸（不猜）：表格行主张照计（legacy 契约不动）。"""
    rule_text = ("合同金额50万及以上的业绩的，每个得2分，最高不超过6分。"
                 "【证明材料】：合同复印件及发票或验收材料。")
    record = ContractRecord(name="某维保", amount_yuan=_D("570000"),
                            pages=[1], materials={"contract": [1]}, source="table")
    result = score_objective(_perf_rule(rule_text, min_amount_yuan="500000",
                                        per_item="2"), _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("2.00")


# --- 测试2 run166 P0-4/P0-5/P1-4 回归锚（2026-11-27） --------------------------

def _persons_inv(persons):
    from app.engine.facts import BidFacts as _BF
    return MaterialInventory(
        bidder_id=1, pages=[], full_text="", facts=_BF(text=""),
        contracts=[], persons=persons, personnel_table_found=True)


def test_p04_person_experience_not_routed_to_company_contracts():
    """P0-4：c51「项目经理类似项目经验」命中人员主体词族 → 不得走公司合同金额桶。

    run166 c51 五家全 0 根因：'类似项目'命中 contracts 计划，无金额档→rate=0。
    """
    from app.engine.material_inventory import PersonRecord as _PR  # noqa: F401
    criterion = {
        "code": "c51", "name": "项目经理类似项目经验", "score_type": "subjective",
        "max_score": "3",
        "description": "项目经理具有五年及以上类似会议系统运维项目的实施/服务经验得3分；"
                       "四年及以上得2分，三年及以上得1分。",
    }
    plan = build_objective_plan(criterion)
    assert plan is None or plan.kind != "contracts", \
        "人员主体项不得走公司合同金额桶（c51 系统性 0 分根因）"


def test_p05_hard_sanction_clause_zeroes_gap_case():
    """P0-5：c39 制裁句'否则不予认可'驱动逐案例材料核验；严格口径下缺
    合同/发票/验收的案例不计分（2026-11-30 对齐人工评分）。"""
    rule_text = (
        "投标人业绩实力：承担类似会议、大屏系统维护合同金额50万及以上的业绩的，每个得2分，"
        "最高不超过6分。【证明材料】：投标人提供2022年1月1日至今项目业绩，以提供合同的复印件"
        "及合同内任意一张发票，业主证明或验收材料作为证明材料，否则不予认可。"
    )
    record = ContractRecord(name="某会议维保", amount_yuan=_D("600000"),
                            pages=[1], materials={"contract": [1]}, source="table",
                            materials_state={"contract": False, "invoice": False,
                                             "acceptance": False, "_case_block_complete": True})
    result = score_objective(
        _perf_rule(rule_text, min_amount_yuan="500000", per_item="2", max_score="6"),
        _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("0")
    assert result.zero_reason == "rule_zero"
    assert "证明材料不全" in result.detail


def test_p05_table_row_counts_with_gap_annotation():
    """P0-5：无制裁句但 materials_state 确认缺件（三件全 False+案例块完整）→
    表行仍按描述全额计入（R1），缺发票/验收只落 material_gap 标注，
    不再判 0、也不再无条件豁免（豁免=照计+标注）。"""
    rule_text = ("合同金额50万及以上的业绩的，每个得2分，最高不超过6分。"
                 "【证明材料】：合同复印件及发票、验收材料。")
    record = ContractRecord(name="某维保", amount_yuan=_D("600000"),
                            pages=[1], materials={"contract": [1]}, source="table",
                            materials_state={"contract": False, "invoice": False,
                                             "acceptance": False, "_case_block_complete": True})
    result = score_objective(
        _perf_rule(rule_text, min_amount_yuan="500000", per_item="2", max_score="6"),
        _contract_inv([record]))
    assert result is not None
    assert result.score == Decimal("2.00"), "确认缺件表行按描述计入（R1 不挂起）"
    assert result.verdict == "pass"
    assert result.zero_reason is None
    assert "缺发票/验收" in result.detail
    assert "计入并标注" in result.detail
    assert any(w.get("code") == "material_gap" for w in result.warnings)
    gaps = (result.facts or {}).get("unverified_records") or []
    assert gaps and gaps[0]["reason"] == "缺发票/验收"


def test_p14_special_certs_requires_electric_and_climbing_pair():
    """P1-4：c53'电工作业和登高作业证，具备齐全的每人得1分'→ 只数两证齐全者。

    run166 c53 双向错根因之一：旧 any() 数'持任一证的人'（科通 3 人各持单证计 2）。
    """
    from app.engine.material_inventory import PersonRecord as _PR
    persons = [
        _PR(name="吴绍松", certs=["电工证"]),          # 仅电工 → 不计
        _PR(name="宋继勇", certs=["高处作业"]),        # 仅登高 → 不计
        _PR(name="杨育贵", certs=["电工证", "登高证"]),  # 两证齐全 → 计 1
    ]
    criterion = {
        "code": "c53", "name": "特种作业操作证", "score_type": "count",
        "max_score": "2",
        "description": "服务团队成员具有特种作业操作证（作业类别：电工作业和登高作业证），"
                       "具备齐全的每人得1分，最高不超2分。",
    }
    result = score_objective(criterion, _persons_inv(persons))
    assert result is not None
    assert result.score == Decimal("1.00"), "只数电工+登高两证齐全者"
    assert "杨育贵" in result.detail


def test_leader_case_count_plan_defers_to_llm():
    """P1（2026-11-28）c48 路由修复：负责人**案例计数**项（"每提供一个案例得
    2分"）不得进年限档引擎——空档表曾把案例计分锁成 confirmed_absent 0
    （run195 c48 海晟 人工 4→AI 0）；真年限档规则仍走 leader_experience。"""
    case_count_rule = {
        "code": "c48", "name": "项目团队—项目负责人业绩",
        "score_type": "count", "max_score": "4",
        "description": "项目负责人具有五年及以上工作经验且作为项目负责人具有类似系统运维项目的"
                       "实施/服务经验的，每提供一个案例得2分，最高得4分。"
                       "【证明材料】业绩证明复印件并加盖投标人公章。",
        "params": {"field": "performance", "person_scope": "leader",
                   "per_item": "2", "max_items": 2},
    }
    assert build_objective_plan(case_count_rule) is None
    year_tier_rule = {
        "code": "cX", "name": "项目负责人经验年限",
        "score_type": "count", "max_score": "4",
        "description": "项目负责人具有类似项目经验 5 年以上得 4 分。",
        "params": {"field": "performance", "person_scope": "leader",
                   "per_item": "2", "max_items": 2},
    }
    assert build_objective_plan(year_tier_rule).kind == "leader_experience"


def test_amount_bands_range_and_ge_clause():
    """测试4 c17 形态：50万≤合同金额＜100万 →0.5；≥100万 →1（2026-12-05）。"""
    text = (
        "自2022年1月1日以来，投标人具有：1、50万元≤合同金额＜100万元的信息化"
        "系统运维案例，每个得0.5分；2、合同金额≥100万元的信息化系统运维案例，"
        "每个得1分；本项最多得4分。"
    )
    tiers = _amount_tiers(text)
    assert len(tiers) == 2
    assert _contract_rate(tiers, Decimal("500000")) == Decimal("0.5")
    assert _contract_rate(tiers, Decimal("999999")) == Decimal("0.5")
    assert _contract_rate(tiers, Decimal("1000000")) == Decimal("1")
    assert _contract_rate(tiers, Decimal("499999")) == Decimal("0")


def test_amount_bands_overlapping_thresholds_use_next_cap():
    """测试2 c16 形态：50万及以上每个2分；超100万每个3分。"""
    text = ("承担类似的会议、大屏系统维护合同金额50万及以上的业绩的，每个得2分；"
            "年维护合同金额超100万，每个得3分。")
    tiers = _amount_tiers(text)
    assert _contract_rate(tiers, Decimal("500000")) == Decimal("2")
    assert _contract_rate(tiers, Decimal("999999")) == Decimal("2")
    assert _contract_rate(tiers, Decimal("1000000")) == Decimal("2")
    assert _contract_rate(tiers, Decimal("1000001")) == Decimal("3")


def test_itss_cert_level_tier():
    """测试4 c14：ITSS 三级及以上 2 分、四级 1 分（v1 参数压成 1 分的修复）。"""
    from app.engine.material_inventory import CertRecord, MaterialInventory
    from app.engine.facts import BidFacts

    rule = {
        "code": "c14", "name": "投标人综合实力-ITSS", "score_type": "count",
        "max_score": "2",
        "description": "投标人具有ITSS信息技术服务标准符合性证书（业务领域：运行维护），"
                       "四级得1分，三级及以上得2分。",
        "params": {"field": "certificates", "per_item": "1", "max_items": "1"},
    }
    pages = [{"document_id": 1, "page_no": 51, "source": "text",
              "text": "ITSS信息技术服务标准符合性证书 评估等级三级"}]
    def inv(level):
        return MaterialInventory(
            bidder_id=1, pages=pages, full_text="", facts=BidFacts(text=""),
            certs=[CertRecord(name="ITSS信息技术服务标准符合性证书",
                              normalized="ITSS", level=level, pages=[51])],
            cert_section_present=True,
        )
    plan = build_objective_plan(rule)
    assert plan is not None and plan.kind == "cert_level_tier"
    assert score_objective(rule, inv("三级")).score == Decimal("2")
    assert score_objective(rule, inv("四级")).score == Decimal("1")
    assert score_objective(rule, inv("")).score == Decimal("1")


def test_two_group_certification_and_qualification_levels():
    """测试2 c15 真科通形态（P2-2-C 分组语义）：体系 ①ISO9001 ②环境+职安
    合一项 → 2 项 1 分（缺信息技术服务认证）+ 电子与智能化贰级 0.5 +
    音视频壹级 1 = 2.5（人工 2.5）。"""
    from app.engine.material_inventory import CertRecord, MaterialInventory
    from app.engine.facts import BidFacts

    rule = {
        "code": "c15", "name": "投标人资质实力", "score_type": "count",
        "max_score": "4",
        "description": "（1）投标人具有ISO9001质量管理、环境管理及职业健康安全管理"
                       "体系认证、信息技术服务认证两项得1分，三项得2分。"
                       "（2）有效期内的电子与智能化工程专业承包贰级得0.5分，"
                       "壹级得1分；具有音视频集成工程能力证书贰级得0.5分，壹级得1分。",
        "params": {"field": "certificates"},
    }
    certs = [
        CertRecord(name="质量管理体系认证证书", normalized="ISO9001", backing=None),
        CertRecord(name="环境管理体系认证证书", normalized="ISO14001", backing=None),
        CertRecord(name="职业健康安全管理体系认证证书", normalized="ISO45001", backing=None),
        CertRecord(name="电子与智能化工程专业承包", normalized="电子与智能化",
                   level="二级", backing=None),
        CertRecord(name="音视频系统集成工程综合技术能力", normalized="音视频系统集成",
                   level="一级", backing=None),
    ]
    inventory = MaterialInventory(
        bidder_id=1, pages=[], full_text="", facts=BidFacts(text=""),
        certs=certs, cert_section_present=True,
    )
    plan = build_objective_plan(rule)
    assert plan is not None and plan.kind == "cert_level_sum"
    result = score_objective(rule, inventory)
    assert result is not None
    assert result.score == Decimal("2.50")


def test_cert_level_sum_system_grouped_not_flat():
    """P2-2-C：体系档按细则分组计数——三张体系证书（9001+14001+45001）是
    2 个计数项（环境+职安合一项）→1 分，不是 flat 3 张→2 分（过给 +1）。"""
    from app.engine.material_inventory import CertRecord, MaterialInventory
    from app.engine.facts import BidFacts

    rule = {
        "code": "c15", "name": "投标人资质实力", "score_type": "count",
        "max_score": "4",
        "description": "（1）投标人具有ISO9001质量管理、环境管理及职业健康安全管理"
                       "体系认证、信息技术服务认证两项得1分，三项得2分。"
                       "（2）有效期内的电子与智能化工程专业承包贰级得0.5分，"
                       "壹级得1分；具有音视频集成工程能力证书贰级得0.5分，壹级得1分。",
        "params": {"field": "certificates"},
    }
    certs = [
        CertRecord(name="质量管理体系认证证书", normalized="ISO9001", backing=None),
        CertRecord(name="环境管理体系认证证书", normalized="ISO14001", backing=None),
        CertRecord(name="职业健康安全管理体系认证证书", normalized="ISO45001", backing=None),
        CertRecord(name="电子与智能化工程专业承包", normalized="电子与智能化",
                   level="二级", backing=None),
    ]
    inventory = MaterialInventory(
        bidder_id=1, pages=[], full_text="", facts=BidFacts(text=""),
        certs=certs, cert_section_present=True,
    )
    result = score_objective(rule, inventory)
    assert result.score == Decimal("1.50")  # 体系 2 项→1 分 + 0.5

    # 三项齐全（加信息技术服务认证）→ 2 分
    certs.append(CertRecord(name="信息技术服务管理体系认证", normalized="ITSERVICE",
                            backing=None))
    inventory2 = MaterialInventory(
        bidder_id=1, pages=[], full_text="", facts=BidFacts(text=""),
        certs=certs, cert_section_present=True,
    )
    result2 = score_objective(rule, inventory2)
    assert result2.score == Decimal("2.50")  # 体系 3 项→2 分 + 0.5


# ---- P2-4（2026-12-07 执行方案 §2.2）金额档边界/单位校验 --------------------

def test_amount_bands_upper_inclusive_marker():
    """上界含等语义：「≤100万」1000000 落低档；「＜100万」1000000 落高档。"""
    text_le = (
        "50万元≤合同金额≤100万元的运维案例，每个得0.5分；"
        "合同金额超过100万元的运维案例，每个得1分。"
    )
    tiers = _amount_tiers(text_le)
    assert _contract_rate(tiers, Decimal("1000000")) == Decimal("0.5")  # ≤含本数

    text_lt = (
        "50万元≤合同金额＜100万元的运维案例，每个得0.5分；"
        "合同金额≥100万元的运维案例，每个得1分。"
    )
    tiers2 = _amount_tiers(text_lt)
    assert _contract_rate(tiers2, Decimal("1000000")) == Decimal("1")  # ＜不含


def test_ensure_yuan_amount_heals_wan_values():
    """万元错位自愈（双闸）：94.976（万当元）→ 949760；真值/真小额不误抬。"""
    from app.engine.objective_fastpath import _ensure_yuan_amount

    tiers = [{"min_amount_yuan": "500000", "per_item": "0.5"},
             {"min_amount_yuan": "1000000", "per_item": "1"}]
    # ① 万值当元 → 自愈进档
    assert _ensure_yuan_amount(Decimal("94.976"), tiers) == Decimal("949760")
    # ② 真值（≥1万）不动
    assert _ensure_yuan_amount(Decimal("949760"), tiers) == Decimal("949760")
    # ③ 真小额（×10000 仍落档位量级外）不误抬
    assert _ensure_yuan_amount(Decimal("5"), tiers) == Decimal("5")
    # ④ 空值/无档不抬
    assert _ensure_yuan_amount(None, tiers) is None
    assert _ensure_yuan_amount(Decimal("94.976"), []) == Decimal("94.976")


def test_fallback_tier_gt_boundary_inclusive_cap():
    """回退解析器「超Y万」不含本数、上一档封顶含门槛——100万整落低档。"""
    from app.engine.objective_fastpath import _amount_tiers

    # 分号把金额与得分切开 → 主路径解析不出、走旧 tier 正则回退
    text = "合同金额50万元以上;每个得2分;合同金额超100万元;每个得3分"
    tiers = _amount_tiers(text)
    assert len(tiers) == 2
    assert _contract_rate(tiers, Decimal("999999")) == Decimal("2")
    assert _contract_rate(tiers, Decimal("1000000")) == Decimal("2")   # 「超」不含 → 低档封顶
    assert _contract_rate(tiers, Decimal("1000001")) == Decimal("3")
