"""run222 回归（2026-12-01）：索引指针窗口页进入直评材料 + 单人证书分档不走确定性统计。

事故（北京云锦）：
- 索引页写「…见投标文件（269-173）页」——投标人自己的区间反向（应为 269-273）；指针区间
  被丢弃，直评按关键词选页漏掉正文页，「系统维护服务方案」因此 0 分。
- 「驻厂负责人具有软考中级证书…且具备N年以上经验，得X分」是一人的资格分档；确定性统计按团队
  成员逐人相加（高级工程师 5 人 → 5.5 分），且不核验证书门槛。
"""
from __future__ import annotations

import pytest

from app.engine import auto_review
from app.engine.objective_fastpath import build_objective_plan
from app.evidence.case_evidence import PageRec, _repair_reversed_pointer, collect_index_pointer_ranges


@pytest.mark.parametrize(("start", "end", "expected"), [
    (269, 173, 273),   # 末两位 73 的最近页号（≥269）
    (342, 44, 344),
    (38, 6, 46),       # 个位区间
    (269, 273, 273),   # 正常区间原样
])
def test_reversed_pointer_is_repaired_to_nearest_consistent_page(start, end, expected):
    assert _repair_reversed_pointer(start, end) == expected


@pytest.mark.parametrize(("start", "end"), [
    (100, 50),   # 修复后跨度 50 > 40，不猜
    (269, 0),    # 非法结束页
])
def test_unrepairable_pointer_is_rejected(start, end):
    assert _repair_reversed_pointer(start, end) is None


def _index_page(page_no: int, text: str) -> PageRec:
    # 页脚印刷页码与物理页一致，偏移为 0
    return PageRec(page_no, f"{text}\n{page_no}", "text")


def test_collect_pointer_ranges_repairs_reversed_bidder_typo():
    pages = [_index_page(39, "2.系统维护服务方案，全方位覆盖服务器等基础运维工作 见投标文件（269-173）页")]
    assert collect_index_pointer_ranges(pages, ["系统维护服务方案"]) == [(269, 273)]


def test_collect_pointer_ranges_unions_pointers_across_index_pages():
    pages = [
        _index_page(38, "1.系统维护服务方案，能结合项目实际需求 见投标文件（268-269）页"),
        _index_page(39, "2.系统维护服务方案，全方位覆盖服务器等基础运维工作 见投标文件（269-173）页"),
    ]
    assert collect_index_pointer_ranges(pages, ["系统维护服务方案"]) == [(268, 269), (269, 273)]


def _bid_pages(total: int = 300) -> list[dict]:
    return [{"document_id": 7, "page_no": n, "text": f"投标文件正文第{n}页，其他内容。",
             "source": "text", "sha256": "c" * 64} for n in range(1, total + 1)]


def test_direct_subjective_pages_include_index_pointer_window():
    pages = _bid_pages()
    pages[38]["text"] = "2.系统维护服务方案，全方位覆盖服务器等基础运维工作 见投标文件（269-173）页"
    for n in range(269, 274):
        pages[n - 1]["text"] = f"第{n}页：系统维护服务方案正文，运维保障与应急响应措施。"
    criterion = {"name": "系统维护服务方案（业务场景与基础运维）", "score_type": "subjective",
                 "max_score": "4", "description": "1.系统维护服务方案，能全面准确地阐述本项目的业务场景（得2 分）。"}
    selected = {int(p["page_no"]) for p in auto_review.direct_subjective_pages(criterion, pages)}
    assert set(range(269, 274)) <= selected


def test_direct_subjective_pages_without_index_are_unchanged_in_scope():
    pages = _bid_pages(20)
    criterion = {"name": "运维方案", "score_type": "subjective", "max_score": "4",
                 "description": "运维方案，覆盖全面（得4分）。"}
    assert auto_review._index_window_pages(criterion, pages) == []


# ---- 单人证书分档：交 LLM，不走逐人统计 ----

