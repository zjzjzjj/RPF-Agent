# -*- coding: utf-8 -*-
"""评分类别的确定性校正。

根因（2026-10-21 真实项目 PRJ-20261021-A1G9）：`category` 完全由 LLM 自报，
招标文件「1、商务部分（10 分）」下的业绩/认证两条被标成 technical——排名/报告/
前端全按 category 分桶，商务桶因此恒 0；`merger` 按 category 硬过滤又导致模板的
commercial 项在合并时被整条弃用。

类别其实不需要猜：评分项的 `source_node_id` 指向的节点标题就是「1、商务部分
（10 分）」「2、技术部分（40 分）」「3、报价部分（50 分）」这类章节标题，逐级
前缀回退查标题关键词即可确定。这里只做"有把握才改"，全部改动留痕。
"""
from __future__ import annotations

import logging
import re
from typing import Iterable

from sqlalchemy import select

from app.db.models import Criterion, DocNode, DocumentPage, ReviewRecord
from app.db.session import session_scope
from app.parsing.normalize import normalize_no_ws

log = logging.getLogger("bid_eval.rules.category_map")

# 顺序即优先级：同一标题命中多个关键词时取先声明者。
# 关键词必须足够"章节标题化"，避免正文里的"商务报价"之类叙述误触发。
CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("price", ("报价部分", "价格部分", "报价评分", "报价分", "价格分", "投标报价得分", "评审价格")),
    ("commercial", ("商务部分", "商务分", "商务标", "商务项")),
    ("technical", ("技术部分", "技术分", "技术标", "技术项", "服务部分",
                   # 样品分部归技术桶（2026-11-23 用户拍板：样品评审放在技术分之下；
                   # 测试12 利群 p119「4、样品部分（10分）」——不加词表时节点标题/
                   # 引文回扫都认不出样品章节，落回 LLM 自报的 price）。
                   # 只收"章节标题化"的形态，避免正文「投标样品要求」等误触发。
                   "样品部分", "样品评审")),
    ("qualification", ("资格审查", "资格要求", "资格条件", "资格文件", "资格性")),
    ("compliance", ("符合性审查", "符合性", "响应性审查", "形式审查")),
]

# 标题行长度上限（"3、报价部分（50 分）"=11 字；24 足以容纳带序号的章节标题）
_MAX_TITLE_LEN = 24
# 含句读的行是 prose，不是标题
_PROSE_MARKS = ("。", "，", "；")
# 通道 B：从引文位置向前最多回扫的行数（防跨章节误配）
_MAX_BACKSCAN_LINES = 60

# ── P0-3（2026-12-09 西奥001 实证）回扫候选与边界 ──────────────────────────
# 病灶：DB 页文本把表格因素名与明细空格拼接成超长行（"技术部分总体评审 评标委员…"）
# 过不了 _MAX_TITLE_LEN；回扫一路掉到上方折行残片 "置报价评分标"（含「报价评分」）
# → 技术项被判 price。修复：候选 = 整行 + 首空格段 + 相邻短行折行合并；
# 遇章节编号行止扫，不把上一分部的标题安到本分部条目上。
_RE_SECTION_NUM = re.compile(r"^\d+(?:\.\d+)+$")      # 纯编号行 "2.2.4"（至少两级，"1" 序号不停）
_RE_PAREN_NUM = re.compile(r"^[（(]\d+[）)]$")          # 分部序号行 "（1）"
_RE_SECTION_START = re.compile(r"^\d+(?:\.\d+)+\s")    # 编号+标题行 "2.2.3 投标报价的偏差率计算公式"
_MERGE_MAX_LEN = 12       # 折行合并：相邻短行单行上限
_MERGE_WINDOW = 4         # 最多向上吞并的行数
_SEGMENT_MIN_LEN = 2      # 首空格段最短长度（防把孤立短词当标题）


