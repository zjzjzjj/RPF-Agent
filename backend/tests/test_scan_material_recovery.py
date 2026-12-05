# -*- coding: utf-8 -*-
"""扫描块材料三态与恢复路由（2026-12-05 P0-B/C，run240/241 对齐）。

判别锚（细则硬制裁句「以上资料未提供的不得分」）：
- 扫描块（文本层只剩页码）三件套未证实 → 不落终态，转 material_review_pending
  恢复链（正锚：致成 c50 人工 6、西川/安保 c39 人工 6——材料在扫描页里）；
- 可读块/无绑定页上的缺口 = 确认缺 → 剔除（反锚：先进数通 c50 人工 0「仅提供
  合同，未提供发票，未提供验收材料」、集服 c39 人工 0，叙述式同口径）。
"""
from __future__ import annotations

from decimal import Decimal

from app.engine.material_inventory import (
    ContractRecord,
    MaterialInventory,
    PersonRecord,
    _absence_confirmed,
    _block_pages_readable,
    _meaningful_text,
)
from app.engine.objective_fastpath import _score_contracts

RULE_TEXT = (
    "投标人业绩：承担类似服务项目，要求合同金额100 万以上，每个得1 分，"
    "最高得6 分。【证明材料：须提供销售合同、发票及验收报告复印件并加盖"
    "投标人公章，以上资料未提供的不得分。】"
)


def _c():
    return {
        "name": "投标人业绩", "description": RULE_TEXT,
        "score_type": "count", "max_score": "6", "params": {},
        "source_quote": "", "required_evidence": "",
    }


def _scan_pages(*numbers: int) -> list[dict]:
    """纯扫描页：文本层只剩页码（run240/241 案例块实证 2~3 字符）。"""
    return [{"document_id": 1, "page_no": n, "source": "text", "text": str(n - 1)}
            for n in numbers]


# ---------------------------------------------------------------------------
# 页可读性谓词
# ---------------------------------------------------------------------------
def test_meaningful_text_strips_page_number_artifacts():
    assert _meaningful_text("62") == ""
    assert _meaningful_text("第62页") == ""
    assert _meaningful_text("（73）") == ""
    assert _meaningful_text("1、项目验收报告 \n68") == "项目验收报告"
    assert _meaningful_text("合同书") == "合同书"


def test_block_readability_requires_all_pages():
    def pg(no, text, **kw):
        d = {"document_id": 1, "page_no": no, "source": "text", "text": text}
        d.update(kw)
        return d

    page_by_no = {62: pg(62, "62"), 63: pg(63, "63"),
                  69: pg(69, "1、项目验收报告 \n68")}
    scan_block = ContractRecord(name="a", source="table", pages=[62, 63])
    mixed = ContractRecord(name="b", source="table", pages=[62, 69])
    readable = ContractRecord(name="c", source="table", pages=[69])
    assert not _block_pages_readable(scan_block, page_by_no)
    assert not _block_pages_readable(mixed, page_by_no)
    assert _block_pages_readable(readable, page_by_no)
    # 无绑定页：absence 可确认（表行/叙述未附任何材料页 = 未提供）
    assert _absence_confirmed(ContractRecord(name="d", source="table"), page_by_no)
    assert not _absence_confirmed(scan_block, page_by_no)
    # 补读/扫描标记页：即便文本可读也不得判确认缺（run245 西川 c16 62 页
    # supplemented 后被误判确认缺实证）
    supplemented = {69: pg(69, "1、项目验收报告 \n68", supplemented=True)}
    assert not _block_pages_readable(readable, supplemented)
    image_heavy = {69: pg(69, "1、项目验收报告 \n68", embedded_image_ratio=0.6)}
    assert not _block_pages_readable(readable, image_heavy)


