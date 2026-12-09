# -*- coding: utf-8 -*-
"""facts→score_count 重算适配器契约测试（2026-11-25 翻案通道收口 → 2026-12-01 宽口径）。

红线锁定：owner_proof/业主证明绝不映射 work_proof；cert_section_present 三态
直传（盲态 None 不得压成 False 清零）；type_eligible 恒 bool 不 raise；
宽口径 R1-R4（2026-12-01）：材料缺口/确认缺（False）只作完整度标注不剔除，
描述即计入并标「仅见描述未见原件」，0 分必须带终态 zero_reason；
无法构造 → None（安全态）。
"""
from __future__ import annotations

from decimal import Decimal

from app.engine.facts import BidFacts
from app.engine.material_inventory import (
    CertRecord, ContractRecord, MaterialInventory, PersonRecord,
)
from app.engine.vl_rescore import rescore_from_merged_facts


def _inv(contracts=None, certs=None, persons=None, audit=None,
         cert_backing=None, cert_present=False, text="", pages=None):
    return MaterialInventory(
        bidder_id=1, pages=pages if pages is not None else [],
        full_text=text, facts=BidFacts(text=text),
        contracts=contracts or [], certs=certs or [], persons=persons or [],
        cert_section_present=cert_present, cert_backing=cert_backing or {},
        audit=audit or {}, performance_section_found=True,
    )


def _readable_page(no: int, text: str) -> dict:
    """原生可读页（非扫描/补读/大图/短文字层）——判「确认缺」的前提。"""
    return {"page_no": no, "text": text, "source": "text",
            "embedded_image_ratio": 0.0, "unreadable": False}


CRIT_CERT = {
    "score_type": "count", "name": "投标人认证及资质情况—管理体系认证",
    "max_score": "3",
    "params": {"field": "certificates", "per_item": "1", "max_items": "3"},
    "description": "每提供一项有效期内的认证证书得1分，最高3分。",
    "required_artifacts": "证书复印件及查询结果截图",
}

CRIT_CMMI = {
    "score_type": "count", "name": "投标人认证及资质情况—CMMI/CSMM 认证",
    "max_score": "2",
    "params": {"field": "cmmi", "per_item": "2", "max_items": "1"},
    "description": "具有有效期内 CMMI 认证二级及以上得 2 分。",
}

CRIT_PERSON = {
    "code": "c48", "score_type": "count", "name": "项目团队—项目负责人业绩",
    "max_score": "4",
    "description": ("项目负责人具有五年及以上工作经验，且作为项目负责人具有类似系统"
                    "运维项目实施/服务经验，每案例2分，最高4分。【证明材料】须提供"
                    "业绩证明材料、工作经验证明及社保证明，未提供的不得分。"),
    "params": {"person_scope": "leader", "field": "performance", "per_item": "2",
               "max_items": "2"},
}


def _cert(name, backing=True, pages=None):
    from app.engine.objective import normalize_cert

    return CertRecord(name=name, normalized=normalize_cert(name),
                      pages=list(pages or [10]), backing=backing)


# ---- 证书格（c44/c45）-------------------------------------------------------

def test_rescore_cert_counts_with_backing() -> None:
    inv = _inv(certs=[_cert("ISO9001"), _cert("ISO27001"), _cert("ISO20000")],
               audit={"cert_section_state": None})
    res = rescore_from_merged_facts(CRIT_CERT, inv)
    assert res is not None
    assert res.score == Decimal("3.00"), "三本证书复印件（backing=True）照计"
    assert res.zero_reason is None


def test_rescore_cert_blind_section_counts_with_concern() -> None:
    """盲态（截图节不可读 None）→ 照计+疑问，不得压成 False 清零（run155 教训）。"""
    inv = _inv(certs=[_cert("ISO9001")], audit={"cert_section_state": None})
    res = rescore_from_merged_facts(CRIT_CERT, inv)
    assert res.score == Decimal("1.00")
    assert "截图节不可读" in (res.detail or ""), res.detail


