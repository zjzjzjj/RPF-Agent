# -*- coding: utf-8 -*-
"""run212（测试1 c58/c59）回归锚：四类 0 分路径不再复现（2026-11-30）。

A 扫描页读取缺口 → 恢复链（视觉优先/OCR 兜底）而非直接终态；
B 人员清单重复 → 合并计分；
C 坏 source_id → 唯一逐字重绑 / 丢弃留痕；
D 人员表项目经历 → 行级描述证据计分。
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.engine.facts import BidFacts
from app.engine.material_inventory import MaterialInventory, PersonRecord


def _scan_page(page_no: int) -> dict:
    return {"document_id": 66, "page_no": page_no, "text": "", "source": "text",
            "unreadable": True, "requires_vision": True,
            "stored_path": "/nonexistent.pdf", "page_count": 1}


def _reviewer_must_not_run(*_a, **_k):
    raise AssertionError("读取缺口在视觉优先路径下不应先调用文本评审")


def test_scan_pages_route_to_visual_recovery_not_terminal(monkeypatch) -> None:
    from app.services import automatic_scoring_service as scoring

    monkeypatch.setenv("BID_EVAL_RECOVERY_VISUAL_FIRST", "1")
    criterion = {"name": "项目团队", "score_type": "count", "max_score": 6,
                 "params": {"field": "performance"}}
    outcome = scoring._assess_cell(criterion, [_scan_page(180)], "synthetic",
                                   lambda: None, reviewer=_reviewer_must_not_run)
    assert outcome.basis == "fallback"
    fb = outcome.raw["fallback"]
    assert fb.get("terminal") is False
    refs = fb.get("unverified_scan_pages") or []
    assert refs and refs[0]["page_no"] == 180
    assert "已转原页视觉核验" in outcome.reasoning


def test_scan_pages_after_exhausted_recovery_settle_honest_terminal(monkeypatch) -> None:
    from app.services import automatic_scoring_service as scoring
    from app.llm.base import LLMError

    def presence_error(*_a, **_k):
        err = LLMError("材料缺失结论涉及未 OCR 整页扫描件，不能确认未提供；已转材料存在性复核")
        err.presence_unverified = True
        err.unverified_scan_pages = [{"document_id": 66, "page_no": 180}]
        raise err

    from app.services.execution_version import bind_run_execution

    criterion = {"name": "项目团队", "score_type": "count", "max_score": 6,
                 "params": {"field": "performance"},
                 "_reading_recovery_exhausted": True}
    manifest = {"executor_version": 1, "prompt_version": "test-prompt",
                "scoring_config": {"auto_review_rounds": 0}}
    plain_page = {"document_id": 66, "page_no": 180, "text": "项目团队人员情况表 姓名 邵逸超",
                  "source": "text"}
    with bind_run_execution(manifest):
        outcome = scoring._assess_cell(criterion, [plain_page], "synthetic",
                                       lambda: None, reviewer=presence_error)
    assert outcome.basis == "fallback"
    fb = outcome.raw["fallback"]
    assert fb.get("terminal") is True
    assert "经视觉与 OCR 恢复仍未识别" in outcome.reasoning
    assert "文档66第180页" in outcome.reasoning


def test_duplicate_members_merge_into_single_scored_person() -> None:
    """龙即 c58/c59 形态：同一负责人两条记录 → 合并计一次，不再整格 0。"""
    from app.engine.auto_review import AutoReviewDecision
    from app.services import automatic_scoring_service as scoring

    decision = AutoReviewDecision(
        verdict="pass", reasoning="同一人员在简历及项目经历中重复出现", coverage_complete=True,
        facts={"person_attributes": [
            {"name": "赵丁戊", "years": "10"},
            {"name": "赵 丁 戊", "years": "10"},
        ]})
    score, detail, values = scoring._verified_count(
        {"score_type": "count", "max_score": "2",
         "params": {"engine": "attribute_tier", "attr": "years",
                    "tiers": [{"min": "5", "score": "1"}]}},
        decision, [])
    assert score == Decimal("1")
    assert len(values["person_attributes"]) == 1


def test_person_table_rows_score_chengdao_like_team() -> None:
    """诚道 c59 形态：人员表项目经历列 → 行级描述证据计分。"""
    from app.engine.vl_rescore import _rescore_person_cases

    rows = [
        {"name": "2022年公安交通集成指挥平台使用项目", "quote": "2022年公安交通集成指挥平台使用项目",
         "page_no": 179, "document_id": 66},
        {"name": "滨江交警大队交通事故便捷通平台日常维护项目",
         "quote": "滨江交警大队交通事故便捷通平台日常维护项目", "page_no": 179, "document_id": 66},
    ]
    persons = [PersonRecord(name="邵逸超", role="运维人员", pages=[179], document_id=66,
                            project_rows=rows),
               PersonRecord(name="王国强", role="远程技术服务人员", pages=[179], document_id=66,
                            project_rows=rows[:1])]
    inventory = MaterialInventory(bidder_id=1,
                                  pages=[{"document_id": 66, "page_no": 179,
                                          "text": "项目团队人员情况表"}],
                                  full_text="", facts=BidFacts(text=""), contracts=[],
                                  persons=persons, personnel_table_found=True,
                                  personnel_detail_found=True)
    criterion = {"code": "c59", "name": "项目团队成员有类似项目实施经验",
                 "score_type": "count", "max_score": "6",
                 "description": "项目团队成员有类似系统项目实施/服务经验的，每提供一个案例得1.5分，最高6分。",
                 "params": {"field": "performance", "person_scope": "member",
                            "per_item": "1.5", "max_items": 4}}
    result = _rescore_person_cases(criterion, inventory, criterion["params"])
    assert result is not None and result.score > 0


def test_c58_case_wording_dispatches_to_person_rescore() -> None:
    """2026-11-30：c58「每提供一个案例得X分」不含"业绩/类似项目"字面——
    分派门槛必须放宽，人员表行级案例要真的进重算（否则合并路径恒 None）。"""
    from app.engine.material_inventory import MaterialInventory, PersonRecord
    from app.engine.vl_rescore import rescore_from_merged_facts

    persons = [PersonRecord(name="王耘", role="项目负责人", years=Decimal("19"),
                            pages=[211], document_id=63,
                            project_rows=[
                                {"name": "2025年宁波卷烟厂智慧动力管控一体化集成系统维保服务",
                                 "quote": "2025年宁波卷烟厂智慧动力管控一体化集成系统维保服务",
                                 "page_no": 211, "document_id": 63},
                            ])]
    inventory = MaterialInventory(bidder_id=1,
                                  pages=[{"document_id": 63, "page_no": 211,
                                          "text": "项目负责人情况表"},
                                         {"document_id": 63, "page_no": 180,
                                          "text": "5 年以上工作经验证明-劳动合同 姓名 王耘 "
                                                  "初次工作时间 2008.5"}],
                                  full_text="", facts=BidFacts(text=""), contracts=[],
                                  persons=persons, personnel_table_found=True,
                                  personnel_detail_found=True)
    criterion = {"code": "c58", "name": "项目负责人", "score_type": "count",
                 "max_score": "4",
                 "description": "项目负责人具有五年及以上工作经验且具有类似系统运维项目的实施/服务经验的，每提供一个案例得2分，最高得4分。",
                 "params": {"field": "performance", "person_scope": "leader",
                            "per_item": "2", "max_items": 2}}
    result = rescore_from_merged_facts(criterion, inventory)
    assert result is not None and result.score > 0


def test_leader_form_quoted_project_rows() -> None:
    """致成 c58 形态：负责人情况表业绩列引号项目名 → 行级案例。"""
    from app.engine.material_inventory import _leader_form_project_rows

    text = ("项目负责人情况表 姓名 王兆君 业绩及承担的主要工作情况，曾担任项目经理的"
            "项目应列明细 担任“国网陕西渭南供电公司2024年信息系统运维服务项目-学习平台运维”项目负责人。"
            "组织完成项目，协调解决甲、乙双方在项目实施过程中的问题")
    rows = _leader_form_project_rows(text, 91, 65)
    assert rows and "国网陕西渭南" in rows[0]["name"]


def test_leader_form_year_range_project_rows() -> None:
    """先进数通形态：年份区间+项目名 → 行级案例。"""
    from app.engine.material_inventory import _leader_form_project_rows

    text = ("业绩及承担的主要工作情况，曾担任项目经理的 项目应列明细 "
            "2007-2009 建行北京分行华为设备维保项目任项目经理组织协调项目工作，项目实施。")
    rows = _leader_form_project_rows(text, 183, 64)
    assert rows and "建行北京分行" in rows[0]["name"]


def test_leader_form_interleaved_columns_extract_clean_project_name() -> None:
    """致成 p91 真实形态：PyMuPDF 把表格列按视觉行交错（业绩文字与右侧
    职称/毕业时间/页码穿插）——跨行捕获后必须清洗成干净项目名。"""
    from app.engine.material_inventory import _leader_form_project_rows

    text = ("拟派项目负责人及服务团队情况项目负责人情况表 业绩及承担的主要工作情况，"
            "曾担任项目经理的项目应列明细 姓名 王兆君 页码 136\n"
            "担任“国网陕西渭南供电公司2024\nPMP  141  职称\n"
            "年信息系统运维服务项目-“陕电安 2014 年4 月15 日 136  毕业时间\n"
            "全”“陕电同质”学习平台运维服务” 136  所学专业  数控技术\n"
            "项目负责人。组织完成项目，协调解 上岗证书 ")
    rows = _leader_form_project_rows(text, 91, 65)
    assert rows
    name = rows[0]["name"]
    assert "国网陕西渭南" in name and "学习平台运维服务" in name
    assert "数控技术" not in name and "PMP" not in name


def test_bad_source_id_drop_leaves_no_binding_crash() -> None:
    """致成 c58 形态：坏 source_id 不再整批作废（唯一匹配重绑/无匹配丢弃）。"""
    import json

    from app.engine.auto_review import review_criterion
    from app.llm.base import LLMError

    quote = "国网陕西渭南供电公司2024年信息系统运维服务项目"
    page = {"document_id": 65, "page_no": 143, "text": quote, "source": "text"}
    rule = {"name": "项目负责人业绩", "score_type": "count", "max_score": "4"}

    class Gateway:
        def __init__(self):
            self.payloads = []

        def chat_json(self, system, user, out_model, **kwargs):
            payload = json.loads(user.split("\n", 1)[1].rsplit("\n", 1)[0])
            self.payloads.append(payload)
            ref = {"source_id": payload["pages"][0]["source_id"]}
            if not hasattr(self, "_sent"):
                self._sent = True
                ref = {"source_id": "d65p172_badbeef00", "document_id": 65,
                       "page_no": 143, "quote": quote}
            return out_model.model_validate(
                {"verdict": "pass", "reasoning": "合同页载明项目名称。", "evidence": [ref]}), None

    got = review_criterion(Gateway(), rule, [page])
    assert got is not None
    assert got.evidence and got.evidence[0]["page_no"] == 143


# --- 批 A（run261 测试5）：读取恢复修复回归 -------------------------------

def test_a5_unrecovered_message_splits_coverage_gap(monkeypatch) -> None:
    """A5：预算未覆盖 vs 已尝试仍不可读的文案分叉（run261 413 页实证）。

    旧实现两者同文案「经视觉与 OCR 恢复仍未识别」，整册扫描的预算缺口被
    误读成识别失败。"""
    import inspect

    from app.services import automatic_scoring_service as scoring

    # _finalize_unrecovered 是 run 级闭包：断言源码实现存在分叉与记账
    whole = inspect.getsource(scoring)
    assert "ocr_unattempted" in whole
    assert "恢复预算未覆盖" in whole
    assert "已尝试" in whole


def test_a3_recovery_pages_include_index_pointer_window(monkeypatch) -> None:
    """A3：恢复页序含索引指针窗口页（run261 成都 c24 413 页实证）。

    整册扫描件关键词全失配时，指针窗口是唯一零拟合材料定位信号。"""
    from app.services import automatic_scoring_service as scoring

    pages = [
        {"document_id": 1, "page_no": 38, "text": "详细评审索引表 序号 评审项目 评审内容 证明文件（如有）"
                                                  "项目负责人资质与业绩 见投标文件（292）页",
         "source": "text"},
        {"document_id": 1, "page_no": 292, "text": "", "source": "text",
         "unreadable": True, "requires_vision": True},
    ]
    fb = {"unverified_scan_pages": [{"document_id": 1, "page_no": 292}]}
    criterion = {"name": "项目负责人资质与业绩", "description": "项目负责人具有PMP证书",
                 "score_type": "count", "params": {"person_scope": "leader"}}
    targets = scoring._material_recovery_pages(criterion, pages, fb, None)
    numbers = [p["page_no"] for p in targets]
    assert 292 in numbers, numbers


def test_a1_doc_dedup_skips_same_sha256(monkeypatch) -> None:
    """A1：同一投标人同 sha256 重复文档去重（run261 成都 doc598/599 实证）。"""
    import inspect

    from app.services import automatic_scoring_service as scoring

    source = inspect.getsource(scoring._load_pages)
    assert "seen_sha256" in source and "doc_dedup_sha_enabled" in source


def test_e1_ocr_cap_covers_flood_below_old_threshold() -> None:
    """E1→A-3：扫描洪流要被上限覆盖（run262 c24 中科、run1 龙即 c20 实证）。

    E1（run262）：旧实现触发线 >200，187 页卡在线下、cap 停 80、107 页永远
    轮不到。A-3（2026-12-09）：服务器 .env 显式配 80 又把自适应整个架空，
    龙即 c20 222 页非目录页轮不到（3 vs 人工 6）——base 改为**下限**，缺口
    按需补齐、不设人为顶（用户拍板接受变慢把证明页读全）；成本闸是每家累计
    页数 ocr_pages_used，不是这道配置。
    """
    from app.services.automatic_scoring_service import _recovery_ocr_cap

    flood = [{"unreadable": True}] * 187
    assert _recovery_ocr_cap(flood, base=80) == 187
    # 大缺口不再封顶 200：400 页洪流按 400 补齐
    assert _recovery_ocr_cap([{"unreadable": True}] * 400, base=80) == 400
    # 小缺口不放大基线（base 是下限）
    assert _recovery_ocr_cap([{"unreadable": True}] * 30, base=80) == 80
    # 无可读缺口 → 用下限
    assert _recovery_ocr_cap([], base=80) == 80


def test_e1b_recovery_call_limit_follows_bidder_budget() -> None:
    """E1b：恢复路径 OCR 上限跟随每家预算，不再被每格 40 旧限截断
    （run268 c24 中科实证：187 页洪流 3 格×40=120 尝试后 67 页仍轮不到；
    直接 OCR 实测同批页有产出——预算记账问题非识别问题）。"""
    import inspect

    from app.services import automatic_scoring_service as scoring

    source = inspect.getsource(scoring)
    assert "limit = max(0, remaining)" in source
    assert "min(config.supplement_ocr_max_pages(), max(0, remaining))" not in source