DRIVER_TEXT = (
    "驻厂负责人具有软考中级证书（软件评测师或软件设计师或信息技术支持工程师）或工程师职称证书，"
    "并取得本项目运维所需云平台的产品认证或培训证书，且具备1 年及以上信息系统项目实施经验，得1 分；"
    "驻厂负责人具有软考中级证书（软件评测师或软件设计师或信息技术支持工程师）或工程师职称证书，"
    "并取得本项目运维所需云平台的产品认证或培训证书，且具备3 年以上信息系统项目实施经验，得2 分；"
    "驻厂负责人具有软考中级证书（软件评测师或软件设计师或信息技术支持工程师）或工程师职称证书，"
    "并取得本项目运维所需云平台的产品认证或培训证书，且具备5 年以上信息系统项目实施经验，得3 分。"
)


def test_single_person_certificate_tiers_are_not_routed_to_deterministic_plan():
    criterion = {"name": "维护服务机构的运维团队及人员配置情况", "score_type": "subjective",
                 "max_score": "6", "description": DRIVER_TEXT, "params": {}}
    assert build_objective_plan(criterion) is None


def test_project_technical_lead_certificate_tiers_are_not_routed():
    text = ("项目技术负责人具有软考高级证书（系统分析师或系统架构设计师或信息系统项目管理师）或高级工程师职称证书，"
            "且具备1 年及以上信息系统项目实施经验，得1 分；项目技术负责人具有软考高级证书（系统分析师或系统架构设计师"
            "或信息系统项目管理师）或高级工程师职称证书，且具备3 年及以上信息系统项目实施经验，得2 分；"
            "项目技术负责人具有软考高级证书（系统分析师或系统架构设计师或信息系统项目管理师）或高级工程师职称证书，"
            "且具备5 年及以上信息系统项目实施经验，得3 分。")
    criterion = {"name": "项目技术负责人", "score_type": "subjective", "max_score": "3",
                 "description": text, "params": {}}
    assert build_objective_plan(criterion) is None


# ---- 团队配置类的证书证据页（团队表起向后窗口，只取可读页）----

TEAM_CRIT = {"name": "维护服务机构的运维团队及人员配置情况", "score_type": "subjective", "max_score": "6",
             "description": DRIVER_TEXT}


def _doc_page(page_no: int, text: str, **extra) -> dict:
    return {"document_id": 9, "page_no": page_no, "text": text, "source": "text", **extra}


TEAM_TABLE_TEXT = "项目团队人员情况表 序号 姓名 学历 上岗证书 职称 本项目中的角色 从事专业工作年限。" * 3


def test_team_certificate_pages_take_readable_pages_after_team_table():
    pages = [
        _doc_page(10, "目录：2.10 项目团队情况........143"),
        _doc_page(99, TEAM_TABLE_TEXT),
        _doc_page(100, "张甲 本科 信息系统项目管理师证书 高级工程师，从事信息系统项目实施十年以上，"
                       "主持多个生产系统运维项目，具备云平台运维认证，附证书编号与发证日期，简历如下。"
                       "联系方式与工作经历详见后附页。"),
        _doc_page(101, "社保缴纳证明 2024年1月 2024年6月"),  # 太短，不可读
        _doc_page(102, "扫描页无文字", unreadable=True),
        _doc_page(200, "行业认证证书"),  # 窗口外
    ]
    picked = [p["page_no"] for p in auto_review._team_certificate_pages(TEAM_CRIT, pages)]
    assert picked == [99, 100]  # 团队表页 + 其后的证书页；短页/扫描页/目录页/窗口外均排除


def test_team_certificate_pages_capped_at_sixteen():
    pages = [_doc_page(99, TEAM_TABLE_TEXT)]
    body = "人员证书页 软考证书 社会保险缴纳证明 高级工程师职称证书 项目经历与业绩说明。"
    pages += [_doc_page(n, f"人员{n}。" + body * 4) for n in range(100, 140)]
    # 2026-12-05 测试4 c25/c26 扩窗：12→16（团队表后简历/证书/社保页更多）
    assert len(auto_review._team_certificate_pages(TEAM_CRIT, pages)) == 16