def test_rescore_cert_confirmed_no_screenshot_clears_iso() -> None:
    """红线：截图节确认无（False）→ ISO 清零（细则'须提供查询结果截图'）。

    前提=证书节全部原生可读（机器确实看过了）；A-2 起无页/扫描页不再算「看过」。
    """
    pages = [_readable_page(10, "第九章 投标人相关资质文件\nISO9001 质量管理体系认证证书"
                                "\n证书编号 17421Q21885R1S\n有效期至 2027-09-06\n"
                                "本页为证书复印件，加盖投标人公章。")]
    inv = _inv(certs=[_cert("ISO9001")], audit={"cert_section_state": False}, pages=pages)
    res = rescore_from_merged_facts(CRIT_CERT, inv)
    assert res.score == 0
    assert res.complete
    assert res.facts["score_verified_only"] == "0.00"


def test_rescore_cert_never_confirms_absence_when_scan_pages_unread() -> None:
    """A-2（2026-12-09，run1 诚道 c12 实证）：机器可见性不完备不得判「确认缺失」。

    PDF p46 是「全国认证认可信息公共服务平台」ISO9001 查询截图（已内存渲染
    核验、有公章），文字层仅「第45页」——文字层检索找不到查询页就判
    confirmed_absent，at_confirmed_zero 随即提前 break 跳过全部视觉核验 →
    0 分（人工 3 分）。扫描/补读页看不见 ≠ 材料不存在，须交恢复链继续读。
    """
    scan_page = {"page_no": 46, "text": "第45页", "source": "text",
                 "unreadable": True, "requires_vision": True,
                 "embedded_image_ratio": 0.9}
    inv = MaterialInventory(
        bidder_id=1, pages=[scan_page], full_text="", facts=BidFacts(text=""),
        certs=[_cert("ISO9001")], contracts=[], persons=[],
        cert_section_present=False, cert_backing={},
        audit={"cert_section_state": False},
        performance_section_found=True,
    )
    res = rescore_from_merged_facts(CRIT_CERT, inv)

    assert res is not None
    assert res.zero_reason != "confirmed_absent", "有未核验扫描页时不得判确认缺失"
    assert res.complete is False, "须交恢复链继续读，不得终态"


def test_rescore_cert_short_text_page_counts_as_unverified() -> None:
    """文字层只剩页码/页眉的页同样不可见，不得用来证明「未提供」。"""
    thin_page = {"page_no": 7, "text": "第6页", "source": "text",
                 "embedded_image_ratio": 0.0}
    inv = MaterialInventory(
        bidder_id=1, pages=[thin_page], full_text="", facts=BidFacts(text=""),
        certs=[_cert("ISO9001")], contracts=[], persons=[],
        cert_section_present=False, cert_backing={},
        audit={"cert_section_state": False},
        performance_section_found=True,
    )
    res = rescore_from_merged_facts(CRIT_CERT, inv)
    assert res.zero_reason != "confirmed_absent"
    assert res.complete is False


def test_rescore_cert_uses_deterministic_query_hit_without_ocr_seal_word() -> None:
    rule = {
        **CRIT_CERT,
        "description": ("ISO9001、ISO27001、ISO20000每项1分；须提供证书复印件并"
                        "提供全国认证认可信息公共服务平台 cx.cnca.cn 查询结果截图。"),
    }
    pages = [{"document_id": 1, "page_no": page, "text": (
        "全国认证认可信息公共服务平台 证书详情页 "
        f"证书编号 00{page} 认证项目 {family}"
    )} for page, family in ((2, "ISO9001"), (4, "ISO27001"), (6, "ISO20000"))]
    inv = _inv(
        certs=[_cert("ISO9001", pages=[1]), _cert("ISO27001", pages=[3]),
               _cert("ISO20000", pages=[5])],
        audit={"cert_section_state": True}, cert_present=True, text="",
    )
    inv.pages = pages
    res = rescore_from_merged_facts(rule, inv)
    assert res is not None
    assert res.score == Decimal("3.00"), res.detail
    assert res.complete is True


def test_rescore_cert_screenshot_true_upgrades() -> None:
    """VL has_query_screenshot=true 升级 cert_section_present=True → 计入无疑。"""
    inv = _inv(certs=[_cert("ISO9001")], audit={"cert_section_state": None},
               cert_present=True)
    res = rescore_from_merged_facts(CRIT_CERT, inv)
    assert res.score == Decimal("1.00")
    assert "截图节不可读" not in (res.detail or "")