def _line_title_candidates(lines: list[str], j: int) -> list[str]:
    """lines[j] 的标题候选（近端优先）：整行 → 首空格段 → 向上折行合并。

    - 首空格段：表格单元格拼接行的前段通常是因素名/标题；
    - 折行合并：向上吞并连续短行（≤12 字、无句读），按文档顺序拼接，
      容错 PDF 把标题拆成 "旧电梯回收处/置报价评分标/准（2 分）" 的形态。
    候选最终仍过 category_from_titles 的句读/长度/关键词三重检查。
    """
    line = lines[j].strip()
    if not line:
        return []
    cands = [line]
    if " " in line:
        head = line.split(" ", 1)[0].strip()
        if len(head) >= _SEGMENT_MIN_LEN:
            cands.append(head)
    merged = [line]
    for k in range(1, _MERGE_WINDOW + 1):
        if j - k < 0:
            break
        prev = lines[j - k].strip()
        if not prev or len(prev) > _MERGE_MAX_LEN or any(m in prev for m in _PROSE_MARKS):
            break
        if _is_section_boundary(prev):
            break  # 不跨章节编号行合并（防把上一分部标题拉进本分部候选）
        if len(prev) + sum(len(p) for p in merged) > _MAX_TITLE_LEN:
            break
        merged.insert(0, prev)
        cand = "".join(merged)
        if cand != line:
            cands.append(cand)
    return cands


def _is_section_boundary(line: str) -> bool:
    """章节编号行（回扫止于此，不跨分部借标题）。编号+标题行须无句读。"""
    if _RE_SECTION_NUM.match(line) or _RE_PAREN_NUM.match(line):
        return True
    if _RE_SECTION_START.match(line):
        return not any(m in line for m in _PROSE_MARKS)
    return False


def category_from_titles(titles: Iterable[str | None]) -> str | None:
    """标题链 → 类别。titles[0] 最深（自身标题），祖先排后。"""
    for title in titles:
        if not title:
            continue
        t = title.strip()
        if not t or len(t) > _MAX_TITLE_LEN:
            continue
        if any(mark in t for mark in _PROSE_MARKS):
            continue  # 「本项目的商务部分包括…，具体见下表」这类正文句子不是标题
        for cat, kws in CATEGORY_KEYWORDS:
            if any(k in t for k in kws):
                return cat
    return None


def load_node_titles(document_id: int) -> dict[str, str]:
    """document 全部节点的 {node_id: title}（一次加载，供链式回退）。"""
    with session_scope() as s:
        rows = s.execute(
            select(DocNode.node_id, DocNode.title).where(DocNode.document_id == document_id)
        ).all()
    return {nid: (title or "") for nid, title in rows}


def category_from_node_chain(by_id: dict[str, str], node_id: str | None) -> str | None:
    """通道 A：node_id 逐级前缀回退查标题（`…:I5:N1` → `…:I5` → `…:SEC6` …）。"""
    if not node_id or node_id.startswith("法条://"):
        return None
    chain: list[str] = []
    cur = node_id
    while cur:
        title = by_id.get(cur)
        if title:
            chain.append(title)
        if ":" not in cur:
            break
        cur = cur.rsplit(":", 1)[0]
    return category_from_titles(chain)


def category_from_quote_position(
    pages: list[tuple[int, str]], quote: str, page_no: int | None
) -> str | None:
    """通道 B：在引文所在页向前回扫最近的类别标题行（node 定位失败时的兜底）。"""
    q = normalize_no_ws(quote or "")[:40]
    if not q:
        return None
    wanted = {page_no} if page_no else set()
    for pno, text in pages:
        if wanted and pno not in wanted:
            continue
        norm = normalize_no_ws(text or "")
        pos = norm.find(q)
        if pos < 0:
            continue
        lines = (text or "").split("\n")
        acc = 0
        line_idx = max(0, len(lines) - 1)
        for idx, line in enumerate(lines):
            acc += len(normalize_no_ws(line))
            if acc >= pos:
                line_idx = idx
                break
        for j in range(line_idx, max(-1, line_idx - _MAX_BACKSCAN_LINES), -1):
            line = lines[j].strip()
            if not line:
                continue
            for cand in _line_title_candidates(lines, j):
                cat = category_from_titles([cand])
                if cat:
                    return cat
            # 分部边界：越过章节编号行即停（本分部标题没找到时宁缺勿借）
            if _is_section_boundary(line):
                return None
        return None
    return None


def load_page_texts(document_id: int, around: set[int] | None = None) -> list[tuple[int, str]]:
    """document 的页文本（around 给定时只取邻域页，控制内存）。"""
    with session_scope() as s:
        q = select(DocumentPage.page_no, DocumentPage.text).where(
            DocumentPage.document_id == document_id
        )
        if around:
            pages: set[int] = set()
            for p in around:
                pages.update({p, p - 1, p + 1})
            q = q.where(DocumentPage.page_no.in_({p for p in pages if p > 0}))
        rows = s.execute(q).all()
    return [(int(p), text or "") for p, text in rows]


