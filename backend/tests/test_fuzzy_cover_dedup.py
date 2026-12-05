# -*- coding: utf-8 -*-
"""满分 Σ≠100 防线回归（2026-12-04 测试2 PRJ-20261204-4QO8 Σ=104 实证）。

根因：LLM 把骨架行文本轻度改写（实测 c17 在「重点、**运维服务的**难点」插短语），
`_covers` 精确子串失配 → 行被误判「未覆盖」→ 缺口补齐重复生成同分条目
（c32「投标方案评析对招标人运维需求…」与 c17 同指 p135 同一行、同 4 分）→ Σ=104。

防线分层（摘除任一层对应断言必红）：
① 模糊覆盖抑制生成（fuzzy_only 双层口径，只抑制缺口补齐不改数据）；
② 同行同分重复裁剪（find_same_row_duplicates，行证明）；
③ 近重复兜底裁剪（find_near_duplicate_pairs，孤儿条目/存量包自愈）。
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db.models import Criterion, Document, ReviewRecord, RulePackage
from app.db.session import session_scope
from app.rules.model import ExtractedCriterion
from app.rules.reconcile import (
    find_near_duplicate_pairs,
    find_same_row_duplicates,
    reconcile_with_skeleton,
)
from app.rules.scoring_skeleton import parse_skeleton
from app.services import rule_service

FX = Path(__file__).parent / "fixtures" / "scoring_skeleton" / "multimedia_2025"

# 实测 c17（LLM 语义化命名，行文本轻度改写：「重点、运维服务的难点」插短语）
REAL_C17_NAME = "运维需求与重难点分析及解决措施"
REAL_C17_DESC = (
    "对招标人运维需求、运维服务的重点、运维服务的难点进行科学、合理、准确地分析描述，"
    "并提出符合项目特点，针对性强，切实可行的解决措施进行综合评审。"
    "结合需求提供完整详细的运维方案得0-2分；有分析重难点工作的方案及解决措施，"
    "且措施具有合理可行得0-2分。未提供投标方案的不得分。"
)
# 实测 c32（缺口补齐生成条目：名称=组名+行文前缀，描述=骨架行原文）
REAL_C32_NAME = "投标方案评析对招标人运维需求、运维服务的重点、难点进行科学、"
REAL_C32_DESC = (
    "对招标人运维需求、运维服务的重点、难点进行科学、 合理、准确地分析描述，"
    "并提出符合项目特点，针对性 强，切实可行的解决措施进行综合评审。"
    "结合需求提供 完整详细的运维方案得 0-2 分；有分析重难点工作的方 案及解决措施，"
    "且措施具有合理可行得 0-2 分。未提供 的不得分。"
)

# 测试3（二维码平台 2025-2028）真实兄弟行：同分/同页/同类别，计分正文不同，
# 仅【证明材料】样板段逐字相同——被 0.9 阈值误判为近重复（2026-12-05 Σ=96）。
REAL_T3_LEADER_NAME = "项目负责人业绩"
REAL_T3_LEADER_DESC = (
    "项目负责人具有五年及以上工作经验且作为项目负责人具有类似系统运维项目的实施/服务经验的，"
    "每提供一个案例得2分，最高得4分。"
    "【证明材料】1）须提供类似项目的实施/服务经验的业绩证明文件复印件并加盖投标人公章,"
    "项目负责人须同时提供具有五年及以上工作经验的证明材料；"
    "2）业绩证明文件须能够反映项目负责人/项目团队人员姓名，若无法反映，则同时提供业主证明文件。"
    "3）应为投标人单位员工，提供投标人为其缴纳的近六个月的社保缴纳证明（复印件加盖公章），"
    "否则该项不得分。4）以上提供的证明材料需能体现相关评审因素，"
    "不提供或者不能提供有效证明的，不得分。"
)
REAL_T3_LEADER_QUOTE = (
    "项目负责人具有五年及以上工作经验且作为项目负责人具有类似系统运维项目的实施/服务经验的，"
    "每提供一个案例得2 分，最高得4 分。"
)
REAL_T3_TEAM_NAME = "项目团队业绩"
REAL_T3_TEAM_DESC = (
    "项目团队成员（除项目负责人外）有类似系统项目实施/服务经验的，每提供一个案例得2分，"
    "最高4分。"
    "【证明材料】1）须提供类似项目的实施/服务经验的业绩证明文件复印件并加盖投标人公章,"
    "项目负责人须同时提供具有五年及以上工作经验的证明材料；"
    "2）业绩证明文件须能够反映项目负责人/项目团队人员姓名，若无法反映，则同时提供业主证明文件。"
    "3）应为投标人单位员工，提供投标人为其缴纳的近六个月的社保缴纳证明（复印件加盖公章），"
    "否则该项不得分。4）以上提供的证明材料需能体现相关评审因素，"
    "不提供或者不能提供有效证明的，不得分。"
)
REAL_T3_TEAM_QUOTE = "项目团队成员（除项目负责人外）有类似系统项目实施/服务经验的，每提供一个案例得2 分，最高4 分。"


def _skeleton_and_pages():
    tables = {int(k): v for k, v in json.loads(
        (FX / "tables_p135_137.json").read_text(encoding="utf-8")).items()}
    pages = {int(k): v for k, v in json.loads(
        (FX / "pages_p135_137.json").read_text(encoding="utf-8")).items()}
    sk = parse_skeleton(tables, pages)
    assert sk is not None
    return sk, sorted(pages.items())


def _total(out) -> Decimal:
    return sum((c.max_score or Decimal(0) for c in out
                if c.score_type in ("formula", "count", "subjective")), Decimal(0))


def test_fuzzy_rewrite_suppresses_gapfill_duplicate() -> None:
    """① 主防线：LLM 轻度改写行文本 → 模糊覆盖命中 → 不再缺口补齐重复生成。

    实测 c17 形态（插短语破坏 40 字切片精确匹配）；无防线时 Σ=104。
    """
    sk, pages = _skeleton_and_pages()
    out, report = reconcile_with_skeleton(
        [ExtractedCriterion(
            name=REAL_C17_NAME, category="technical", score_type="subjective",
            max_score=Decimal("4"), description=REAL_C17_DESC, page_hint=135,
        )],
        document_id=1, pages=pages, skeleton=sk)
    # 行 3（投标方案评析 4 分行）不生成重复条目 → Σ 闭合 100
    assert _total(out) == Decimal("100")
    assert report["final_sum"] == 100.0
    assert not any(n.startswith("投标方案评析对招标人") for n in report["generated"])
    # 模糊命中留痕（双层口径：只抑制生成，不驱动改分/改类型）
    hit = [e for e in report["fuzzy_covered"] if e["name"] == REAL_C17_NAME]
    assert hit and hit[0]["score"] == 4.0
    assert not report["duplicate_pruned"]  # 生成被抑制，无需裁剪


def test_fuzzy_rewrite_disabled_falls_back_to_old_behavior(monkeypatch) -> None:  # noqa: ANN001
    """回滚开关 BID_EVAL_FUZZY_COVER=0 → 旧行为（生成重复 → Σ=104）原样保留。"""
    monkeypatch.setenv("BID_EVAL_FUZZY_COVER", "0")
    sk, pages = _skeleton_and_pages()
    out, report = reconcile_with_skeleton(
        [ExtractedCriterion(
            name=REAL_C17_NAME, category="technical", score_type="subjective",
            max_score=Decimal("4"), description=REAL_C17_DESC, page_hint=135,
        )],
        document_id=1, pages=pages, skeleton=sk)
    assert _total(out) == Decimal("104")  # 旧行为：4 分行被计两次
    assert any(n.startswith("投标方案评析对招标人") for n in report["generated"])


def test_same_row_duplicate_pruned_end_to_end() -> None:
    """② 同行同分重复（行证明）：同指一行、同满分、内容近重复 → 裁生成形态保语义命名。"""
    sk, pages = _skeleton_and_pages()
    # 生成形态条目在前也必须被裁（保非生成条目是内容判据不是顺序判据）
    out, report = reconcile_with_skeleton(
        [ExtractedCriterion(
            name=REAL_C32_NAME, category="technical", score_type="subjective",
            max_score=Decimal("4"), description=REAL_C32_DESC, page_hint=135,
        ), ExtractedCriterion(
            name=REAL_C17_NAME, category="technical", score_type="subjective",
            max_score=Decimal("4"), description=REAL_C17_DESC, page_hint=135,
        )],
        document_id=1, pages=pages, skeleton=sk)
    assert _total(out) == Decimal("100")
    pruned = report["duplicate_pruned"]
    assert len(pruned) == 1
    assert pruned[0]["kept"] == REAL_C17_NAME
    assert pruned[0]["dropped"] == REAL_C32_NAME
    names = [c.name for c in out]
    assert REAL_C17_NAME in names and REAL_C32_NAME not in names


def test_near_duplicate_orphans_pruned() -> None:
    """③ 近重复兜底：无行映射的孤儿同分同类别同页条目 → 裁一保一。"""
    sk, pages = _skeleton_and_pages()
    a = ExtractedCriterion(
        name="投标文件编制完整性", category="technical", score_type="subjective",
        max_score=Decimal("2"),
        description="投标文件按招标文件要求编制，内容完整清晰、装订整齐的得2分。",
        page_hint=136)
    b = ExtractedCriterion(
        name="投标文件编制装订", category="technical", score_type="subjective",
        max_score=Decimal("2"),
        description="投标文件按招标文件要求编制，内容完整、清晰、装订整齐的得 2 分。",
        page_hint=136)
    out, report = reconcile_with_skeleton(
        [a, b], document_id=1, pages=pages, skeleton=sk)
    pruned = report["duplicate_pruned"]
    assert len(pruned) == 1
    assert {pruned[0]["kept"], pruned[0]["dropped"]} == {
        "投标文件编制完整性", "投标文件编制装订"}
    assert sum(1 for c in out if c.name in ("投标文件编制完整性", "投标文件编制装订")) == 1


def test_near_duplicate_different_score_not_pruned() -> None:
    """保守口径：分值不等的近重复可能是合法并存（子项拆分等）→ 不裁，留待 TOTAL_SCORE。"""
    sk, pages = _skeleton_and_pages()
    a = ExtractedCriterion(
        name="投标文件编制完整性", category="technical", score_type="subjective",
        max_score=Decimal("2"),
        description="投标文件按招标文件要求编制，内容完整清晰、装订整齐的得2分。",
        page_hint=136)
    b = ExtractedCriterion(
        name="投标文件编制装订", category="technical", score_type="subjective",
        max_score=Decimal("3"),
        description="投标文件按招标文件要求编制，内容完整、清晰、装订整齐的得 2 分。",
        page_hint=136)
    out, report = reconcile_with_skeleton(
        [a, b], document_id=1, pages=pages, skeleton=sk)
    assert not report["duplicate_pruned"]
    assert sum(1 for c in out if c.name in ("投标文件编制完整性", "投标文件编制装订")) == 2


def test_subitem_split_not_pruned() -> None:
    """2+2 拆 4 分行是合法子项拆分（Σ 已闭合）→ find_same_row_duplicates 不裁。"""
    sk, pages = _skeleton_and_pages()
    row = sk.rows[3]  # 投标方案评析 4 分行（0-2+0-2 两个子项）
    items = [
        ExtractedCriterion(
            name=f"投标方案评析子项{i}", category="technical",
            score_type="subjective", max_score=Decimal("2"),
            description=row.text, page_hint=135)
        for i in (1, 2)
    ]
    plan = find_same_row_duplicates(items, sk.rows, {3: [0, 1]})
    assert plan == []  # max≠行集满分，不是「整集满分声明」重复
    out, report = reconcile_with_skeleton(
        items, document_id=1, pages=pages, skeleton=sk)
    assert not report["duplicate_pruned"]
    assert _total(out) == Decimal("100")


# ---------------------------------------------------------------------------
# 存量包自愈（normalize_package ⑥b）——测试2 包 69 真实条目文本
# ---------------------------------------------------------------------------

@pytest.fixture()
def seeded_duplicate(client):  # noqa: ANN001
    """复刻包 69 的 c17/c32 重复对（Σ=104 的存量形态）。"""
    pid = client.post("/api/projects", json={"name": "dup-selfheal"}).json()["id"]
    with session_scope() as s:
        doc = Document(project_id=pid, kind="tender", original_filename="t.pdf",
                       stored_path="t.pdf", sha256="1" * 64, parse_status="parsed")
        s.add(doc)
        s.flush()
        pkg = RulePackage(project_id=pid, version=1, status="draft",
                          origin="document", source_document_id=doc.id,
                          created_by="tester")
        s.add(pkg)
        s.flush()
        s.add(Criterion(package_id=pkg.id, code="c17", category="technical",
                        name=REAL_C17_NAME, description=REAL_C17_DESC,
                        max_score=Decimal("4"), score_type="subjective",
                        is_veto=False, source_quote=None,
                        origin="document", status="verified", sort_order=1))
        s.add(Criterion(package_id=pkg.id, code="c32", category="technical",
                        name=REAL_C32_NAME, description=REAL_C32_DESC,
                        max_score=Decimal("4"), score_type="subjective",
                        is_veto=False,
                        source_quote="对招标人运维需求、运维服务的重点、难点进行科学、合理、准确地分析描述",
                        origin="document", status="verified", sort_order=2))
        # 其余满分成份（Σ=104 的真实形态）：裁剪只在超满分时补救
        s.add(Criterion(package_id=pkg.id, code="c99", category="commercial",
                        name="其他商务评分", description="其他商务评分合计。",
                        max_score=Decimal("96"), score_type="subjective",
                        is_veto=False, source_quote=None,
                        origin="document", status="verified", sort_order=99))
        s.flush()
        return pid, pkg.id


def _crit_by_code(pkg_id: int, code: str) -> Criterion:
    with session_scope() as s:
        return s.execute(
            select(Criterion).where(
                Criterion.package_id == pkg_id, Criterion.code == code)
        ).scalar_one()


def test_normalize_prunes_real_duplicate_pair(seeded_duplicate) -> None:  # noqa: ANN001
    """存量自愈：c32（生成形态）退役、c17（语义命名）保留并吸收缺失字段，留痕。"""
    _pid, pkg_id = seeded_duplicate
    stats = rule_service.normalize_package(pkg_id, actor="tester")
    assert stats["duplicates_pruned"] == 1

    c17 = _crit_by_code(pkg_id, "c17")
    c32 = _crit_by_code(pkg_id, "c32")
    assert c32.status == "retired"
    assert c17.status != "retired"
    assert c17.source_quote  # 退役条目的 quote 并入保留条目
    with session_scope() as s:
        recs = s.execute(
            select(ReviewRecord).where(ReviewRecord.subject_id == str(c32.id))
        ).scalars().all()
        assert any(r.reason.startswith("自动裁剪：与") for r in recs)

    # Σ 归位（104 → 100）+ 幂等
    with session_scope() as s:
        total = s.execute(
            select(Criterion.max_score).where(
                Criterion.package_id == pkg_id, Criterion.status != "retired",
                Criterion.score_type.in_(("formula", "count", "subjective")),
                Criterion.is_veto.is_(False))
        ).scalars().all()
        assert sum(total) == Decimal("100")
    stats2 = rule_service.normalize_package(pkg_id, actor="tester")
    assert stats2["duplicates_pruned"] == 0


# ---------------------------------------------------------------------------
# 测试3 兄弟行误裁回归（2026-12-05 Σ=96）：同分同页 + 仅【证明材料】样板相同
# ---------------------------------------------------------------------------

def test_shared_material_block_not_near_duplicate() -> None:
    """无行上下文近重复：证明材料的公共样板段不构成重复证据（引文亦不同）。"""
    a = ExtractedCriterion(
        name=REAL_T3_LEADER_NAME, category="technical", score_type="count",
        max_score=Decimal("4"), description=REAL_T3_LEADER_DESC,
        quote=REAL_T3_LEADER_QUOTE, page_hint=94)
    b = ExtractedCriterion(
        name=REAL_T3_TEAM_NAME, category="technical", score_type="count",
        max_score=Decimal("4"), description=REAL_T3_TEAM_DESC,
        quote=REAL_T3_TEAM_QUOTE, page_hint=94)
    assert find_near_duplicate_pairs([a, b]) == []

    # 反证：去掉【证明材料】后两条计分正文相似度确实低于阈值，
    # 误裁来自样板文稀释（不是阈值本身放得太宽）
    from app.rules.reconcile import _pair_coverage, _item_desc_n
    assert _pair_coverage(_item_desc_n(a), _item_desc_n(b)) < 0.9


def test_normalize_keeps_sibling_rows_reaching_full_score(client) -> None:  # noqa: ANN001
    """满分硬闸：Σ=100 时近重复裁剪一律不动（测试3 c27/c28 误裁 96 回归锚）。"""
    pid = client.post("/api/projects", json={"name": "sibling-rows"}).json()["id"]
    with session_scope() as s:
        doc = Document(project_id=pid, kind="tender", original_filename="t.pdf",
                       stored_path="t.pdf", sha256="2" * 64, parse_status="parsed")
        s.add(doc)
        s.flush()
        pkg = RulePackage(project_id=pid, version=1, status="draft",
                          origin="document", source_document_id=doc.id,
                          created_by="tester")
        s.add(pkg)
        s.flush()
        s.add(Criterion(package_id=pkg.id, code="c27", category="technical",
                        name=REAL_T3_LEADER_NAME, description=REAL_T3_LEADER_DESC,
                        max_score=Decimal("4"), score_type="count", is_veto=False,
                        source_quote=REAL_T3_LEADER_QUOTE, source_page=94,
                        origin="document", status="verified", sort_order=1))
        s.add(Criterion(package_id=pkg.id, code="c28", category="technical",
                        name=REAL_T3_TEAM_NAME, description=REAL_T3_TEAM_DESC,
                        max_score=Decimal("4"), score_type="count", is_veto=False,
                        source_quote=REAL_T3_TEAM_QUOTE, source_page=94,
                        origin="document", status="verified", sort_order=2))
        s.add(Criterion(package_id=pkg.id, code="c99", category="commercial",
                        name="其他商务评分", description="其他商务评分合计。",
                        max_score=Decimal("92"), score_type="subjective",
                        is_veto=False, source_quote=None,
                        origin="document", status="verified", sort_order=99))
        s.flush()
        pkg_id = pkg.id

    stats = rule_service.normalize_package(pkg_id, actor="tester")
    assert stats["duplicates_pruned"] == 0
    c28 = _crit_by_code(pkg_id, "c28")
    assert c28.status != "retired"
    with session_scope() as s:
        total = s.execute(
            select(Criterion.max_score).where(
                Criterion.package_id == pkg_id, Criterion.status != "retired",
                Criterion.score_type.in_(("formula", "count", "subjective")),
                Criterion.is_veto.is_(False))
        ).scalars().all()
        assert sum(total) == Decimal("100")