def test_team_certificate_pages_gating():
    pages = [_doc_page(99, "项目团队人员情况表 姓名 上岗证书")]
    assert auto_review._team_certificate_pages({**TEAM_CRIT, "name": "项目负责人"}, pages) == []
    assert auto_review._team_certificate_pages({**TEAM_CRIT, "description": "团队配置齐全得4分"}, pages) == []


# ---- 综合阶段的读取义务检查：主观直评条目不因整本不可读页失败（run226 实证）----

def test_reading_obligation_blocks_non_direct_criteria():
    state = {"unresolved_read_pages": [{"document_id": 1, "page_no": 3}]}
    assert auto_review._reading_obligation_blocks(state, {"score_type": "veto"}) is True
    assert auto_review._reading_obligation_blocks(state, {"score_type": "subjective"}) is True


def test_reading_obligation_spares_direct_subjective_criteria():
    state = {"unresolved_read_pages": [{"document_id": 1, "page_no": 3}]}
    assert auto_review._reading_obligation_blocks(state, {"score_type": "subjective", "_subjective_direct": True}) is False
    assert auto_review._reading_obligation_blocks(None, {"_subjective_direct": True}) is False
    assert auto_review._reading_obligation_blocks({"unresolved_read_pages": []}, {"_subjective_direct": True}) is False


# ---- 综合阶段：主观直评不因模型继续索取材料证据而失败（run227 实证）----

def test_subjective_direct_synthesis_settles_with_missing_material_evidence():
    class Gateway:
        def chat_json(self, system, user, response_model, **kwargs):
            return response_model(verdict="fail", reasoning="证书与发票未见，按已见描述计 0 分",
                                  score=0, missing_evidence=["驻厂负责人云平台认证证书"]), None

    rule = {"score_type": "subjective", "name": "维护服务机构的运维团队及人员配置情况",
            "max_score": "6", "_subjective_direct": True}
    result = auto_review._call(Gateway(), rule, [], data_class="synthetic", previous=None,
                               round_no=2, use_vision=False, summaries=[{"evidence": []}])
    assert result.missing_evidence == ["驻厂负责人云平台认证证书"]
    assert result.score == 0


def test_team_certificate_pages_accepts_project_technical_leader():
    """2026-12-05 测试4 c25：名称含“项目技术负责人”也应选团队表后的证书/社保页。"""
    crit = {
        "name": "项目技术负责人资质与业绩",
        "score_type": "subjective", "max_score": "3",
        "description": "项目技术负责人具有软考高级证书或高级工程师职称证书，"
                       "且具备3年及以上信息系统项目实施经验，得2分。须提供社保证明。",
    }
    pages = [_doc_page(99, TEAM_TABLE_TEXT)]
    body = "人员证书页 软考证书 社会保险缴纳证明 高级工程师职称证书 项目经历与业绩说明。"
    pages += [_doc_page(n, f"人员{n}。" + body * 4) for n in range(100, 110)]
    picked = [p["page_no"] for p in auto_review._team_certificate_pages(crit, pages)]
    assert 99 in picked and len(picked) > 1


def test_team_certificate_pages_still_gates_non_cert_clause():
    """无证书/职称条款的团队配置项不得被扩窗误选。"""
    crit = {
        "name": "团队配置齐全",
        "score_type": "subjective", "max_score": "5",
        "description": "服务团队健全合理，人员责任明确，团队成员分工明确的得4-5分。",
    }
    pages = [_doc_page(99, TEAM_TABLE_TEXT)]
    pages += [_doc_page(n, "人员证书页 软考证书 社会保险缴纳证明")
              for n in range(100, 110)]
    assert auto_review._team_certificate_pages(crit, pages) == []