def test_rescore_cmmi_from_record_backing() -> None:
    inv = _inv(certs=[_cert("CMMI 三级")], audit={"cert_section_state": None})
    res = rescore_from_merged_facts(CRIT_CMMI, inv)
    assert res is not None
    assert res.score == Decimal("2.00")


def test_rescore_cmmi_binds_visual_maturity_certificate_to_its_published_record() -> None:
    proof = CertRecord(name="CMMI", normalized="CMMI", level="3", backing=True, pages=[67],
                       document_id=1, appraisal_id="64122")
    lookup = CertRecord(name="CMMI", normalized="CMMI", valid_from="2023-03-24", valid_until="2026-03-24",
                        backing=False, pages=[69], document_id=1, appraisal_id="64122", appraisal_is_lookup=True)
    rule = {**CRIT_CMMI, "params": {
        **CRIT_CMMI["params"], "cert_min_level": 2, "cert_require_current": True,
        "cert_reference_date": "2025-11-19",
    }}

    result = rescore_from_merged_facts(rule, _inv(certs=[proof, lookup]))

    assert result is not None and result.complete
    assert result.score == Decimal("2.00")
    assert result.facts["certificate_details"][0]["appraisal_lookup_pages"] == [69]


def test_rescore_cmmi_accepts_source_maturity_level_string() -> None:
    from app.engine.vl_facts import merge_vl_facts
    from app.engine.vl_fallback import VlFact, _sanitize_facts

    rule = {**CRIT_CMMI, "params": {
        **CRIT_CMMI["params"], "cert_min_level": 2, "cert_require_current": True,
        "cert_reference_date": "2025-11-19",
    }}
    source = {"document_id": 70, "page_no": 67}
    fact = VlFact(
        kind="certificate", name="CMMI Maturity Level 3", cert_level="CMMI Maturity Level 3",
        has_cert_proof=True, has_seal=True, valid_until="2026-03-24",
        evidence=[{**source, "observation": "证书复印件，Appraisal Expiration Date 24th Mar 2026，盖红色公章"}],
    )
    sanitized, dropped = _sanitize_facts([fact], [source])

    assert not dropped
    result = rescore_from_merged_facts(rule, merge_vl_facts(_inv(), sanitized))

    assert result is not None and result.complete
    assert result.score == Decimal("2.00")
    assert result.facts["certificate_details"][0]["page_no"] == 67


# ---- person_scope 业绩格（c48/c49）------------------------------------------

def _person_case_inv(**state):
    rec = ContractRecord(
        name="某平台运维服务项目", amount_yuan=Decimal("700000"),
        signed_date="2024-03-01", pages=[1, 2],
        materials={"contract": [1]}, materials_state={"contract": True, "seal": True},
        person_names=["杨祥海"],
        person_states={"work_proof": True, "experience_proof": True,
                       "social_security": True},
        project_type="运维服务", source="vl")
    for k, v in (state or {}).items():
        if k == "person_states":
            rec.person_states.update(v)
        else:
            setattr(rec, k, v)
    persons = [PersonRecord(name="杨祥海", role="项目负责人", pages=[9])]
    return _inv(contracts=[rec], persons=persons)


def test_rescore_person_cases_scores_with_full_chain() -> None:
    res = rescore_from_merged_facts(CRIT_PERSON, _person_case_inv())
    assert res is not None
    assert res.score == Decimal("2.00"), f"全链案例应计 2 分：{res.detail}"
    assert res.zero_reason is None


def test_rescore_person_missing_work_proof_scores_with_description_annotation() -> None:
    """宽口径 R1（2026-12-01）：业绩证明缺（含仅业主证明）但案例有描述 →
    全额计入并标「仅见描述未见原件」，不再判 0。"""
    inv = _person_case_inv(person_states={"work_proof": None,
                                          "experience_proof": None,
                                          "social_security": None})
    inv.contracts[0].materials["owner_proof"] = [5]
    res = rescore_from_merged_facts(CRIT_PERSON, inv)
    assert res is not None
    assert res.score == Decimal("2.00"), f"描述证据宽口径计入：{res.detail}"
    assert "仅见描述未见原件" in res.detail, res.detail
    assert res.zero_reason is None
    assert res.verdict == "pass"
    assert res.facts["score_verified_only"] is None, "双分值退役"
    assert res.facts["unverified_score_included"] is True, "缺口只进审计"