# 多分部节点判定：节点正文含 ≥2 个不同「X部分（N分）」章节标记时，节点标题只
# 描述了首个分部（真实文档节点切分会把商务表与技术表并在同一节点）——该节点
# 不再作 category 权威，退回引文位置通道；引文通道也给不出类别时保持 LLM 原值。
_RE_SECTION_PART = re.compile(r"(商务|技术|价格|报价|样品)部分\s*[（(]\s*\d+(?:\.\d+)?\s*分")
_SECTION_PART_CAT = {"商务": "commercial", "技术": "technical",
                     "价格": "price", "报价": "price", "样品": "technical"}


def node_part_categories(text: str | None) -> set[str]:
    """节点正文里出现的分部类别集合（用于识别多分部节点）。"""
    return {_SECTION_PART_CAT[m.group(1)]
            for m in _RE_SECTION_PART.finditer(text or "")}


def load_node_texts(document_id: int) -> dict[str, str]:
    """document 全部节点的 {node_id: text}（仅用于多分部判定）。"""
    with session_scope() as s:
        rows = s.execute(
            select(DocNode.node_id, DocNode.text).where(DocNode.document_id == document_id)
        ).all()
    return {nid: (text or "") for nid, text in rows}


def plan_category_fixes(
    criteria: list[Criterion],
    document_id: int,
    node_titles: dict[str, str] | None = None,
    page_texts: list[tuple[int, str]] | None = None,
    multi_part_nodes: set[str] | None = None,
) -> list[tuple[int, str, str, str]]:
    """计算应改的类别 → [(criterion_id, 旧, 新, 依据)]。只读，不动库。"""
    out: list[tuple[int, str, str, str]] = []
    multi = multi_part_nodes or set()
    for c in criteria:
        if c.origin not in ("document", "template"):
            continue  # 法规/人工条目不自动改
        # 不变式：formula 类型只属于价格评分（与 apply_category_to_extracted 同源）。
        # 报价得分常挂在「商务部分（0-50 分）」节点下（2026-11-11 烟丝仪器项目
        # PRJ-20261111-YIE5 实证），节点映射会给 commercial——而 enrich/落库/
        # normalize 全按 category=="price" 过门，类别错整条价格链路失效。
        # 先于节点映射判断，兼防已被标 price 的公式项被节点映射改回 commercial。
        if c.score_type == "formula":
            if c.category != "price":
                out.append((c.id, c.category, "price", "formula 类型强制归价格"))
            continue
        if not c.source_node_id and not (c.source_quote or "").strip():
            continue
        cat = None
        basis = ""
        # 多分部节点（正文含 ≥2 个「X部分（N分）」标记）的标题只描述了首个
        # 分部，不能当类别权威（2026-11-18 测试7-1 实证：商务节点正文含技术表，
        # 按标题强改会把技术 30 分全部归商务）。撤权后走引文位置通道。
        if c.source_node_id and c.source_node_id not in multi:
            cat = category_from_node_chain(node_titles or {}, c.source_node_id)
            if cat:
                basis = f"节点标题（{c.source_node_id}）"
        if cat is None and page_texts is not None:
            cat = category_from_quote_position(page_texts, c.source_quote or "", c.source_page)
            if cat:
                basis = "引文所在页的章节标题"
        if not cat or cat == c.category:
            continue
        out.append((c.id, c.category, cat, basis))
    return out


_AUTO_REASON_PREFIX = "自动校正"


def manual_edited_criterion_ids(package_id: int) -> set[int]:
    """被人工改动过的评分项——自动校正不得触碰。

    自动校正自身的留痕（reason 以"自动校正"开头）不算人工改动：否则在
    confirm 时用真实用户名调用 normalize，下一次就会把自己的修正当成人工决定。
    """
    with session_scope() as s:
        rows = s.execute(
            select(ReviewRecord.subject_id).where(
                ReviewRecord.subject_type == "criterion",
                ReviewRecord.actor != "auto",
                ReviewRecord.action.in_(("edit", "override", "accept", "confirm")),
                ~ReviewRecord.reason.startswith(_AUTO_REASON_PREFIX),
            )
        ).all()
    return {int(r[0]) for r in rows if str(r[0]).isdigit()}


