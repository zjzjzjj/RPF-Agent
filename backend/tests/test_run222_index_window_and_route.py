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


# ---- L-2/L-3/L-5 定位层（2026-12-09，run3 派克 c23 / 航天 c24 / run1 龙即 c15）----

def _rec(no, text):
    return PageRec(no, text, "text")


def test_l2_tied_pointer_candidates_all_enter_the_window():
    """L-2：平局候选全部进窗口，不再取「文本序最前」。

    run3 派克 c23 实证：索引里「故障响应流程、应急预案」与「运维方案」两行到
    关键词距离都是 4 行，先出现的 133（属运维方案行）胜出、正确的 145 被丢弃
    → 该格 0 分（人工 4）。指针窗口页允许多条，平局不靠顺序猜。
    """
    index = _rec(19, (
        "详细评审索引表\n"
        "2.11.3.9 故障响应流程、应急预案 见投标文件（145）页\n"
        "2.11.3.9 故障响应流程、应急预案 见投标文件（166）页\n"
        "第19页\n"
    ))
    got = collect_index_pointer_ranges([index], ["故障响应流程、应急预案"], line_window=12)
    assert (145, 145) in got, got
    assert (166, 166) in got, "平局候选被丢弃（旧实现只取文本序最前）"


def test_l3_pointer_split_across_lines_with_label_row_is_recovered():
    """L-3：「（172-」与「173）页」被换行和条目序号打断，须拼回。

    run3 航天 c24 实证：`_RE_INDEX_RANGE_PAREN` 要求整段范围同一行，
    匹配不到 → 该格指针窗口为空。
    """
    index = _rec(20, (
        "详细评审索引表\n"
        "质量保证方案和措施  见投标文件（172-\n"
        "5\n"
        "173）页\n"
        "第20页\n"
    ))
    got = collect_index_pointer_ranges([index], ["质量保证方案和措施"], line_window=12)
    assert (172, 173) in got, got


def test_l5_window_ranks_keyword_hit_pages_first():
    """L-5：窗口按细则关键词命中度排序后截断，不按页码顺序硬截。

    run1 龙即 c15 实证：72 页可读指针页被 16 页上限按页码顺序截掉 56 页，
    与相关度无关；派克 c23 的正确页 145 排在 134 之后被截。
    """
    criterion = {
        "code": "c23", "name": "故障响应流程、应急预案", "score_type": "subjective",
        "max_score": "6",
        "description": "投标人制定故障响应流程、应急预案情况。",
    }
    pages = [{"document_id": 1, "page_no": 19,
              "text": "详细评审索引表\n故障响应流程、应急预案 见投标文件（140-152）页\n第19页",
              "source": "text"}]
    pages += [
        {"document_id": 1, "page_no": n,
         "text": ("故障响应流程 重大故障应急预案 分级响应\n" * 20) if n == 145
                 else ("其它章节正文内容\n" * 20),
         "source": "text"}
        for n in range(140, 153)
    ]
    window = auto_review._index_window_pages(
        criterion, pages, max_pages=3)
    got = [int(p["page_no"]) for p in window]
    assert 145 in got, f"含关键词的内容页被截掉：{got}"


def test_l4_keyword_matches_across_synonyms_and_line_breaks():
    """L-4：关键词命中容忍 、/与/和 与换行切断。

    run1 龙即 c16：细则「故障响应流程**与**应急预案」vs 索引
    「故障响应流程**、**应急预案」且被断成「应急预/案」——逐字匹配不中，
    指针窗口为空（Δ−1.10）。run2 速腾 c19 同理（关键词被拆到两行）。
    """
    index = _rec(30, (
        "详细评审索引表\n"
        "11.3 故障响应流程、应急预\n"
        "案 见投标文件（603-622）页\n"
        "第30页\n"
    ))
    got = collect_index_pointer_ranges(
        [index], ["故障响应流程与应急预案"], line_window=12)
    assert (603, 622) in got, got


def test_l4_index_table_split_keyword_still_finds_window():
    """run2 速腾 c19：索引把「服务质量管理体系及运维方案」断开，窗口须非空。"""
    index = _rec(40, (
        "详细评审索引表\n"
        "服务质量管理体系\n"
        "及运维方案 见投标文件（294-313）页\n"
        "第40页\n"
    ))
    got = collect_index_pointer_ranges(
        [index], ["服务质量管理体系及运维方案"], line_window=12)
    assert (294, 313) in got, got
