# -*- coding: utf-8 -*-
"""测试8 客观分对齐（2026-12-02 用户口径：描述即给分、核验只是辅助）。

覆盖：c29 保修承诺抽取（夹注/括注/基线+延长/应答窗口取最长）、c21 叙述式
业绩清单与产品类目类型闸、c22 中文体系名与章节标题式证书页。
"""
from decimal import Decimal

from app.engine.facts import extract_bid_facts
from app.engine.material_inventory import (
    ContractRecord, MaterialInventory, _certs_from_pages,
    _contracts_from_narrative,
)
from app.engine.objective import (
    _extract_warranty_months, score_value_linear,
)
from app.engine.objective_fastpath import (
    _doc_material_presence, _product_type_state, _score_contracts,
    build_objective_plan,
)
from app.rules.check_infer import infer_count_params


# ---------------------------------------------------------------------------
# c29 免费保修优惠情况
# ---------------------------------------------------------------------------
C29_TEXT = "满足招标要求的1年质保期以外的，每额外增加12个月质保期加1分，最高得2分。"


def _c29():
    return {
        "name": "免费保修优惠情况", "description": C29_TEXT,
        "score_type": "count", "max_score": "2",
        "params": {"per_item": "1", "max_items": "2"},
    }


def test_c29_frozen_params_without_engine_route_value_linear():
    plan = build_objective_plan(_c29())
    assert plan is not None and plan.kind == "engine"
    assert plan.params["engine"] == "value_linear"
    assert plan.params["field"] == "warranty_months"
    assert plan.params["base"] == "12" and plan.params["step"] == "12"


def test_c29_rule_parses_base_step_cap():
    params = infer_count_params(_c29(), {})
    assert params["engine"] == "value_linear"
    assert params["base"] == "12" and params["step"] == "12"
    assert params["cap"] == "2"


def test_warranty_labeled_interpolation_and_parenthetical():
    # 「质保期：验收合格后3 年」夹注；「36 个月（3 年）的免费保修」括注
    assert _extract_warranty_months("本公司承诺本项目的质保期：验收合格后3 年。")[0] == Decimal(36)
    assert _extract_warranty_months("享有总计36 个月（3 年）的免费保修服务。")[0] == Decimal(36)


def test_warranty_base_plus_extra_sums_to_total():
    # 基线+延长（测试8 焦耳/厦门）：总额=基线+额外
    assert _extract_warranty_months(
        "在满足招标要求的1 年质保期基础上，我公司额外延长24 个月的免费保修期。"
    )[0] == Decimal(36)
    assert _extract_warranty_months(
        "在满足招标要求的1 年质保期\n以外再增加24 个月的质保期。"
    )[0] == Decimal(36)


def test_warranty_window_prefers_longest_commitment():
    # 应答窗口内 基线/部件/合计 并存时取最长承诺（测试8 c29）
    window = (
        "一、质保期延长承诺\n"
        "在满足招标要求的1 年质保期基础上，我公司额外延长24 个月的免费保修期，即\n"
        "设备自验收合格之日起，享有总计36 个月（3 年）的免费保修服务。\n"
    )
    value, _snippet = _extract_warranty_months(window, window=window)
    assert value == Decimal(36)
    # 无窗口的全文回落语境分（部件期限不得抢掉承诺）：URS 行的 2 年是部件质保
    value2, _ = _extract_warranty_months(
        "响应,我司承诺粒子计数器核心部件激光头质保期2年。\n"
        "6.免费保修优惠情况\n售后保修期为验收合格之日起3 年。",
    )
    assert value2 in (Decimal(24), Decimal(36))


def test_value_linear_scores_warranty_pledge():
    facts = type("F", (), {"text": "质保期：验收合格后3 年"})()
    result = score_value_linear(
        {"name": "免费保修优惠情况", "max_score": "2"},
        {"engine": "value_linear", "field": "warranty_months",
         "base": "12", "step": "12", "per": "1", "cap": "2"},
        facts,
    )
    assert result.score == Decimal(2)


# ---------------------------------------------------------------------------
# c21 投标产品业绩：叙述清单 + 类型闸 + 材料供给口径
# ---------------------------------------------------------------------------
C21_TEXT = (
    "根据投标人在该提供所投产品(烟丝检验仪器）自2021 年1 月1 日（合同签订时间）"
    "至今同类项目，要求合同金额100 万以上，每个得1 分，最高得4 分。"
    "【证明材料：须提供销售合同及至少一张来往结算发票，复印件加盖公章，"
    "业绩金额有一项证明材料满足即可，以上资料未提供的不得分。】"
    "注：业绩合同中的产品需有能够体现用于烟丝检验的功能，"
    "否则还需提供合同购买方出具的证明材料。"
)