def apply_category_from_nodes(package_id: int, actor: str = "auto") -> int:
    """对包内评分项按章节标题校正 category（幂等、全留痕）。返回改动条数。"""
    with session_scope() as s:
        from app.db.models import RulePackage

        pkg = s.get(RulePackage, package_id)
        if pkg is None or pkg.source_document_id is None:
            return 0
        doc_id = int(pkg.source_document_id)
        crits = s.execute(
            select(Criterion).where(
                Criterion.package_id == package_id,
                Criterion.status != "retired",
                Criterion.origin.in_(("document", "template")),
            )
        ).scalars().all()
        crit_list = list(crits)
    if not crit_list:
        return 0

    node_titles = load_node_titles(doc_id)
    node_texts = load_node_texts(doc_id)
    multi_part = {nid for nid, text in node_texts.items()
                  if len(node_part_categories(text)) >= 2}
    pages = load_page_texts(doc_id, around={c.source_page for c in crit_list if c.source_page})
    manual = manual_edited_criterion_ids(package_id)
    fixes = [
        f for f in plan_category_fixes(
            crit_list, doc_id, node_titles, pages, multi_part_nodes=multi_part)
        if f[0] not in manual
    ]
    if not fixes:
        return 0

    by_id = {c.id: c for c in crit_list}
    with session_scope() as s:
        for crit_id, old, new, basis in fixes:
            crit = s.get(Criterion, crit_id)
            if crit is None or crit.category == new:
                continue
            crit.category = new
            edit_json = dict(crit.edit_json or {})
            edit_json["category_from_node"] = {"old": old, "new": new, "basis": basis}
            crit.edit_json = edit_json
            s.add(crit)
            s.add(ReviewRecord(
                subject_type="criterion",
                subject_id=str(crit_id),
                action="edit",
                actor=actor,
                reason=f"自动校正：按招标文件章节标题修正评分类别（{basis}）",
                old_value_json={"category": old},
                new_value_json={"category": new},
            ))
            log.info("category 校正：criterion %s %s→%s（%s）", crit_id, old, new, basis)
    return len(fixes)


def in_memory_category_fixes(entries: list[dict], document_id: int) -> dict[int, str]:
    """只读内存校正：{criterion_id: 新 category}（合并匹配前的防御，不写库）。

    DB 的权威修复在 compile/normalize（apply_category_from_nodes）；这里兜住
    "没来得及自愈的包"——类别硬过滤会让模板条目直接落空被弃用。
    """
    if not entries or document_id <= 0:
        return {}
    node_titles = load_node_titles(document_id)
    node_texts = load_node_texts(document_id)
    multi_part = {nid for nid, text in node_texts.items()
                  if len(node_part_categories(text)) >= 2}
    pages = load_page_texts(
        document_id, around={e.get("source_page") for e in entries if e.get("source_page")}
    )
    out: dict[int, str] = {}
    for e in entries:
        cat = None
        if e.get("source_node_id") and e["source_node_id"] not in multi_part:
            cat = category_from_node_chain(node_titles, e["source_node_id"])
        if cat is None and e.get("source_quote"):
            cat = category_from_quote_position(pages, e["source_quote"], e.get("source_page"))
        if cat and cat != e.get("category"):
            out[e["id"]] = cat
    return out


def apply_category_to_extracted(criteria: list, document_id: int) -> int:
    """编译期（落库前）校正 ExtractedCriterion.category。

    必须在 `enrich_extracted`/`_persist_criterion` 之前跑：`category=="price"`
    是价格公式落盘的门槛，类别错了整条价格链路失效。此时还没有 source_node_id，
    走通道 B（引文位置回扫章节标题）。
    """
    if not criteria:
        return 0
    pages = load_page_texts(document_id)
    changed = 0
    for c in criteria:
        cat = category_from_quote_position(pages, c.quote or "", getattr(c, "page_hint", None))
        if cat and cat != c.category:
            log.info("category 编译期校正：%s %s→%s", c.name, c.category, cat)
            c.category = cat
            changed += 1
        # 不变式：formula ⇒ price（报价得分挂「商务部分」下时引文回扫会给
        # commercial，会拦死 enrich/落库/normalize 的价格链路——见 plan_category_fixes）
        if c.score_type == "formula" and c.category != "price":
            log.info("category 编译期校正：%s %s→price（formula 类型强制）", c.name, c.category)
            c.category = "price"
            changed += 1
    return changed
