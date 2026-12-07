# -*- coding: utf-8 -*-
"""P1-1 VL 人员证书写回（2026-12-07 执行方案 §2.1）。

护栏锁定：
① 证书名过 _CERT_TOKENS 白名单（表格解析同词表）；
② 姓名 + 证书必须同一条页级观察（同页，防跨页拼接）；
③ 观察含否定语境（未见/无/未提供…）不写；
④ BID_EVAL_VL_PERSON_CERT_WRITEBACK=0 一键关闭；
⑤ 只升不降：已有表格来源不被 vl 覆盖；派生副本不污染共享缓存。
"""
from __future__ import annotations

from app.engine.facts import BidFacts
from app.engine.material_inventory import MaterialInventory, PersonRecord
from app.engine.vl_facts import _cert_negated, merge_vl_facts


def _inv(persons=None):  # noqa: ANN001, ANN202
    return MaterialInventory(
        bidder_id=1, pages=[], full_text="", facts=BidFacts(text=""),
        persons=list(persons or []),
    )


def _person_fact(name, observation, *, page=9, cert_proof=True):  # noqa: ANN001
    fact = {
        "kind": "person", "name": name,
        "evidence": [{"document_id": 1, "page_no": page, "observation": observation}],
    }
    if cert_proof is not None:
        fact["has_cert_proof"] = cert_proof
    return fact


# ---- 正向 ---------------------------------------------------------------

def test_writeback_whitelisted_cert_same_page() -> None:
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _person_fact("张三", "第9页：张三的PMP证书复印件，编号P-123"),
    ])
    person = out.persons[0]
    assert person.certs == ["PMP"]
    assert person.cert_proofs["PMP"] == "vl:p9"


def test_writeback_creates_person_when_missing() -> None:
    out = merge_vl_facts(_inv(), [
        _person_fact("李四", "第3页：李四持有HCCDP证书，华为认证"),
    ])
    assert len(out.persons) == 1
    assert "HCCDP" in out.persons[0].certs


def test_writeback_cloud_family_tokens() -> None:
    inv = _inv([PersonRecord(name="王五")])
    out = merge_vl_facts(inv, [
        _person_fact("王五", "第12页：王五的阿里云ACP认证证书复印件"),
    ])
    certs = out.persons[0].certs
    assert "阿里云" in certs and "ACP" in certs


# ---- 反向桩（护栏） ------------------------------------------------------

def test_no_writeback_when_cert_proof_not_true() -> None:
    """has_cert_proof=null（看不清）→ 不写回。"""
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _person_fact("张三", "第9页：张三的PMP证书复印件", cert_proof=None),
    ])
    assert out.persons[0].certs == []


def test_no_writeback_without_person_name_in_observation() -> None:
    """护栏②：证书观察里没有该姓名（跨页拼接形态）→ 不写回。"""
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _person_fact("张三", "第9页：某人员的PMP证书复印件，编号P-123"),
    ])
    assert out.persons[0].certs == []


def test_no_writeback_on_negated_observation() -> None:
    """护栏③：观察说「未见PMP证书」→ 不写回。"""
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _person_fact("张三", "第9页：未见张三的PMP证书"),
    ])
    assert out.persons[0].certs == []


def test_negation_does_not_cross_punctuation() -> None:
    """「未见发票，持有PMP」不误伤 PMP。"""
    assert _cert_negated("未见发票，持有PMP证书", "PMP") is False
    assert _cert_negated("未见PMP证书", "PMP") is True
    assert _cert_negated("PMP证书未见", "PMP") is True


def test_no_writeback_when_token_not_whitelisted() -> None:
    """护栏①：非白名单词表的证书名（如「荣誉证书」泛词）不写回。"""
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _person_fact("张三", "第9页：张三的荣誉证书复印件"),
    ])
    assert out.persons[0].certs == []


def test_switch_off_disables_writeback(monkeypatch) -> None:
    monkeypatch.setenv("BID_EVAL_VL_PERSON_CERT_WRITEBACK", "0")
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _person_fact("张三", "第9页：张三的PMP证书复印件"),
    ])
    assert out.persons[0].certs == []


# ---- P1-3 年限 N+ 年形态 -------------------------------------------------

def test_years_n_plus_form_parsed() -> None:
    """「10+年」「10＋年」取 N 下界（旧正则整串解析失败 → None）。"""
    for raw, expect in (("10+年", 10), ("10＋年", 10), ("8年以上", 8),
                        ("十余年", 10), ("12年", 12)):
        out = merge_vl_facts(_inv([PersonRecord(name="张三")]), [{
            "kind": "person", "name": "张三", "person_years": raw,
            "evidence": [{"document_id": 1, "page_no": 1,
                          "observation": f"张三 {raw}工作经验"}],
        }])
        assert out.persons[0].years is not None, raw
        assert float(out.persons[0].years) == expect, raw