# ---------------------------------------------------------------------------
# 正锚：扫描块缺口 → 转恢复（不落终态）
# ---------------------------------------------------------------------------
def test_scan_block_gaps_route_to_recovery_not_zero(monkeypatch):  # noqa: ANN001
    """policy=case（旧严格口径）：扫描块缺口不计入、转恢复。"""
    monkeypatch.setenv("BID_EVAL_COMPANY_EVIDENCE_POLICY", "case")
    record = ContractRecord(
        name="2022年全员绩效管理系统业务运维支持项目",
        amount_yuan=Decimal(1665000), source="table", pages=[62, 63, 64],
    )
    inventory = MaterialInventory(
        bidder_id=1, pages=_scan_pages(62, 63, 64), full_text="", facts=None,
        contracts=[record], performance_section_found=True,
    )
    result = _score_contracts(_c(), inventory)
    assert result.score == Decimal(0)          # 未核实案例不计入（恢复后可升）
    assert result.zero_reason == "material_unverified"
    assert result.complete is False
    pending = result.facts["pending_records"]
    assert len(pending) == 1
    assert "合同" in pending[0]["reason"] and "发票" in pending[0]["reason"]
    assert "未核实" in result.detail and "rule_zero" != result.zero_reason


def test_scan_block_with_heading_page_marks_bound_material(monkeypatch):  # noqa: ANN001
    """policy=case：标题页可锚定验收，但合同/发票仍待恢复 → 不计分。"""
    monkeypatch.setenv("BID_EVAL_COMPANY_EVIDENCE_POLICY", "case")
    # 标题短页（"1、项目验收报告"）在扫描块里仍可锚定材料（致成 p69 形态）
    record = ContractRecord(
        name="2022年全员绩效管理系统业务运维支持项目",
        amount_yuan=Decimal(1665000), source="table", pages=[62, 63, 69],
    )
    pages = _scan_pages(62, 63)
    pages.append({"document_id": 1, "page_no": 69, "source": "text",
                  "text": "1、项目验收报告 \n68"})
    inventory = MaterialInventory(
        bidder_id=1, pages=pages, full_text="", facts=None,
        contracts=[record], performance_section_found=True,
    )
    result = _score_contracts(_c(), inventory)
    state = result.facts["contracts"][0]["materials_state"]
    assert state.get("acceptance") is True          # 验收标题页锚定
    assert result.zero_reason == "material_unverified"   # 合同/发票仍待恢复
    assert result.facts["pending_records"]


def test_scan_block_gaps_count_under_default_policy(monkeypatch):  # noqa: ANN001
    """table_document（2026-12-05 默认）：扫描块缺口计分并标注未核验。"""
    monkeypatch.delenv("BID_EVAL_COMPANY_EVIDENCE_POLICY", raising=False)
    monkeypatch.delenv("BID_EVAL_STRICT_MATERIAL_PROOF", raising=False)
    record = ContractRecord(
        name="2022年全员绩效管理系统业务运维支持项目",
        amount_yuan=Decimal(1665000), source="table", pages=[62, 63, 64],
    )
    inventory = MaterialInventory(
        bidder_id=1, pages=_scan_pages(62, 63, 64), full_text="", facts=None,
        contracts=[record], performance_section_found=True,
    )
    result = _score_contracts(_c(), inventory)
    assert result.score > 0
    assert result.zero_reason is None
    assert not result.facts["pending_records"]
    assert "扫描" in result.detail or "未核验" in result.detail


# ---------------------------------------------------------------------------
# 反锚：确认缺 → 剔除（规则结论 0）
# ---------------------------------------------------------------------------
def test_readable_narrative_absence_is_rule_zero():
    page = {
        "document_id": 1, "page_no": 50, "source": "text",
        "text": (
            "近三年来完成的重大合同情况\n"
            "1、2023年某某系统运维项目，甲方：某单位，合同金额：200万元。\n"
        ),
    }
    record = ContractRecord(
        name="2023年某某系统运维项目", amount_yuan=Decimal(2000000),
        source="narrative", pages=[50],
    )
    inventory = MaterialInventory(
        bidder_id=1, pages=[page], full_text="", facts=None,
        contracts=[record], performance_section_found=True,
    )
    result = _score_contracts(_c(), inventory)
    assert result.score == Decimal(0)
    assert result.zero_reason == "rule_zero"
    assert not result.facts["pending_records"]