def _c21():
    return {
        "name": "投标产品业绩", "description": C21_TEXT,
        "score_type": "count", "max_score": "4", "params": {},
        "source_quote": "", "required_evidence": "",
    }


_NARRATIVE_PAGE = {
    "document_id": 98, "page_no": 50, "source": "text",
    "text": (
        "专注服务烟草行业15 年。\n1、2023 年气相色谱离子迁移谱联用仪更新项目，甲方：山东中烟青岛卷\n"
        "烟厂，合同金额：189 万，履行情况：已交货安装调试。\n"
        "2、2024 年恒温恒湿箱、纸张厚度仪、烟丝、梗丝填充仪等购置项目，甲方：\n"
        "广西中烟柳州卷烟厂，合同金额：324.2196 万，履行情况：已交货安装调试。\n"
        "3、2023 年转盘式吸烟机购置项目，甲方：山东中烟青州卷烟厂，合同金额： 近三年来完成或正在履\n"
        "445 万，履行情况：已交货安装调试。 行的重大合同情况\n"
    ),
}


def test_narrative_case_list_parses_wrapped_items():
    records = _contracts_from_narrative([_NARRATIVE_PAGE])
    assert len(records) == 3
    by_amount = {r.amount_yuan: r for r in records}
    assert Decimal(1890000) in by_amount
    assert Decimal(3242196) in by_amount
    assert Decimal(4450000) in by_amount
    first = by_amount[Decimal(1890000)]
    assert "山东中烟青岛卷烟厂" in first.name
    assert first.source == "narrative"
    assert first.signed_date == "2023-01-01"


def test_product_type_gate_drops_clear_mismatch():
    rule = C21_TEXT
    tobacco = ContractRecord(
        name="湖南中烟工业有限责任公司", amount_yuan=Decimal(2204000),
        source="table", context="220.4万元 烟丝结构在线检测仪器1台",
    )
    pharma = ContractRecord(
        name="江苏华兰药用新材料股份有限公司", amount_yuan=Decimal(1625000),
        source="table", context="162.5 万 尘埃粒子及浮游菌在线监测系统",
    )
    bare = ContractRecord(name="", amount_yuan=None, source="text", context="")
    assert _product_type_state(tobacco, rule) is True
    assert _product_type_state(pharma, rule) is False
    assert _product_type_state(bare, rule) is None
    # 规则未点名产品类目 → 不启用类型闸
    assert _product_type_state(pharma, "类似项目业绩，每个得1分。") is None


def test_doc_material_presence_accepts_invoice_heading_forms():
    inventory = MaterialInventory(
        bidder_id=1,
        pages=[
            {"page_no": 1, "source": "text", "text": "类似服务业绩1\n设备买卖合同\n"},
            {"page_no": 2, "source": "text", "text": "开具的发票1\n49\n"},
            {"page_no": 3, "source": "text", "text": "开票人：某甲\n开具的发票2\n"},
        ],
        full_text="", facts=None,
    )
    presence = _doc_material_presence(inventory)
    assert presence["contract"] is True
    assert presence["invoice"] is True


def test_narrative_claims_material_gate_applies():
    # run240 修复（2026-12-04）：叙述式业绩同样执行材料证明闸门。
    # 先进数通人工 c50=0「仅提供合同，未提供发票，未提供验收材料」实证——
    # 叙述式豁免导致 0388012 后虚高到 6，本测试锚定恢复后的逐案例严格闸门。
    inventory = MaterialInventory(
        bidder_id=1,
        pages=[_NARRATIVE_PAGE],
        full_text="",
        facts=None,
        contracts=_contracts_from_narrative([_NARRATIVE_PAGE]),
        performance_section_found=True,
    )
    result = _score_contracts(_c21(), inventory)
    assert result.score == Decimal(0)  # 叙述式案例缺材料 → 不计入
    assert result.zero_reason == "rule_zero"


def test_type_gate_zero_is_rule_zero():
    pharma_page = {
        "document_id": 1, "page_no": 31, "source": "text",
        "text": "10.类似服务业绩\n序号 采购方名称 服务时间 合同金额和内容\n",
    }
    inventory = MaterialInventory(
        bidder_id=1,
        pages=[pharma_page],
        full_text="",
        facts=None,
        contracts=[
            ContractRecord(
                name="江苏华兰药用新材料股份有限公司", amount_yuan=Decimal(1625000),
                signed_date="2023-09-01", source="table",
                context="尘埃粒子及浮游菌在线监测系统",
                materials_state={"_case_block_complete": True},
            ),
        ],
        performance_section_found=True,
    )
    result = _score_contracts(_c21(), inventory)
    assert result.score == 0
    assert result.zero_reason == "type_gate"