def test_years_garbage_stays_none() -> None:
    out = merge_vl_facts(_inv([PersonRecord(name="张三")]), [{
        "kind": "person", "name": "张三", "person_years": "长期",
        "evidence": [{"document_id": 1, "page_no": 1,
                      "observation": "张三 长期从事运维工作"}],
    }])
    assert out.persons[0].years is None


def test_years_requires_name_in_observation() -> None:
    """P1-3 护栏：观察里没有该姓名 → 年限不落（防跨页错挂）。"""
    out = merge_vl_facts(_inv([PersonRecord(name="张三")]), [{
        "kind": "person", "name": "张三", "person_years": "10+年",
        "evidence": [{"document_id": 1, "page_no": 1,
                      "observation": "某人员 10+年工作经验"}],
    }])
    assert out.persons[0].years is None


def test_new_person_years_source_marked_vl() -> None:
    """新建人员的 years_source 溯源 vl（旧路径漏设为空串）。"""
    out = merge_vl_facts(_inv(), [{
        "kind": "person", "name": "李四", "person_years": "8+年",
        "evidence": [{"document_id": 1, "page_no": 1,
                      "observation": "李四 8+年工作经验"}],
    }])
    person = out.persons[0]
    assert float(person.years) == 8
    assert person.years_source == "vl"


# ---- P1-2 社保三态 -------------------------------------------------------

def _social_fact(name, observation, months, *, page=9):  # noqa: ANN001
    fact = {
        "kind": "person", "name": name, "social_security_months": months,
        "evidence": [{"document_id": 1, "page_no": page, "observation": observation}],
    }
    return fact


def test_social_months_ge_6_sets_true() -> None:
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _social_fact("张三", "第9页：张三202401至202412累计缴费12个月", 12),
    ])
    person = out.persons[0]
    assert person.social_months == 12
    assert person.social_security is True


def test_social_months_below_6_keeps_flag_none() -> None:
    """P1-2：months<6 只记事实月份，flag 不置 True（防 verified_social 被低月骗过）。"""
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _social_fact("张三", "第9页：张三202401至202403累计缴费3个月", 3),
    ])
    person = out.persons[0]
    assert person.social_months == 3
    assert person.social_security is None


def test_social_requires_name_and_keyword_in_observation() -> None:
    """观察校验锁死：缺姓名或缺社保字样 → months 丢弃（不落库）。"""
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _social_fact("张三", "第9页：某人202401至202412累计缴费12个月", 12),
    ])
    assert out.persons[0].social_months is None
    out2 = merge_vl_facts(_inv([PersonRecord(name="张三")]), [
        _social_fact("张三", "第9页：张三在职证明，累计工龄12个月", 12),
    ])
    assert out2.persons[0].social_months is None


def test_existing_true_not_downgraded_by_low_months() -> None:
    """只升不降：已有 True（单位汇总页）不得被 VL 低月 months 降级。"""
    inv = _inv([PersonRecord(name="张三", social_security=True)])
    out = merge_vl_facts(inv, [
        _social_fact("张三", "第9页：张三202401至202403累计缴费3个月", 3),
    ])
    person = out.persons[0]
    assert person.social_security is True
    assert person.social_months is None  # 低月不覆盖，months 优先级会降级 True


def test_register_months_not_overwritten_by_vl() -> None:
    """注册表算出的 social_months_from_register 不被 VL 覆盖。"""
    inv = _inv([PersonRecord(name="张三", social_months=10,
                             social_months_from_register=True,
                             social_security=True)])
    out = merge_vl_facts(inv, [
        _social_fact("张三", "第9页：张三202401至202412累计缴费12个月", 12),
    ])
    person = out.persons[0]
    assert person.social_months == 10
    assert person.social_security is True


# ---- P1-4 人员证明旗标 → 合同侧 -------------------------------------------

def _contract_inv():  # noqa: ANN201
    from app.engine.material_inventory import ContractRecord
    from decimal import Decimal
    rec = ContractRecord(name="某运维项目", amount_yuan=Decimal("1000000"),
                         pages=[1], person_names=["张三"])
    return _inv_contracts([rec])


def _inv_contracts(contracts):  # noqa: ANN001
    return MaterialInventory(
        bidder_id=1, pages=[], full_text="", facts=BidFacts(text=""),
        contracts=contracts,
    )


def test_person_proof_flags_propagate_to_contract() -> None:
    """has_work_proof 等旗标 → 所在合同 person_states/person_proofs（P1-4）。"""
    out = merge_vl_facts(_contract_inv(), [{
        "kind": "person", "name": "张三", "has_work_proof": True,
        "has_experience_proof": True,
        "evidence": [{"document_id": 1, "page_no": 9,
                      "observation": "第9页：张三的业绩证明，合同金额100万"}],
    }])
    rec = out.contracts[0]
    assert rec.person_states["work_proof"] is True
    assert rec.person_states["experience_proof"] is True
    assert rec.person_proofs["张三"]["work_proof"] is True