def test_rescore_person_partial_chain_scores_with_material_note() -> None:
    """宽口径：部分材料（仅 work_proof 齐）→ 全额计入 +「部分材料」标注，
    不再因经验证明/社保未闭合挂起归零。"""
    inv = _person_case_inv(person_states={"work_proof": True,
                                          "experience_proof": None,
                                          "social_security": None})
    res = rescore_from_merged_facts(CRIT_PERSON, inv)
    assert res is not None
    assert res.score == Decimal("2.00"), res.detail
    assert "部分材料" in res.detail, res.detail
    assert res.zero_reason is None
    assert res.verdict == "pass"
    assert res.facts["unverified_score_included"] is True


def test_rescore_person_confirmed_missing_only_annotates() -> None:
    """宽口径 R1：确认缺（False）不再阻计——只进 gap 标注（部分材料），照常全额计入。"""
    inv = _person_case_inv(person_states={"work_proof": True,
                                          "experience_proof": True,
                                          "social_security": False})
    res = rescore_from_merged_facts(CRIT_PERSON, inv)
    assert res is not None
    assert res.score == Decimal("2.00"), f"确认缺只标注不阻计：{res.detail}"
    assert "部分材料" in res.detail, res.detail
    assert res.zero_reason is None
    assert res.verdict == "pass"


def test_rescore_onsite_member_proof_is_bound_to_each_person_and_capped():
    criterion = {
        "score_type": "count", "name": "驻场工程师业绩", "max_score": "6",
        "description": "驻场工程师每个案例得1.5分，每人最高3分。",
        "required_evidence": "合同中体现人员，否则须提供业主证明，并提供近六个月社会保险缴纳证明。",
        "params": {"field": "performance", "person_scope": "member", "per_item": "1.5", "max_items": 4},
    }
    people = [PersonRecord("张三", role="项目负责人", social_months=12),
              PersonRecord("李四", role="驻场运维工程师", social_months=12),
              PersonRecord("王五", role="驻场运维工程师", social_months=5)]
    proofs = {name: {"owner_proof": True} for name in ("张三", "李四", "王五")}
    records = [ContractRecord(f"某平台独立运维服务项目{i}", Decimal("700000"),
                              materials_state={"contract": True}, person_names=list(proofs), person_proofs=proofs)
               for i in range(3)]
    inventory = _inv(contracts=records + [records[0]], persons=people)
    assert rescore_from_merged_facts(criterion, inventory).score == Decimal("6")
    people[2].social_months = 12
    assert rescore_from_merged_facts(criterion, inventory).score == Decimal("6")
    stamped_rule = {**criterion, "required_evidence": criterion["required_evidence"] + "业绩证明复印件加盖公章。"}
    # 宽口径：缺盖章 → work_proof 降 None，但其余链（姓名体现/社保）在 + 描述
    # 证据 → 部分材料照常全额计入并标注，不再整体清零。
    stamped = rescore_from_merged_facts(stamped_rule, inventory)
    assert stamped is not None
    assert stamped.score == Decimal("6"), f"缺盖章只标注不阻计：{stamped.detail}"
    assert "部分材料" in stamped.detail, stamped.detail
    for record in records:
        record.materials_state["seal"] = True
    sealed = rescore_from_merged_facts(stamped_rule, inventory)
    assert sealed is not None
    assert sealed.score == Decimal("6")
    assert "材料齐全" in sealed.detail, sealed.detail