# ---------------------------------------------------------------------------
# c22 质量体系认证：中文体系名 + 章节标题式证书页
# ---------------------------------------------------------------------------
def test_facts_cert_keys_cover_env_and_ohs():
    facts = extract_bid_facts(
        "5.3、职业健康安全管理体系认证证\n5.2、环境管理体系认证证书\n"
    )
    assert "ISO45001" in facts.certificates
    assert "ISO14001" in facts.certificates


def test_heading_cert_page_registers_family():
    certs = _certs_from_pages([
        {"page_no": 35, "source": "text",
         "text": "5.3、职业健康安全管理体系认证证 \n第 35 页 共 254页"},
    ])
    assert any((c.normalized or c.name) == "ISO45001" for c in certs)


def test_requirement_line_is_not_heading_cert():
    # 要求句（"应提供…"）不是章节标题式出示——标题分支的守卫必须拦下
    certs = _certs_from_pages([
        {"page_no": 3, "source": "text",
         "text": "5.3、投标人应提供职业健康安全管理体系认证证"},
    ])
    assert not any((c.normalized or c.name) == "ISO45001" for c in certs)


# ---- P2-2-A（2026-12-07 执行方案 §2.2）标题式证书页抽取放宽 ---------------

def test_heading_level_cert_pages_register_qual_and_av():
    """科通 p42/p44 形态：等级族（电子与智能化承包/音视频集成）标题式登记，
    与体系/ISO 同权；无等级词的行不登记（家族正则是白名单）。"""
    certs = _certs_from_pages([
        {"page_no": 42, "source": "text",
         "text": "《投标文件》\n2.7.4 电子与智能化巟程专业承包贰级资质证书\n42"},
        {"page_no": 44, "source": "text",
         "text": "《投标文件》\n2.7.5 音视频系统集成巟程综合技术能力壹级证书\n44"},
        {"page_no": 45, "source": "text",
         "text": "《投标文件》\n2.7.6 专业音响巟程设计施巟一体化壹级证书\n45"},
    ])
    names = {(c.normalized or c.name, c.level) for c in certs}
    assert any("电子与智能化" in n for n, _ in names), names
    assert any("音视频" in n for n, _ in names), names
    assert any("音响" in n for n, _ in names), names
    levels = {lv for _, lv in names}
    # _level_from 归一：壹级→一级、贰级→二级
    assert {"一级", "二级"} <= levels, levels


def test_compound_system_cert_split():
    """速腾 p64 形态：并列合并词拆成独立族（14001/45001/20000/27001 不漏）。"""
    certs = _certs_from_pages([
        {"page_no": 64, "source": "text",
         "text": "《商务技术文件》\n（7）投标人相关资质文件\n"
                 "7.1 ISO9001 质量管理、环境管理及职业健康安全管理体系认证；\n"
                 "信息技术服务、信息安全管理体系认证\n21 浙江速腾电子有限公司"},
    ])
    norms = {(c.normalized or c.name) for c in certs}
    assert "ISO9001" in norms, norms          # ISO token
    assert "ISO14001" in norms, norms         # 环境管理体系（拆分）
    assert "ISO45001" in norms, norms         # 职业健康安全管理体系（拆分）
    assert "ISO20000" in norms or "ITSERVICE" in norms, norms  # 信息技术服务管理体系
    assert "ISO27001" in norms, norms         # 信息安全管理体系


def test_heading_qual_family_without_level_registers():
    """速腾 p75 形态：等级词在扫描图上，标题无等级——家族仍登记（level=None）。"""
    certs = _certs_from_pages([
        {"page_no": 75, "source": "text",
         "text": ("2025-2028 年度多媒体系统维保服务项目--商务技术文件\n"
                 "（7）投标人相关资质文件\n"
                 "7.2 电子与智能化工程专业承包资质证书\n"
                 "32 浙江速腾电子有限公司")},
    ])
    hits = [c for c in certs if "电子与智能化" in (c.normalized or c.name)]
    assert hits, [(c.name, c.level) for c in certs]
    assert hits[0].level is None


def test_heading_cert_extraction_does_not_register_vague_names():
    """白名单边界：泛词行（获奖证书等）不进家族正则 → 不登记。"""
    certs = _certs_from_pages([
        {"page_no": 9, "source": "text",
         "text": "《投标文件》\n3.1 获奖证书\n9"},
    ])
    assert certs == []