def test_unbound_table_row_absence_is_rule_zero():
    # 无绑定页 = 未提供任何材料页（集服 c39 形态）→ 确认缺，不进恢复
    record = ContractRecord(
        name="中国东方航空2022年通信联合调度系统维护项目",
        amount_yuan=Decimal(1650000), source="table", pages=[],
    )
    inventory = MaterialInventory(
        bidder_id=1,
        pages=[{"document_id": 1, "page_no": 3, "source": "text",
                "text": "业绩情况表\n序号 项目名称 合同金额\n"}],
        full_text="", facts=None,
        contracts=[record], performance_section_found=True,
    )
    result = _score_contracts(_c(), inventory)
    assert result.score == Decimal(0)
    assert result.zero_reason == "rule_zero"
    assert not result.facts["pending_records"]


def test_readable_block_with_full_materials_counts():
    # 三件套齐（标题页锚定）→ 正常计分（无需恢复）
    pages = [
        {"document_id": 1, "page_no": 20, "source": "text",
         "text": "1、合同书扫描件 \n"},
        {"document_id": 1, "page_no": 21, "source": "text",
         "text": "2、发票扫描件 \n"},
        {"document_id": 1, "page_no": 22, "source": "text",
         "text": "3、项目验收报告 \n"},
    ]
    record = ContractRecord(
        name="某某系统运维项目", amount_yuan=Decimal(1200000),
        source="table", pages=[20, 21, 22],
    )
    inventory = MaterialInventory(
        bidder_id=1, pages=pages, full_text="", facts=None,
        contracts=[record], performance_section_found=True,
    )
    result = _score_contracts(_c(), inventory)
    assert result.score == Decimal(1)
    assert result.zero_reason is None
    assert not result.facts["pending_records"]


# ---------------------------------------------------------------------------
# 2026-12-05 二批：页眉扫描块 / 年限跨度 / 规则引文噪声
# ---------------------------------------------------------------------------
def test_header_only_scan_pages_are_not_readable():
    """页眉页脚文字层（"投标文件名+页码+公司名"）不构成可读性证据
    （run241 速腾 p82-94 材料扫描页 45 字符层被误判可读→确认缺实证）。"""
    pages = []
    for n in range(1, 22):
        pages.append({"document_id": 1, "page_no": n, "source": "text",
                      "text": f"2025-2028 年度某项目--商务技术文件\n{n} 某某公司"})
    pages.append({"document_id": 1, "page_no": 22, "source": "text",
                  "text": "8.1 某项目合同复印件\n"})
    from app.engine.material_inventory import _repeated_noise_lines

    noise = _repeated_noise_lines(pages)
    record = ContractRecord(name="某项目", source="table", pages=[22, 2, 3, 4])
    page_by_no = {p["page_no"]: p for p in pages}
    assert not _block_pages_readable(record, page_by_no, noise)
    assert not _absence_confirmed(record, page_by_no, noise)


def test_leader_experience_span_from_first_project():
    """c22「五年及以上类似项目经验」= 首个类似项目至投标时点（项目周期年）。
    run241 五家判别：集服 2022→3 年=1 分；速腾 2018→7 年=3 分；无日期=0。"""
    from app.engine.objective_fastpath import _leader_years_from_evidence

    inventory = MaterialInventory(
        bidder_id=1,
        pages=[{"document_id": 1, "page_no": 1, "source": "text",
                "text": "2025-2028 年度多媒体项目--商务技术文件\n"
                        "1 梁会廷 项目经理\n2022 年东方航空通信调度维护\n"
                        "2023~2024 东方航空通信调度维护\n日 期： 2025 年6 月27 日"}],
        full_text="", facts=None,
    )
    person = PersonRecord(
        name="梁会廷", role="项目经理", pages=[1],
        project_rows=[{"name": "2022 年东方航空通信调度维护",
                       "quote": "2022 年东方航空通信调度维护", "page_no": 1}],
    )
    assert _leader_years_from_evidence(person, inventory) == Decimal(3)
    undated = PersonRecord(name="胡俊", role="项目负责人", pages=[1],
                           project_rows=[{"name": "监控系统维保项目", "quote": "监控系统维保项目"}])
    assert _leader_years_from_evidence(undated, inventory) is None