def test_person_section_count_does_not_attach_unlinked_contracts() -> None:
    criterion = {
        "score_type": "count", "name": "项目负责人业绩", "max_score": "4",
        "description": "项目负责人每个类似系统运维项目实施/服务案例得2分，最高4分。"
                       "业绩证明须反映项目负责人姓名，并提供五年以上工作经验证明和近六个月社保。",
        "params": {"field": "performance", "person_scope": "leader",
                   "per_item": "2", "max_items": 2},
    }
    person = PersonRecord(name="杨祥海", role="项目负责人", years=Decimal("12"),
                          social_months=12, pages=[9])
    linked = ContractRecord(
        name="某平台运维服务项目A", amount_yuan=Decimal("700000"),
        materials={"contract": [1]}, materials_state={"contract": True},
        person_names=["杨祥海"], project_type="运维服务",
        person_states={"work_proof": True, "experience_proof": True,
                       "social_security": True},
    )
    unlinked = ContractRecord(
        name="某平台运维服务项目B", amount_yuan=Decimal("800000"),
        materials={"contract": [2]}, materials_state={"contract": True},
        project_type="运维服务",
    )
    inventory = _inv(contracts=[linked, unlinked], persons=[person])
    inventory.pages = [{"document_id": 1, "page_no": 9, "text": (
        "项目负责人杨祥海曾担任以下项目的项目经理，两个类似项目经验证明。"
    )}]
    result = rescore_from_merged_facts(criterion, inventory)
    assert result is not None
    assert result.score == Decimal("2.00"), result.detail


def test_social_security_coverage_uses_named_rows_and_respects_latest_gap():
    from app.engine.material_inventory import _overlay_social_security
    from app.engine.vl_facts import merge_vl_facts

    member = PersonRecord("张三", role="驻场运维工程师")
    other = PersonRecord("李四", role="驻场运维工程师")
    reported = {"document_id": 1, "page_no": 1, "text": (
        "社会保险参保证明（单位专用）\n2024年12月 2025年11月，该单位参保人员信息如下\n"
        "1\n张三\n110101198112120001\n202412 202509\n10\n"
        "2\n张三\n110101198112120001\n202511 202511\n1\n"
        "3\n李四\n110101198112120002\n202506 202511\n6\n")}
    _overlay_social_security([member, other], [reported])
    assert member.social_months == 1
    assert other.social_months == 6
    inventory = _inv(persons=[member, other])
    visual = {"kind": "person", "name": "张三", "social_security_months": 12,
              "evidence": [{"document_id": 1, "page_no": 1, "observation": "张三出现在社保清单"}]}
    assert merge_vl_facts(inventory, [visual]).persons[0].social_months == 1


def test_leader_recent_five_month_social_window_meets_human_rule():
    from app.engine.material_inventory import _overlay_social_security

    inventory = _person_case_inv()
    _overlay_social_security(inventory.persons, [{"text": (
        "社会保险参保证明（单位专用） 2025年05月 - 2025年10月，该单位参保人员信息如下\n"
        "1\n杨祥海\n110101198112120001\n202505 - 202509\n5\n")}])
    criterion = {**CRIT_PERSON, "required_evidence": (
        "须提供业绩证明材料、具有五年及以上工作经验证明及近六个月社保缴纳证明。")}
    assert inventory.persons[0].social_months == 5
    assert rescore_from_merged_facts(criterion, inventory).score == Decimal("2.00")


def test_cmmi_field_inference_beats_generic_cert_kw() -> None:
    """CMMI/CSMM 是具体证书名（cmmi 专属分支），不得落到 certificates
    （否则任何证书都给分——2026-11-25 c45 实证的放水面）。"""
    from app.engine.objective import _infer_count_field
    from app.rules.check_infer import classify_scoring_form

    crit = {"name": "投标人认证及资质情况—CMMI/CSMM 认证",
            "description": "具有有效期内CMMI认证二级或CSMM认证二级及以上得2分。"}
    assert _infer_count_field(crit) == "cmmi"
    form = classify_scoring_form(crit["name"] + "\n" + crit["description"])
    assert form is not None and form[1].get("field") == "cmmi", form


def test_rescore_person_type_eligible_never_none() -> None:
    """type_eligible 恒 bool（None→True 保留+疑问）——managed raise 不触发。"""
    inv = _person_case_inv(project_type=None)  # 名称含"运维服务"→True
    res = rescore_from_merged_facts(CRIT_PERSON, inv)
    assert res is not None and res.score == Decimal("2.00")
    # 明确非运维 → 剔除
    inv2 = _person_case_inv(project_type=None)
    inv2.contracts[0].name = "某网络系统建设项目"
    res2 = rescore_from_merged_facts(CRIT_PERSON, inv2)
    assert res2 is not None and res2.score == 0


