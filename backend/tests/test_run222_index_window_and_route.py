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


# ---- 团队人员表页（团队配置类的「负责人具有证书」分档）----

TEAM_CRIT = {"name": "维护服务机构的运维团队及人员配置情况", "score_type": "subjective", "max_score": "6",
             "description": DRIVER_TEXT}


def test_team_table_pages_are_selected_for_team_certificate_tiers():
    pages = [
        {"document_id": 9, "page_no": 99, "text": "项目团队人员情况表 序号 姓名 学历 上岗证书 职称", "source": "text"},
        {"document_id": 9, "page_no": 18, "text": "2.7.7.1 驻厂负责人张甲-经验证明............50", "source": "text"},
        {"document_id": 9, "page_no": 50, "text": "正文无关页", "source": "text"},
    ]
    picked = [p["page_no"] for p in auto_review._personnel_table_pages(TEAM_CRIT, pages)]
    assert picked == [99]


def test_personnel_table_gating_requires_team_name_and_single_person_certificate_clause():
    pages = [{"document_id": 9, "page_no": 99, "text": "项目团队人员情况表", "source": "text"}]
    not_team = {**TEAM_CRIT, "name": "项目负责人"}
    not_single_person = {**TEAM_CRIT, "description": "运维团队人员配置齐全，得4分。"}
    assert auto_review._personnel_table_pages(not_team, pages) == []
    assert auto_review._personnel_table_pages(not_single_person, pages) == []


def test_project_technical_lead_certificate_tiers_are_not_routed():
    text = ("项目技术负责人具有软考高级证书（系统分析师或系统架构设计师或信息系统项目管理师）或高级工程师职称证书，"
            "且具备1 年及以上信息系统项目实施经验，得1 分；项目技术负责人具有软考高级证书（系统分析师或系统架构设计师"
            "或信息系统项目管理师）或高级工程师职称证书，且具备3 年及以上信息系统项目实施经验，得2 分；"
            "项目技术负责人具有软考高级证书（系统分析师或系统架构设计师或信息系统项目管理师）或高级工程师职称证书，"
            "且具备5 年及以上信息系统项目实施经验，得3 分。")
    criterion = {"name": "项目技术负责人", "score_type": "subjective", "max_score": "3",
                 "description": text, "params": {}}
    assert build_objective_plan(criterion) is None