def test_rule_quote_windows_are_not_commitments():
    """评分应答索引里的规则复述行（"…得2分；见投标文件（）页"）不是承诺
    （run241 科通 c21 空引用行误命中、人工 0 分实证）。"""
    from app.engine.objective_fastpath import _rule_quote_noise

    assert _rule_quote_noise("（2）承诺额外增加一名驻场人员的（驻场地点由招标人确定），得2分；见投标文件（）页")
    assert not _rule_quote_noise("驻场人员增加 根据用户需求，额外派遣专业技术人员驻场")
    assert not _rule_quote_noise("第一节额外驻场服务（一）驻场人员增加")


def test_cross_case_material_bindings_are_demoted():
    """跨案例块的远距材料绑定解除并降级未核实（run243 集服 c16 幽灵案例虚计
    3 分实证）；本案材料续页（own+12 内，run245 科通 [54,56] 实证）与块外
    游离页照常作数。"""
    from app.engine.objective_fastpath import _demote_cross_case_bindings

    victim = ContractRecord(name="东航2022", amount_yuan=Decimal(1650000),
                            source="table", pages=[28, 29, 30, 35, 42])
    phantom = ContractRecord(
        name="VL合成案例", amount_yuan=Decimal("5455100.00"), source="vl",
        pages=[28],
        materials={"invoice": [30, 42], "acceptance": [99]},
        materials_state={"invoice": True, "acceptance": True},
    )
    continuer = ContractRecord(
        name="维保合同续页案例", amount_yuan=None, source="text", pages=[52],
        materials={"invoice": [56]}, materials_state={"invoice": True},
    )
    blocker = ContractRecord(name="大块案例", source="table",
                             pages=[47, 48, 49, 50, 51, 52, 53, 54, 55, 56])
    _demote_cross_case_bindings([victim, phantom, continuer, blocker])
    assert phantom.materials["invoice"] == [30]        # 30 在续页窗内 → 保留
    assert phantom.materials_state["invoice"] is True
    assert phantom.materials["acceptance"] == [99]     # 游离页（材料附件区）→ 保留
    # 42 在他人块内且超出续页窗 → 解除（该键剩 30 故状态不动）
    assert continuer.materials["invoice"] == [56]      # 续页窗内 → 保留
    assert continuer.materials_state["invoice"] is True

    phantom2 = ContractRecord(
        name="幽灵2", amount_yuan=Decimal("5455100.00"), source="vl",
        pages=[28], materials={"acceptance": [42]}, materials_state={"acceptance": True},
    )
    _demote_cross_case_bindings([victim, phantom2])
    assert phantom2.materials["acceptance"] == []      # 远距+他人块内 → 解除
    assert phantom2.materials_state["acceptance"] is None


def test_pending_outcome_carries_no_citations():
    """待恢复格的候选页走 fallback 载荷，不得进 outcome.evidence（引文通道）——
    页引用误入会在引文逐字核验处 raise LLMError（run242 全部待恢复格 0 分实证）。"""
    from app.services.automatic_scoring_service import _material_review_pending

    crit = {"code": "c11", "name": "投标人业绩", "score_type": "count",
            "max_score": "6", "description": "", "params": {}}
    pages = [{"document_id": 1, "page_no": 62, "source": "text", "text": "62"}]
    outcome = _material_review_pending(crit, pages, "材料未核实",
                                       subtotal=Decimal(4), recovery_pending=True)
    assert outcome.evidence == []
    assert outcome.raw["fallback"]["value"] == "4"
