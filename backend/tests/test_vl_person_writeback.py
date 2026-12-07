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