def test_rescore_person_amount_tier_prefilters_no_raise() -> None:
    """managed 金额档：无金额案例预滤（防 raise），有金额照档计。"""
    crit = dict(CRIT_PERSON)
    crit["params"] = dict(CRIT_PERSON["params"], min_amount_yuan="500000",
                          tiers=[{"min_amount_yuan": "500000", "per_item": "2"}])
    inv = _person_case_inv()
    rec2 = ContractRecord(name="某运维项目B", pages=[3],
                          person_names=["杨祥海"],
                          person_states={"work_proof": True, "experience_proof": True,
                                         "social_security": True},
                          materials_state={"contract": True}, source="vl")
    inv.contracts.append(rec2)  # 无金额 → 预滤
    res = rescore_from_merged_facts(crit, inv)
    assert res is not None
    assert res.score > 0, res.detail
    assert "无可核验金额" in (res.detail or "")


def test_rescore_uncovered_shape_returns_none() -> None:
    crit = {"score_type": "count", "name": "承诺响应时间", "max_score": "4",
            "params": {"engine": "value_tier", "field": "response_hours"}}
    assert rescore_from_merged_facts(crit, _inv()) is None
    # 人员级证书格不硬算
    crit2 = {"score_type": "count", "name": "人员证书", "max_score": "2",
             "params": {"person_scope": "member", "field": "certificates"}}
    assert rescore_from_merged_facts(crit2, _inv()) is None


def test_rescore_mixed_tiers_degrades_without_managed() -> None:
    """档位混杂 raise → 降级非 managed 重试（不带 verified_facts）。"""
    crit = dict(CRIT_PERSON)
    crit["params"] = dict(CRIT_PERSON["params"],
                          tiers=[{"min_count": "2", "score": "1"},
                                 {"min_amount_yuan": "500000", "per_item": "1"}])
    res = rescore_from_merged_facts(crit, _person_case_inv())
    assert res is not None, "降级重试仍应给出结论"


CRIT_CERT_PLATFORM = {
    "score_type": "count", "name": "投标人认证及资质情况",
    "max_score": "4",
    "params": {"field": "certificates", "per_item": "1", "max_items": "4"},
    "description": (
        "（1）投标人具有有效期内的ISO9001质量管理体系认证、ISO27001信息安全管理"
        "体系认证、ISO20000信息技术服务管理体系认证证书的，每项得1分。最高得3分。"
        "（2）具有有效期内CMMI认证二级及以上证书的得1分。【证明材料】以上资质均提供"
        "有效证书复印件并加盖公章，其中第（1）项中的管理体系认证还需提供全国认证认可"
        "信息公共服务平台http://cx.cnca.cn/查询结果截图并加盖公章，未按要求提供不得分。"
    ),
    "required_artifacts": "证书复印件及查询结果截图",
}


def test_cert_cmmi_counts_without_platform_screenshot() -> None:
    """CMMI 只需证书复印件（细则未要求 CNCA 截图）；ISO 三体系需截图。"""
    inv = MaterialInventory(
        bidder_id=1,
        pages=[{"document_id": 1, "page_no": 10,
                "text": "认证项目：质量管理体系认证 全国认证认可信息公共服务平台 查询结果截图"}],
        full_text="", facts=BidFacts(text=""),
        certs=[_cert("ISO9001"), _cert("ISO27001"), _cert("ISO20000"), _cert("CMMI")],
        cert_section_present=True, audit={"cert_section_state": True},
    )
    res = rescore_from_merged_facts(CRIT_CERT_PLATFORM, inv)
    assert res is not None
    assert res.score == Decimal("4.00"), res.detail


def test_cert_iso_without_platform_screenshot_but_cmmi_counts() -> None:
    """无查询截图的 ISO 不计（未按要求提供不得分）；CMMI 照计 1 分。"""
    inv = MaterialInventory(
        bidder_id=1, pages=[], full_text="", facts=BidFacts(text=""),
        certs=[_cert("ISO9001"), _cert("ISO27001"), _cert("ISO20000"), _cert("CMMI")],
        cert_section_present=True, audit={"cert_section_state": True},
    )
    res = rescore_from_merged_facts(CRIT_CERT_PLATFORM, inv)
    assert res is not None
    assert res.score == Decimal("1.00"), res.detail
    assert "CMMI" in res.detail