def test_person_proof_requires_name_in_observation() -> None:
    """护栏①：观察里没有姓名 → 不传播。"""
    out = merge_vl_facts(_contract_inv(), [{
        "kind": "person", "name": "张三", "has_work_proof": True,
        "evidence": [{"document_id": 1, "page_no": 9,
                      "observation": "第9页：某人员的业绩证明"}],
    }])
    rec = out.contracts[0]
    assert "work_proof" not in rec.person_states
    assert rec.person_proofs == {}


def test_person_proof_only_attaches_to_named_contract() -> None:
    """护栏④：只挂 person_names 已含该人的合同，不建新记录。"""
    from app.engine.material_inventory import ContractRecord
    from decimal import Decimal
    other = ContractRecord(name="另一项目", amount_yuan=Decimal("500000"),
                           pages=[2], person_names=["李四"])
    out = merge_vl_facts(_inv_contracts([other]), [{
        "kind": "person", "name": "张三", "has_work_proof": True,
        "evidence": [{"document_id": 1, "page_no": 9,
                      "observation": "第9页：张三的业绩证明"}],
    }])
    assert len(out.contracts) == 1  # 不建新记录
    assert out.contracts[0].person_proofs == {}


def test_person_proof_never_writes_false() -> None:
    """护栏②：只写 True 不写 False（只升不降）。"""
    from app.engine.material_inventory import ContractRecord
    from decimal import Decimal
    rec = ContractRecord(name="某运维项目", amount_yuan=Decimal("1000000"),
                         pages=[1], person_names=["张三"],
                         person_states={"work_proof": False})
    out = merge_vl_facts(_inv_contracts([rec]), [{
        "kind": "person", "name": "张三",
        "evidence": [{"document_id": 1, "page_no": 9,
                      "observation": "第9页：张三的材料"}],  # 无任何旗标
    }])
    assert out.contracts[0].person_states["work_proof"] is False  # 不被改写
    # 有旗标时翻 True（VL 图上确认，翻案语义）
    out2 = merge_vl_facts(_inv_contracts([ContractRecord(
        name="某运维项目", amount_yuan=Decimal("1000000"), pages=[1],
        person_names=["张三"], person_states={"work_proof": False})]), [{
        "kind": "person", "name": "张三", "has_work_proof": True,
        "evidence": [{"document_id": 1, "page_no": 9,
                      "observation": "第9页：张三的业绩证明"}],
    }])
    assert out2.contracts[0].person_states["work_proof"] is True


def test_owner_proof_requires_owner_words() -> None:
    """护栏③：owner_proof 须观察含业主证明字样。"""
    out = merge_vl_facts(_contract_inv(), [{
        "kind": "person", "name": "张三", "has_owner_proof": True,
        "evidence": [{"document_id": 1, "page_no": 9,
                      "observation": "第9页：张三参与本项目的证明"}],
    }])
    assert "owner_proof" not in out.contracts[0].person_proofs.get("张三", {})
    out2 = merge_vl_facts(_contract_inv(), [{
        "kind": "person", "name": "张三", "has_owner_proof": True,
        "evidence": [{"document_id": 1, "page_no": 9,
                      "observation": "第9页：业主证明载明张三参与"}],
    }])
    assert out2.contracts[0].person_proofs["张三"]["owner_proof"] is True


# ---- 只升不降 / 派生副本 -------------------------------------------------

def test_existing_table_source_not_overwritten() -> None:
    """已有表格来源（cert_index）不被 vl 来源覆盖——setdefault 只升不降。"""
    person = PersonRecord(name="张三", certs=["PMP"],
                          cert_proofs={"PMP": "table"})
    out = merge_vl_facts(_inv([person]), [
        _person_fact("张三", "第9页：张三的PMP证书复印件"),
    ])
    assert out.persons[0].cert_proofs["PMP"] == "table"
    assert out.persons[0].certs == ["PMP"]  # 不重复


def test_derived_copy_does_not_pollute_shared_cache() -> None:
    """派生副本红线：写回不得改到共享 inventory（cert_proofs 曾是共享引用）。"""
    inv = _inv([PersonRecord(name="张三")])
    out = merge_vl_facts(inv, [
        _person_fact("张三", "第9页：张三的PMP证书复印件"),
    ])
    assert out.persons[0].certs == ["PMP"]
    assert inv.persons[0].certs == []
    assert inv.persons[0].cert_proofs == {}
    # 派生副本改字典不影响源
    out.persons[0].cert_proofs["X"] = "y"
    assert "X" not in inv.persons[0].cert_proofs
