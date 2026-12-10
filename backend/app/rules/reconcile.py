# -*- coding: utf-8 -*-
"""抽取对账 + 缺口补齐：LLM 抽取结果 ↔ 评标细则表格骨架。

多媒体维保项目实证：LLM 对 17 个计分行碎行抽漏/同名合并，总分 91≠100。
骨架（scoring_skeleton.py）是确定性权威台账——本模块在落库前对账：

1. **覆盖对账**：骨架每行的细则文本须被某条 criterion 的 name/description/quote
   命中（规范化子串/前缀回退）；父项粒度抽取（一条 max=组分值）整组判已覆盖，
   不强行拆行（保持抽取粒度）。
2. **缺口补齐**：未覆盖行 → 确定性生成条目（分值取骨架权威值；quote 从页文本
   反查原文 span 生成，保证 verify_citation 可逐字核验；score_type 按主/客观列
   +文本特征映射）。表外报价段无人覆盖 → 生成 formula 项。
3. **分值校正**：1:1 覆盖但分值不符 → 以骨架为准改写（留痕 report，不猜档位）。

骨架解析失败 / 开关关闭 → 原样返回（回退纯 LLM，不劣于现状）。
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from app import config
from app.parsing.normalize import normalize_no_ws, normalize_no_ws_with_map
from app.rules.model import ExtractedCriterion
from app.rules.scoring_skeleton import (
    LedgerEntry,
    ScoreSkeleton,
    SkeletonRow,
    extract_score_skeleton,
)

_RE_PER_ITEM = re.compile(r"每(?:个|项|人|条|家|份)?[^。；，,]{0,12}?得\s*(\d+(?:\.\d+)?)\s*分")
_RE_CERT_KW = re.compile(r"证书|认证|资质|职称|操作证|上岗证")
_RE_PERF_KW = re.compile(r"业绩|案例|合同|项目经验|类似项目")


def _norm(text: str) -> str:
    return normalize_no_ws(text or "")


def _find_span(page_text: str, needle: str) -> tuple[int, int] | None:
    """忽略空白定位 needle 在 page_text 中的原文 [start, end)。"""
    needle_n = _norm(needle)
    if not needle_n:
        return None
    norm, idx = normalize_no_ws_with_map(page_text)
    pos = norm.find(needle_n)
    if pos < 0:
        return None
    return idx[pos], idx[pos + len(needle_n) - 1] + 1


def _quote_for_row(row: SkeletonRow, pages_by_no: dict[int, str]) -> str | None:
    """从页文本反查骨架行细则的逐字原文（quote 须逐字可核验）。"""
    page_text = pages_by_no.get(row.page_no, "")
    texts = [page_text] if page_text else []
    texts += [t for p, t in sorted(pages_by_no.items()) if p != row.page_no]
    for hay in texts:
        span = _find_span(hay, row.text)
        if span:
            return hay[span[0]:span[1]]
        # 前缀回退（表格列文字插入打断整句时）
        core = _norm(row.text)
        for size in (40, 24, 14):
            if len(core) <= size:
                continue
            prefix = row.text[: size + 4]  # 归一化前多取几个字符弥补空白
            span = _find_span(hay, prefix)
            if span:
                return hay[span[0]:span[1]]
    return None


# ---------------------------------------------------------------------------
# 覆盖判定
# ---------------------------------------------------------------------------

def _row_cores(row: SkeletonRow) -> list[str]:
    """行文本的特征串（去 '（N）' 序号前缀后取多个切片，容忍中段差异）。"""
    t = re.sub(r"^[（(]\d{1,2}[）)]\s*", "", row.text or "")
    cores = []
    if len(_norm(t)) >= 8:
        cores.append(t[:40])
    if len(_norm(t)) >= 24:
        cores.append(t[8:48])
    return cores or [t]


def _covers(crit_text_n: str, row: SkeletonRow) -> bool:
    if not crit_text_n:
        return False
    for core in _row_cores(row):
        core_n = _norm(core)
        if core_n and core_n in crit_text_n:
            return True
    return False


# 模糊覆盖判定的最小正文长度（归一化字数）：短行不模糊，防同组样板句误配。
_FUZZY_COVER_MIN_BODY = 16
# 匹配块单块下限：过滤"、的得分类"等散字噪声块。
_FUZZY_COVER_MIN_BLOCK = 4
# 近重复条目（无骨架行上下文）的双向块覆盖阈值：高于跨行实测峰值 0.33 一个
# 安全带；两文本互相被对方覆盖 ≥0.9 才判重复。
_NEAR_DUPLICATE_MIN = 0.9


def _block_coverage(needle_n: str, hay_n: str) -> float:
    """needle 被 hay 按序覆盖的比例（difflib 匹配块、单块 ≥4 字）。"""
    from difflib import SequenceMatcher

    if not needle_n or not hay_n:
        return 0.0
    sm = SequenceMatcher(None, needle_n, hay_n, autojunk=False)
    matched = sum(b.size for b in sm.get_matching_blocks() if b.size >= _FUZZY_COVER_MIN_BLOCK)
    return matched / len(needle_n)


def _pair_coverage(a_n: str, b_n: str) -> float:
    """双向匹配块覆盖率的较小值（互相被对方覆盖的程度）。"""
    return min(_block_coverage(a_n, b_n), _block_coverage(b_n, a_n))


def _fuzzy_covers(crit_text_n: str, row: SkeletonRow) -> bool:
    """模糊覆盖兜底（2026-12-04 测试2 Σ=104≠100 根因）：LLM 常把细则行文本轻度
    改写（插入短语等），`_covers` 精确子串失配 → 行被误判「未覆盖」→ 缺口补齐
    重复生成同分条目。这里用 difflib 匹配块覆盖率（单块 ≥4 字的块求和 /
    行评分正文长度）兜底：实测同一行轻度改写 ≈1.0、跨行误配峰值 0.33。

    **只用于「抑制缺口补齐生成」**，不驱动改分/改类型/删条目（fuzzy_only 双层
    口径，见 reconcile_with_skeleton）——模糊命中不改数据，与「绝不静默删条目
    或猜分值」（本模块设计约束）兼容；证据链路禁模糊（auto_review 硬约束）
    不受影响，quote 核验仍走逐字。
    """
    if not crit_text_n or not config.fuzzy_cover_enabled():
        return False
    body = _row_scoring_body(row)
    if len(body) < _FUZZY_COVER_MIN_BODY:
        return False
    return _block_coverage(body, crit_text_n) >= config.fuzzy_cover_min()


# ---------------------------------------------------------------------------
# 同分重复条目判定（编译期裁剪 + normalize_package 存量自愈共用，防口径漂移）
# ---------------------------------------------------------------------------

# 【证明材料】段起首（骨架计分正文剥离 + 近重复比对共用）：同组评分子项常
# 共用一大段完全相同的证明材料样板文，它不承载"评的是不是同一行"的信息；
# 计入相似度会淹没计分正文的差异，把同分同页的兄弟行误判为重复——测试3
# 「项目负责人业绩」/「项目团队业绩」共 4 分 ×2 实证（2026-12-05，Σ=96）。
_RE_MATERIAL_HEAD = re.compile(r"【\s*证明材料\s*】")


def _strip_material_block(text: str) -> str:
    """去掉【证明材料】起至文末的附件要求段（无该标记原样返回）。"""
    raw = text or ""
    m = _RE_MATERIAL_HEAD.search(raw)
    return raw[: m.start()] if m else raw


def _item_name(item: Any) -> str:
    return str(getattr(item, "name", "") or "")


def _item_desc_n(item: Any) -> str:
    """description 的比对面：剥离【证明材料】样板段后再归一化。"""
    return _norm(_strip_material_block(str(getattr(item, "description", "") or "")))


def _item_quote(item: Any) -> Any:
    # ExtractedCriterion.quote / ORM Criterion.source_quote 统一取值。
    return getattr(item, "quote", None) or getattr(item, "source_quote", None)


def _item_text_n(item: Any) -> str:
    return _norm(f"{_item_name(item)}\n{getattr(item, 'description', '') or ''}"
                 f"\n{_item_quote(item) or ''}\n{getattr(item, 'required_evidence', '') or ''}")


def _item_content_n(item: Any) -> str:
    """近重复比对的内容面：description+quote+required_evidence（不含 name）。

    名称在生成条目与 LLM 条目之间**必然**不同（「组名+行文前缀」vs 语义化命名），
    计入相似度会稀释内容匹配——比对只看内容面。description/required_evidence
    里的【证明材料】样板段先剥离（同组兄弟行共用，不构成重复证据）。
    """
    desc = _strip_material_block(str(getattr(item, "description", "") or ""))
    evidence = _strip_material_block(str(getattr(item, "required_evidence", "") or ""))
    return _norm(f"{desc}\n{_item_quote(item) or ''}\n{evidence}")


def _item_max(item: Any) -> Decimal:
    v = getattr(item, "max_score", None)
    try:
        return Decimal(str(v)) if v is not None else Decimal(0)
    except Exception:  # noqa: BLE001
        return Decimal(0)


def _is_scoring_item(item: Any) -> bool:
    return (not getattr(item, "is_veto", False)
            and getattr(item, "score_type", None) in SCORING_TYPES
            and _item_max(item) > 0)


def _looks_generated(item: Any) -> bool:
    """缺口补齐生成条目的名称形态判别（无权威标记时的兜底）：
    `_generate_for_row` 的 name = 组名/子项名 + 行文首句 hint → 名称的**后缀**
    （≥12 归一化字）是描述的前缀。LLM 语义化名称（如「运维需求与重难点分析」）
    不是描述前缀，不命中。"""
    name_n = _norm(_item_name(item))
    desc_n = _item_desc_n(item)
    if len(name_n) < 16 or not desc_n:
        return False
    for k in range(len(name_n) - 11):
        if desc_n.startswith(name_n[k:]):
            return True
    return False


def merge_missing_fields(kept: Any, dropped: Any) -> None:
    """裁剪/退役时把退役条目的缺失字段并入保留条目（不改已有值）。"""
    if not getattr(kept, "description", None) and getattr(dropped, "description", None):
        kept.description = dropped.description
    if not _item_quote(kept) and _item_quote(dropped):
        if hasattr(kept, "quote"):
            kept.quote = _item_quote(dropped)
        else:
            kept.source_quote = _item_quote(dropped)
    if not getattr(kept, "required_evidence", None) and getattr(dropped, "required_evidence", None):
        kept.required_evidence = dropped.required_evidence
    # 价格公式参数：表外报价段双条目实证（2026-12-10 测试1）——一条只引评审
    # 因素句、另一条才带计价公式，反向裁剪时公式参数随退役条目丢失会让价格
    # 引擎退默认形态。缺失字段并入，不改已有值。
    for f in ("formula_type", "benchmark_method", "k", "upper_bound",
              "lower_bound", "deduct_rate", "deduct_rate_down", "deduct_rate_up",
              "rounding", "trim_ratio", "trim_count", "trim_threshold"):
        if getattr(kept, f, None) is None and getattr(dropped, f, None) is not None:
            setattr(kept, f, getattr(dropped, f))
    kp, dp = getattr(kept, "params", None), getattr(dropped, "params", None)
    if isinstance(kp, dict) and isinstance(dp, dict):
        for key, val in dp.items():
            if key not in kp or kp[key] in (None, "", [], {}):
                kp[key] = val


def _is_near_duplicate_content(a: Any, b: Any, *, quote_gate: bool = False) -> bool:
    """两条的内容近重复判定（描述面优先，描述缺失退内容面）。

    判据二选一：
    1. 双向块覆盖的较小值 ≥ _NEAR_DUPLICATE_MIN（互相高度包含 = 同一条目的
       改写/截断形态）；
    2. 较短者（≥16 归一化字）的文本整体是另一条的子串（截断型重复）。
    短文本（<16 字）只走判据 1——「X得1分」这类短句是一行的**一部分**，
    整体含于另一条不构成重复（片段/子句形态）。

    quote_gate：无行上下文（find_near_duplicate_pairs）时启用——两条都有
    ≥16 字引文时，引文之间也必须构成近重复；引文是评分表行的逐字原文，
    不同行必然引文不同（测试3 c27/c28 引文相似度仅 0.52）。有行上下文
    （同行重复裁剪）时行证明已更强，不启用，防不同引文片段误放走。
    """
    if quote_gate:
        qa = _norm(str(_item_quote(a) or ""))
        qb = _norm(str(_item_quote(b) or ""))
        if qa and qb and min(len(qa), len(qb)) >= _FRAGMENT_LONG_LEN:
            if _near_duplicate_kind_n(qa, qb) is None:
                return False
    da, db = _item_desc_n(a), _item_desc_n(b)
    if not da or not db:
        da, db = _item_content_n(a), _item_content_n(b)
    if not da or not db:
        return False
    return _near_duplicate_kind_n(da, db) is not None


def _near_duplicate_kind_n(da: str, db: str) -> str | None:
    """归一化文本的近重复形态：None | "symmetric" | "a_in_b" | "b_in_a"。"""
    if not da or not db:
        return None
    if _pair_coverage(da, db) >= _NEAR_DUPLICATE_MIN:
        return "symmetric"
    if len(da) < len(db):
        return "a_in_b" if (len(da) >= _FRAGMENT_LONG_LEN and da in db) else None
    if len(db) < len(da):
        return "b_in_a" if (len(db) >= _FRAGMENT_LONG_LEN and db in da) else None
    return None


def _pick_keeper(items: list[Any], i: int, j: int,
                 is_gen: Any) -> tuple[int, int]:
    """(kept, dropped) 保留侧选择（同行裁剪与近重复兜底共用，防口径漂移）。

    - 截断型（一方 ≥16 归一化字整体含于另一方）保**内容更全**的一方：截断条目
      的描述/引文只是原文一部分，作评分依据会系统性失真——完整性优先于命名
      美观（低覆盖片段 vs 整行生成项实证，2026-12-04）；
    - 对称改写（内容等价）保非生成条目（名称语义化，用户拍板 2026-12-04）、
      同侧保先出。
    """
    da, db = _item_desc_n(items[i]), _item_desc_n(items[j])
    if not da or not db:
        da, db = _item_content_n(items[i]), _item_content_n(items[j])
    kind = _near_duplicate_kind_n(da, db)
    if kind == "b_in_a":
        return i, j  # i 含 j：i 更全
    if kind == "a_in_b":
        return j, i  # j 含 i：j 更全
    if is_gen(i) and not is_gen(j):
        return j, i
    if is_gen(j) and not is_gen(i):
        return i, j
    return (i, j) if i < j else (j, i)  # 同侧保先出（与传参顺序无关）


def find_same_row_duplicates(
    items: list[Any],
    rows: list[SkeletonRow],
    covered_by: dict[int, list[int]],
    fuzzy_by: dict[int, list[int]] | None = None,
    generated: set[int] | None = None,
) -> list[tuple[list[int], list[int], int]]:
    """同一骨架行集被 ≥2 条「整集满分声明」条目覆盖 → 可证明重复，返回裁剪计划。

    返回 [(kept_idx_list, [dropped_idx...], row_index)]：
    - 候选＝覆盖行集非空且 max_score == 行集满分合计 的计分条目（「我独占这套行
      的全部分值」声明）——子项拆分（2+2 拆 4 分行）、片段（1+1+1）max ≠ 行集
      合计，天然不进候选，不裁（分值不等的多条仍由 multi_covered_rows 披露）；
    - 同行集内多条同分满分声明都指向同一行集的同一段分值 → 至少一条冗余
      （骨架权威：这套行只值这么多），保 1 条裁其余（用户拍板 2026-12-04
      「同一行被 ≥2 条计分条目覆盖时裁剪留痕」）；
    - 保留：对称改写保非生成条目（名称语义化）优先于缺口生成条目、同侧保
      先出；截断型保内容更全一方（_pick_keeper 统一口径）。
    """
    fuzzy_by = fuzzy_by or {}

    def _is_gen(ci: int) -> bool:
        if generated is not None:
            return ci in generated
        return _looks_generated(items[ci])

    rows_of: dict[int, set[int]] = {}
    for ri in range(len(rows)):
        for ci in dict.fromkeys(list(covered_by.get(ri, [])) + list(fuzzy_by.get(ri, []))):
            rows_of.setdefault(ci, set()).add(ri)

    groups: dict[frozenset, list[int]] = {}
    for ci, rs in rows_of.items():
        if not rs or not _is_scoring_item(items[ci]):
            continue
        rs_total = sum((rows[ri2].max_score or Decimal(0)) for ri2 in rs)
        if _item_max(items[ci]) != rs_total:
            continue  # 子项拆分/部分声明：不是整集满分重复，不裁
        groups.setdefault(frozenset(rs), []).append(ci)

    plan: list[tuple[list[int], list[int], int]] = []
    for rs, group in groups.items():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda ci: (_is_gen(ci), ci))
        kept: list[int] = []
        dropped: list[int] = []
        for ci in ordered:
            # 只裁「可证明冗余」：与已保条目内容近重复（同一句被抽两次）。
            # 内容差异大的是同行不同侧面的合法并存（无法从骨架判权威）→ 保留，
            # 由 multi_covered_rows 披露 + TOTAL_SCORE 阻断人工处理。
            dup = next((k for k in kept
                        if _is_near_duplicate_content(items[ci], items[k])), None)
            if dup is None:
                kept.append(ci)
                continue
            keep_i, drop_i = _pick_keeper(items, ci, dup, _is_gen)
            if keep_i == ci:
                kept.remove(dup)
                dropped.append(dup)
                kept.append(ci)
            else:
                dropped.append(ci)
        if dropped:
            plan.append((kept, dropped, next(iter(rs))))
    return plan


def find_near_duplicate_pairs(
    items: list[Any],
    generated: set[int] | None = None,
) -> list[tuple[int, int]]:
    """无骨架行上下文的保守近重复判定（normalize_package 存量自愈 + 编译期安全网）。

    同分计分条目两两：同 category、页距 ±1（两侧都有页码时），且内容近重复
    （双向块覆盖 ≥ _NEAR_DUPLICATE_MIN 或截断型整体含于对方）→ 判重复，
    返回 (kept_idx, dropped_idx)：对称改写保非生成条目（LLM，名称语义化，
    用户拍板 2026-12-04）、截断型保内容更全一方、同侧保先出（_pick_keeper
    统一口径）。低于阈值不裁——保守，宁可留待 TOTAL_SCORE 阻断。
    """

    def _is_gen(i: int) -> bool:
        if generated is not None:
            return i in generated
        return _looks_generated(items[i])

    def _page_of(item: Any) -> int | None:
        v = getattr(item, "source_page", None)
        if v is None:
            v = getattr(item, "page_hint", None)
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    out: list[tuple[int, int]] = []
    for i in range(len(items)):
        a = items[i]
        if not _is_scoring_item(a):
            continue
        for j in range(i + 1, len(items)):
            b = items[j]
            if not _is_scoring_item(b):
                continue
            if _item_max(a) != _item_max(b):
                continue
            if getattr(a, "category", None) != getattr(b, "category", None):
                continue
            pa, pb = _page_of(a), _page_of(b)
            if pa is not None and pb is not None and abs(pa - pb) > 1:
                continue
            if not _is_near_duplicate_content(a, b, quote_gate=True):
                continue
            out.append(_pick_keeper(items, i, j, _is_gen))
    return out


def _belongs_to_anchor(item: Any, key: str, text_n: str, core: str) -> bool:
    """条目归属声明单元（任一硬信号）：source_node_id == key；引文/描述 ⊆ 单元
    原文（≥16 归一化字，截断/切片归属）；名称含 label 核心（「报价部分」→「报价」
    ⊆「商务报价得分」/「报价得分」）或 == label。跨页续段的引文常不在 entry 的
    单页切片内，名称核心归属是它唯一的编译期信号。"""
    if getattr(item, "source_node_id", None) and getattr(item, "source_node_id", None) == key:
        return True
    dc = _item_content_n(item)
    if dc and text_n and len(dc) >= _FRAGMENT_LONG_LEN and dc in text_n:
        return True
    name_n = _norm(_item_name(item))
    if not name_n:
        return False
    if core and len(core) >= 2 and core in name_n:
        return True
    return _norm(key) in name_n


def _anchor_core(key: str) -> str:
    return _norm(re.sub(r"(部分|评审)$", "", key or ""))


def find_full_claim_duplicates(
    items: list[Any],
    anchors: list[tuple[str, str, Decimal | None]],
    generated: set[int] | None = None,
) -> list[tuple[int, int]]:
    """同一表外声明段被 ≥2 条「全额声明」计分条目覆盖 → 可证明重复，返回 (kept, dropped)。

    形态（2026-12-10 测试1 Σ=150 实证）：「3、报价部分（50 分）」横跨 p98-99，
    LLM 把这**一个**声明段抽成两条各独占 50 分的条目——「报价部分」引段首评审
    因素句、「商务报价得分」引计价公式段。两条内容不同文（近重复判定不命中）、
    又不在骨架表内（同行裁剪不适用），报价分被计两次（Σ=100 的文档变 150）。

    anchors: [(key, text, declared_max)] —— 声明单元（表外台账 entry / 跨页
    node）；key 为台账 label 或 node id，text 为单元原文，declared_max 为
    「（N 分）」声明分值。归属见 _belongs_to_anchor。
    候选：计分条目且 max_score == declared_max（「我独占这个单元的全部分值」
    全额声明）——子项拆分（20+30）与逐项计分（每案例 2 分）天然 max ≠ 声明值，
    不进候选。declared_max 缺失（None）整段不裁——宁可留待 TOTAL_SCORE 阻断
    人工处理，绝不静默猜分值。
    组内 ≥2 条全额 → 保 1 裁其余：非生成条目优先（名称语义化）、再保内容更全
    一方（同单元下描述/引文更长 = 对该段覆盖率更高，与 _pick_keeper 截断型
    「完整性优先」同口径——本形态实证带公式的长描述条目才是可执行评分依据）、
    同侧保先出。保留条目本身仍是全额声明，段覆盖不因裁剪产生缺口，故不受
    「裁剪不得破满分」硬闸约束（那是防内容近重复误裁的防线，本判据锚定声明
    分值，误裁面不同）。
    """
    def _is_gen(i: int) -> bool:
        if generated is not None:
            return i in generated
        return _looks_generated(items[i])

    out: list[tuple[int, int]] = []
    for key, text, declared_max in anchors:
        if declared_max is None:
            continue
        text_n = _norm(text or "")
        core = _anchor_core(key)
        group = [
            i for i in range(len(items))
            if _is_scoring_item(items[i])
            and _item_max(items[i]) == declared_max
            and _belongs_to_anchor(items[i], key, text_n, core)
        ]
        if len(group) < 2:
            continue
        ordered = sorted(
            group,
            key=lambda i: (_is_gen(i), -len(_item_content_n(items[i])), i))
        keep_i = ordered[0]
        for drop_i in ordered[1:]:
            out.append((keep_i, drop_i))
    return out


def find_claim_fragments(
    items: list[Any],
    anchors: list[tuple[str, str, Decimal | None]],
) -> list[tuple[int, int]]:
    """同一声明段的「续段/切片」条目归并计划，返回 (full_idx, frag_idx)。

    形态（2026-12-10 测试4 Σ=100 但 c53 缺满分实证）：「3、报价部分（48 分）」
    段横跨 p112-113，LLM 拆成全额条目（max=48，引段首+计价规则）+ 续段条目
    （max=None，引尾段「采用直线插入法计算报价得分…」）。续段不是独立计分项
    （评标细则的计分项必有分值声明，缺满分本身就是抽取缺陷），却被
    MAX_SCORE_MISSING + PRICE_PARAMS_INCOMPLETE（公式缺 max_score）双 error
    阻断确认。

    anchors 口径同 find_full_claim_duplicates。全额条目 = 归属 + max ==
    declared_max；续段条目 = 归属 + **max_score is None**（原始字段空值，
    0 分条目是有分值声明的合法形态，不算续段）。
    组内有全额条目才归并：续段并入全额（kept=全额条目），由调用方做文本
    追加合并（merge_fragment_into）——评分依据不因归并丢失。无全额条目
    不动（不猜分值，留 MAX_SCORE_MISSING 人工）。全额条目之间的重复由
    find_full_claim_duplicates 裁剪，这里不碰。
    """
    out: list[tuple[int, int]] = []
    for key, text, declared_max in anchors:
        if declared_max is None:
            continue
        text_n = _norm(text or "")
        core = _anchor_core(key)
        full = [
            i for i in range(len(items))
            if _is_scoring_item(items[i])
            and _item_max(items[i]) == declared_max
            and _belongs_to_anchor(items[i], key, text_n, core)
        ]
        if not full:
            continue
        frags = [
            i for i in range(len(items))
            if getattr(items[i], "max_score", None) is None
            and not getattr(items[i], "is_veto", False)
            and getattr(items[i], "score_type", None) in SCORING_TYPES
            and _belongs_to_anchor(items[i], key, text_n, core)
        ]
        if not frags:
            continue
        # 全额条目组内多条时由 find_full_claim_duplicates 先裁出唯一 kept；
        # 这里保守绑定内容最全的全额条目（同口径排序），调用方先跑重复裁剪
        # 再跑本函数时 kept 自然一致。
        keep_i = sorted(
            full, key=lambda i: (-len(_item_content_n(items[i])), i))[0]
        for frag_i in frags:
            if frag_i != keep_i:
                out.append((keep_i, frag_i))
    return out


def merge_fragment_into(kept: Any, dropped: Any) -> None:
    """续段归并：dropped 的独有文本**追加**进 kept（与 merge_missing_fields 的
    「缺失才补」不同——续段是同一声明段的尾段切片，kept 描述通常只覆盖段首，
    追加才能保留「直线插入法/离群重算」这类补充评分规则），公式等字段仍按
    缺失并入。重复文本（归一化后已含于 kept）不追加，防对称改写双份。"""
    dd = getattr(dropped, "description", None)
    if dd:
        kd = getattr(kept, "description", None)
        if _norm(dd) not in _norm(kd or ""):
            kept.description = f"{kd}\n{dd}" if kd else dd
    dq = _item_quote(dropped)
    if dq:
        attr = "quote" if hasattr(kept, "quote") else "source_quote"
        kq = getattr(kept, attr, None)
        if _norm(dq) not in _norm(kq or ""):
            setattr(kept, attr, f"{kq}\n{dq}" if kq else dq)
    merge_missing_fields(kept, dropped)


def _crit_text(c: ExtractedCriterion) -> str:
    return _norm(f"{c.name}\n{c.description or ''}\n{c.quote or ''}\n{c.required_evidence or ''}")


# 计分类型（进总分）；match/veto 是判断项，不计分（validators ⑨ 同口径）
SCORING_TYPES = ("formula", "count", "subjective")

# 严格章节标记："X部分（N 分）"（带分值后缀才算；正文"3.3 报价部分。"、"商务技术部分、"不算）
# 样品分部（测试12 利群 p119「4、样品部分（10分）」实证）：骨架 _PART_GROUP 早已
# 认识样品，这里漏配 → 样品行的类别校正回退到最近的「报价部分」标记被改成 price
# （报告 P0-3 整类缺失的根因之一）。样品按 2026-11-23 用户拍板归技术桶。
_RE_SECTION_MARK = re.compile(r"(商务|技术|价格|报价|样品)部分\s*[（(]\s*\d+(?:\.\d+)?\s*分")
_SECTION_CAT = {"商务": "commercial", "技术": "technical",
                "价格": "price", "报价": "price", "样品": "technical"}


class _PageIndex:
    """页文本的归一化索引 + 章节标记（一次构建，逐行查询）。"""

    def __init__(self, pages_by_no: dict[int, str]):
        self.ranges: dict[int, tuple[int, int]] = {}
        self.full = "\n".join(pages_by_no[p] for p in sorted(pages_by_no))
        parts: list[str] = []
        pos = 0
        for pno in sorted(pages_by_no):
            n = _norm(pages_by_no[pno] or "")
            self.ranges[pno] = (pos, pos + len(n))
            parts.append(n)
            pos += len(n)
        self.full_n = "".join(parts)
        # 章节标记（归一化坐标）
        self.marks: list[tuple[int, str]] = []
        for m in _RE_SECTION_MARK.finditer(self.full):
            self.marks.append((len(_norm(self.full[: m.start()])), _SECTION_CAT[m.group(1)]))

    def category_at(self, norm_pos: int) -> str | None:
        best, best_pos = None, -1
        for pos, cat in self.marks:
            if pos <= norm_pos and pos > best_pos:
                best_pos, best = pos, cat
        return best

    def find(self, probe: str, page_no: int | None = None) -> int | None:
        pn = _norm(probe)
        if not pn:
            return None
        if page_no in self.ranges:
            s, e = self.ranges[page_no]
            local = self.full_n.find(pn, s, e)
            if local >= 0:
                return local
        found = self.full_n.find(pn)
        return found if found >= 0 else None


def _category_for_row(row: SkeletonRow, index: "_PageIndex") -> str | None:
    """骨架行 → 类别（行文本所在页的章节位置推导；无把握返回 None）。"""
    for probe in [row.text] + _row_cores(row) + [row.group]:
        if not probe:
            continue
        pos = index.find(probe, row.page_no)
        if pos is None:
            pos = index.find(probe)
        if pos is not None:
            return index.category_at(pos)
    return None


# ---------------------------------------------------------------------------
# 缺口生成
# ---------------------------------------------------------------------------

def _category_for_group(group: str, pages_by_no: dict[int, str]) -> str:
    """按「商务/技术/报价部分」标题在全文中的位置给组定类别。

    样品组名（「样品部分」「样品评审」）直接归技术桶（2026-11-23 用户拍板：
    样品评审放在技术分之下）——不再回退到位置上最近的「报价部分」标记。
    """
    if group and "样品" in group:
        return "technical"
    full = "\n".join(t for _, t in sorted(pages_by_no.items()))
    full_n = _norm(full)
    gpos = full_n.find(_norm(group))
    best, best_pos = "technical", -1
    for m in re.finditer(r"(商务|技术|价格|报价|样品)部分", full):
        label = m.group(1)
        pos = len(_norm(full[: m.start()]))
        if pos <= gpos and pos > best_pos:
            best_pos = pos
            best = {"商务": "commercial", "技术": "technical",
                    "价格": "price", "报价": "price",
                    "样品": "technical"}[label]
    return best


def _score_type_for_row(row: SkeletonRow) -> tuple[str, dict]:
    """骨架行 → (score_type, params 补充)。「主/客观分」列是 ground truth
    （2026-11-18 用户拍板全面覆盖：列值决定 score_type 族，不信 LLM 自报）。

    客观行按 check_infer.classify_scoring_form 的明示形态落 count 族
    （多档 tiers / 扣分式 deviation_deduct_table / per_item / 二值存在）；
    形态不明与全有全无 → subjective + _subjectivity_hint=objective 留痕
    （不猜、不硬映射 count——count 事实层无计数对象会悬置不进总分）。
    """
    if row.subjectivity == "subjective":
        return "subjective", {"_subjectivity_hint": "subjective"}
    text = row.text or ""
    # CMMI 认证独立计分项（"具有有效期内CMMI 认证二级及以上得 N 分"）：
    # 存在性即得分、单一证书。LLM 编译曾把此行标 match（判断项不计分）→
    # CMMI 满分 2 分整项丢失（2026-10-30 run 66 实证：四家 CMMI 2 分全丢，
    # 真实 云锦/拓扑/用友 5 = ISO3+CMMI2，系统只有 c47 ISO 的 3/3/3/1）。
    _m_cmmi = re.search(r"(?:具有|具备|通过|获得|拥有|提供)[^。；]{0,30}?(?:得|计)\s*(\d+(?:\.\d+)?)\s*分", text)
    if re.search(r"CMMI|CSMM|能力成熟度", text, re.I) and _m_cmmi:
        return "count", {"field": "cmmi", "per_item": str(Decimal(_m_cmmi.group(1)))}
    from app.rules.check_infer import classify_scoring_form

    form = classify_scoring_form(text)
    if form is not None:
        kind, params = form
        col_hint = {"_subjectivity_hint": "objective"} if row.subjectivity == "objective" else {}
        if kind == "all_or_nothing":
            # 客观全有全无（"任一不能满足得0分、全部符合得满分"，如样品评审）：
            # 判定对象是实体样品/整体符合性，文本无计数对象 → subjective 引擎
            # 代判 + 客观标注留痕（OBJECTIVE_AS_SUBJECTIVE warn 披露）。
            return "subjective", {"_subjectivity_hint": "objective",
                                  "_objective_form": "all_or_nothing"}
        return "count", {**col_hint, **params, "_objective_form": kind}
    if row.subjectivity == "objective":
        # 客观列但形态不可判 → subjective 代判 + 客观标注留痕（不猜计数口径）
        return "subjective", {"_subjectivity_hint": "objective",
                              "_objective_form": "unparsed_objective"}
    return "subjective", {}


def _generate_for_row(row: SkeletonRow, pages_by_no: dict[int, str],
                      category: str) -> ExtractedCriterion:
    # 三级表分值 cell 里的子项名是权威条目名（"技术研发（0-2 分）"→技术研发）；
    # 无子项名退组名+子序号（浙江多媒体既有命名口径）
    if row.sub_name:
        label = row.sub_name
    else:
        label = f"{row.group}"
        if row.sub_idx is not None:
            label += f"（{row.sub_idx}）"
    first = re.split(r"[。；;]", row.text or "")
    hint = (first[0] if first else "")[:24]
    # 去 hint 开头的序号（细则文本常见「（1）投标人具有…」→ 与 label 的
    # 子序号拼接成「投标人资质实力（1）（1）投标人具有…」污染，2026-10-27 实证）
    hint = re.sub(r"^[（(]\s*\d{1,2}\s*[）)]\s*", "", hint)
    name = f"{label}{hint}" if hint else label
    score_type, params = _score_type_for_row(row)
    return ExtractedCriterion(
        name=name[:200],
        category=category,  # type: ignore[arg-type]
        score_type=score_type,  # type: ignore[arg-type]
        max_score=row.max_score,
        description=row.text,
        required_evidence=row.required_evidence,
        params=params,
        quote=_quote_for_row(row, pages_by_no),
        page_hint=row.page_no,
        confidence=1.0,
        # 二轴制：骨架"主/客观分"列值=文件口径权威（无列则 None→显示"—"不猜）
        score_column=row.subjectivity,
        score_column_source=("file" if row.subjectivity is not None else None),
    )


def _generate_for_price(entry: LedgerEntry, pages_by_no: dict[int, str],
                        existing: list[ExtractedCriterion]) -> ExtractedCriterion | None:
    """表外报价段无人覆盖 → 生成 formula 项（参数尽量从原文确定性解析）。"""
    from app.rules.compiler import parse_price_formula_text

    parsed = parse_price_formula_text(entry.text)
    c = ExtractedCriterion(
        name=f"{entry.label}评分",
        category="price",
        score_type="formula",
        max_score=entry.max_score,
        description=entry.text,
        # 2026-10-28：未识别则不写默认形态（旧 or "deviation_deduct"/or "average"
        # 把无法识别的价格句式静默按偏离+算术平均生成，是静默算错入口）——
        # 由 PRICE_FORMULA_UNRECOGNIZED 阻断，交人工确认。
        formula_type=parsed.get("formula_type"),
        benchmark_method=parsed.get("benchmark_method"),
        quote=_quote_for_row(
            SkeletonRow(group=entry.label, group_total=entry.max_score,
                        sub_idx=None, subjectivity=None,
                        max_score=entry.max_score, text=entry.text,
                        page_no=entry.page_no),
            pages_by_no),
        page_hint=entry.page_no,
        confidence=1.0,
    )
    for key in ("k", "upper_bound", "lower_bound", "trim_ratio", "trim_count",
                "trim_threshold", "deduct_rate", "deduct_rate_down",
                "deduct_rate_up", "rounding"):
        val = parsed.get(key)
        if val is not None:
            setattr(c, key, val)
    return c


# ---------------------------------------------------------------------------
# 片段覆盖对账（P0，2026-11-18 测试7-1 实证）
# ---------------------------------------------------------------------------
# 形态：LLM 把一个骨架计分行拆成多条子项（"ISO27001 得1分""ISO20000 得1分"
# "ISO9000 得1分"），每条引文只是该行原文的一个分句。`_covers` 要求 40 字符
# 切片命中，三条都太短 → 该行被判「未覆盖」→ 缺口补齐又生成一条整行父项，
# 同一行计两次（103≠100）。这里只在**片段集合恰好闭合该行满分**时把片段登记
# 为覆盖；其余情况（分值不符/覆盖不足/重复引文/跨行歧义）一律只披露不改数，
# 由 TOTAL_SCORE 阻断人工处理——绝不静默删条目或猜分值。
_RE_SCORE_ANCHOR = re.compile(r"得\s*\d|扣\s*\d|计\s*\d|满分|不得分")
_FRAGMENT_MIN_LEN = 8            # 归一化引文下限（与 _row_cores 的 8 字符同口径）
_FRAGMENT_LONG_LEN = 16          # 超过此长度不再要求计分锚点
_FRAGMENT_COVER_RATIO = 0.6      # 片段并集须覆盖评分正文的比例
_FRAGMENT_TYPES = ("count", "subjective")  # formula 不参与：价格 ledger 语义独立
_RE_MANAGEMENT_PROOF = re.compile(
    r"[,;。]其中(?:的)?管理体系认证(?:还|另)(?:需|须)[^,。;]*截图[^,。;]*"
)
_RE_ALTERNATIVE_CLAUSE = re.compile(r"^(?:或|二选一|择一|任选|若|如未|否则)")


def _row_label(row: SkeletonRow) -> str:
    name = row.group or ""
    return f"{name}｜{(row.text or '')[:24]}"


def _row_scoring_body(row: SkeletonRow) -> str:
    """行正文（去掉【证明材料】段与序号前缀）——片段必须命中计分正文。"""
    text = row.text or ""
    m = _RE_MATERIAL_HEAD.search(text)
    if m:
        text = text[: m.start()]
    text = re.sub(r"^\s*[（(]\d{1,2}[）)]\s*", "", text)
    return _norm(text)


def _fragment_probes(c: ExtractedCriterion) -> list[str]:
    """候选引文（quote → description → name）；短引文必须带计分锚点。"""
    probes: list[str] = []
    for raw in (c.quote, c.description, c.name):
        p = _norm(raw or "")
        if not p or len(p) < _FRAGMENT_MIN_LEN:
            continue
        if len(p) < _FRAGMENT_LONG_LEN and not _RE_SCORE_ANCHOR.search(p):
            continue
        probes.append(p)
    return probes


def _fragment_page_ok(c: ExtractedCriterion, row: SkeletonRow) -> bool:
    try:
        ph = int(c.page_hint) if c.page_hint is not None else 0
    except (TypeError, ValueError):
        ph = 0
    try:
        rp = int(row.page_no or 0)
    except (TypeError, ValueError):
        rp = 0
    if ph <= 0 or rp <= 0:
        return True
    return abs(ph - rp) <= 1


def _without_management_proof(text: str | None) -> str | None:
    if text:
        normalized, offsets = normalize_no_ws_with_map(text)
        match = _RE_MANAGEMENT_PROOF.search(normalized)
        if match is not None:
            start = offsets[match.start()]
            end = offsets[match.end() - 1] + 1
            return text[:start] + text[end:]
    return text


def reconcile_explicit_count_allocations(
    criteria: list[ExtractedCriterion], rows: list[SkeletonRow], *, submission_date: str | None = None,
) -> list[dict[str, Any]]:
    """Reconcile separate count clauses whose exact quotes partition one table row."""
    from app.rules.check_infer import explicit_count_allocation, maturity_certificate_requirements

    bodies = [_row_scoring_body(row) for row in rows]
    by_row: dict[int, list[tuple[int, int, int]]] = {}
    for ci, criterion in enumerate(criteria):
        if criterion.is_veto or criterion.score_type not in ("count", "match", "subjective"):
            continue
        quote = _norm(criterion.quote or "").strip("。;,")
        if len(quote) < _FRAGMENT_MIN_LEN:
            continue
        hits = []
        for ri, body in enumerate(bodies):
            if not _fragment_page_ok(criterion, rows[ri]):
                continue
            start = body.find(quote)
            if start >= 0:
                hits.append((ri, start))
                if body.find(quote, start + 1) >= 0:
                    hits.append((ri, start))
        if len(hits) == 1:
            ri, start = hits[0]
            by_row.setdefault(ri, []).append((start, start + len(quote), ci))

    report: list[dict[str, Any]] = []
    for ri, spans in by_row.items():
        row, body = rows[ri], bodies[ri]
        if row.subjectivity == "subjective" or len(spans) < 2:
            continue
        allocations = []
        end = 0
        for start, stop, ci in sorted(spans):
            gap = body[end:start]
            if start < end or gap.strip("。;") or (allocations and not gap):
                break
            clause = body[start:stop]
            if _RE_ALTERNATIVE_CLAUSE.match(clause):
                break
            allocation = explicit_count_allocation(clause)
            if allocation is None:
                break
            ceiling, params = allocation
            if params.get("field") == "cmmi":
                params.update(maturity_certificate_requirements(clause, submission_date))
            allocations.append((ci, ceiling, params))
            end = stop
        if len(allocations) != len(spans) or body[end:].strip("。;"):
            continue
        total = sum((maximum for _, maximum, _ in allocations), Decimal(0))
        if total != row.max_score:
            continue

        # Keep the existing fragment path for correctly extracted short fragments.
        # The full-row prefix is unsafe if it matched only the first count clause.
        if not any(
            criteria[ci].max_score != maximum or criteria[ci].score_type != "count"
            or _covers(_crit_text(criteria[ci]), row)
            for ci, maximum, _ in allocations
        ):
            continue

        proof_heading = _RE_MATERIAL_HEAD.search(row.text)
        proof = row.required_evidence
        if not proof and proof_heading is not None:
            proof = row.text[proof_heading.end():].strip()
        changes = []
        for ci, maximum, params in allocations:
            criterion = criteria[ci]
            changes.append({
                "criterion_index": ci, "code": criterion.code, "name": criterion.name,
                "from": float(criterion.max_score) if criterion.max_score is not None else None,
                "to": float(maximum),
            })
            criterion.max_score = maximum
            criterion.score_type = "count"
            criterion.check_type = "count_at_least"
            criterion.count_per_item = Decimal(params["per_item"])
            criterion.params = {k: v for k, v in criterion.params.items() if k not in {"engine", "tiers"}}
            criterion.params.update(params)
            if row.subjectivity is not None:
                criterion.score_column = row.subjectivity
                criterion.score_column_source = "file"
            if params.get("field") in ("certificates", "cmmi") and proof:
                criterion.required_evidence = proof
            if params.get("field") == "cmmi":
                criterion.description = _without_management_proof(criterion.description)
                criterion.required_evidence = _without_management_proof(criterion.required_evidence)
        report.append({"row_index": ri, "allocations": changes, "sum": float(total)})
    return report


def _union_coverage(body_n: str, probes: list[str]) -> float:
    """片段并集（首次出现区间合并）覆盖评分正文的比例。"""
    if not body_n:
        return 0.0
    spans: list[tuple[int, int]] = []
    for p in probes:
        pos = body_n.find(p)
        if pos >= 0:
            spans.append((pos, pos + len(p)))
    if not spans:
        return 0.0
    spans.sort()
    merged = 0
    cur_s, cur_e = spans[0]
    for s, e in spans[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            merged += cur_e - cur_s
            cur_s, cur_e = s, e
    merged += cur_e - cur_s
    return merged / len(body_n)


def _reconcile_fragments(
    criteria: list[ExtractedCriterion],
    rows: list[SkeletonRow],
    *,
    covered_by: dict[int, list[int]],
    scoring_idx: list[int],
    rows_of: dict[int, set[int]],
    dropped_idx: set[int],
    index: "_PageIndex | None",
    report: dict[str, Any],
    fuzzy_covered: dict[int, list[int]] | None = None,
) -> None:
    """片段覆盖 pass：只原地登记 covered_by，其余只写 report（不改分值/不删条目）。"""
    def scoring_covered(ri: int) -> bool:
        if fuzzy_covered and any(
                criteria[ci].score_type in SCORING_TYPES for ci in fuzzy_covered.get(ri, [])):
            return True  # 模糊命中行已抑制生成，片段不重复登记
        return any(criteria[ci].score_type in SCORING_TYPES for ci in covered_by[ri])

    bodies = {ri: _row_scoring_body(row) for ri, row in enumerate(rows)}

    # 诊断：同一行被 ≥2 条计分条目完整覆盖——只披露，不自动去重
    allocated_rows = {entry["row_index"] for entry in report["explicit_count_allocations"]}
    for ri, row in enumerate(rows):
        if ri in allocated_rows:
            continue
        cis = [ci for ci in covered_by[ri]
               if ci not in dropped_idx and criteria[ci].score_type in SCORING_TYPES]
        if len(cis) >= 2:
            report["multi_covered_rows"].append({
                "row_index": ri, "row": _row_label(row),
                "criteria": [criteria[ci].name for ci in cis],
                "sum": float(sum((criteria[ci].max_score or Decimal(0)) for ci in cis)),
            })

    uncovered = {ri for ri in range(len(rows)) if not scoring_covered(ri)}

    # 片段识别：未完整覆盖任何行 + 引文唯一命中某行评分正文
    groups: dict[int, list[tuple[int, list[str]]]] = {}
    for ci in scoring_idx:
        c = criteria[ci]
        if (ci in dropped_idx or rows_of.get(ci) or c.is_veto
                or c.score_type not in _FRAGMENT_TYPES
                or c.category == "price" or c.max_score is None):
            continue
        probes = _fragment_probes(c)
        if not probes:
            continue
        hit: int | None = None
        ambiguous: list[int] = []
        for p in probes:
            hits = [ri for ri, body in bodies.items()
                    if p in body and _fragment_page_ok(c, rows[ri])]
            if len(hits) == 1:
                hit = hits[0]
                break
            if len(hits) > 1:
                ambiguous = hits
                break
        if hit is None:
            if ambiguous:
                report["fragment_ambiguous"].append({
                    "name": c.name, "max_score": float(c.max_score),
                    "rows": [_row_label(rows[ri]) for ri in ambiguous]})
                continue
            shadow = [ri for ri in range(len(rows))
                      if ri not in uncovered
                      and any(p in bodies[ri] for p in probes)
                      and _fragment_page_ok(c, rows[ri])]
            if shadow:
                report["fragment_shadowed"].append({
                    "name": c.name, "max_score": float(c.max_score),
                    "rows": [_row_label(rows[ri]) for ri in shadow]})
            continue
        if hit not in uncovered:
            report["fragment_shadowed"].append({
                "name": c.name, "max_score": float(c.max_score),
                "rows": [_row_label(rows[hit])]})
            continue
        matched = [p for p in probes if p in bodies[hit]]
        groups.setdefault(hit, []).append((ci, matched))

    # 逐行裁决：只有片段分值严格闭合行满分且并集覆盖足够才登记
    for ri in sorted(groups):
        row = rows[ri]
        if row.max_score is None or row.max_score <= 0:
            continue
        pairs = groups[ri]
        cis = [ci for ci, _ in pairs]
        probes = [p for _, ps in pairs for p in ps]
        primary = [ps[0] for _, ps in pairs if ps]
        total = sum((criteria[ci].max_score or Decimal(0)) for ci in cis)
        coverage = _union_coverage(bodies[ri], probes)
        base = {"row_index": ri, "row": _row_label(row),
                "fragments": [criteria[ci].name for ci in cis]}
        duplicate = len(set(primary)) < len(primary)
        if not duplicate and total == row.max_score and coverage >= _FRAGMENT_COVER_RATIO:
            for ci in cis:
                if ci not in covered_by[ri]:
                    covered_by[ri].append(ci)
            report["fragment_covered"].append(
                {**base, "sum": float(total), "coverage": round(coverage, 3)})
            # 与既有 category 校正同口径（该 pass 已跑过，此处补登记片段）
            if index is not None:
                cat = _category_for_row(row, index)
                if cat is not None:
                    for ci in cis:
                        c = criteria[ci]
                        if c.category != cat:
                            report["category_fixed"].append(
                                {"name": c.name, "from": c.category, "to": cat})
                            c.category = cat
        else:
            reason = ("duplicate_probe" if duplicate
                      else "sum_mismatch" if total != row.max_score
                      else "low_coverage")
            report["fragment_unmatched"].append(
                {**base, "fragment_sum": float(total),
                 "row_max": float(row.max_score),
                 "coverage": round(coverage, 3), "reason": reason})


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def reconcile_with_skeleton(
    criteria: list[ExtractedCriterion],
    *,
    document_id: int,
    pages: list[tuple[int, str]] | None = None,
    skeleton: ScoreSkeleton | None = None,
) -> tuple[list[ExtractedCriterion], dict[str, Any]]:
    """对账补齐。返回 (新 criteria 列表, report 字典)。

    骨架不可用/未启用 → 原样返回（report["skipped"]=True）。
    """
    report: dict[str, Any] = {"skipped": True}
    if not config.scoring_skeleton_enabled():
        return criteria, report

    if skeleton is None:
        from app.db.models import Document
        from app.db.session import session_scope
        from sqlalchemy import select as sa_select

        with session_scope() as s:
            doc = s.get(Document, document_id)
            stored = doc.stored_path if doc else ""
        if not stored:
            return criteria, report
        if pages is None:
            from app.rules.compiler import _load_tender_pages

            pages = _load_tender_pages(document_id)
        skeleton = extract_score_skeleton(stored, pages)
    if skeleton is None:
        return criteria, report

    from app.rules.check_infer import extract_tender_submission_date

    pages_by_no = dict(pages or [])
    index = _PageIndex(pages_by_no) if pages_by_no else None
    report = {"skipped": False,
              "rows": len(skeleton.rows),
              "target_total": float(skeleton.target_total()),
              "generated": [], "score_fixed": [], "price_generated": False,
              "score_type_fixed": [], "category_fixed": [],
              "overcoverage_pruned": [], "objective_as_subjective": [],
              "fragment_covered": [], "fragment_unmatched": [],
              "fragment_ambiguous": [], "fragment_shadowed": [],
              "multi_covered_rows": [],
              "fuzzy_covered": [], "duplicate_pruned": []}

    submission_date = extract_tender_submission_date(pages or [])
    allocations = reconcile_explicit_count_allocations(
        criteria, skeleton.rows, submission_date=submission_date)
    report["explicit_count_allocations"] = allocations
    allocated_rows = {
        entry["row_index"]: [part["criterion_index"] for part in entry["allocations"]]
        for entry in allocations
    }
    allocated_criteria = {ci for parts in allocated_rows.values() for ci in parts}
    texts = [(c, _crit_text(c)) for c in criteria]
    # 行 → 覆盖它的 criteria（前缀/子串命中）
    covered_by: dict[int, list[int]] = {i: [] for i in range(len(skeleton.rows))}
    # 模糊覆盖（双层口径）：精确失配但正文高度相似 → 只登记此处、仅抑制缺口补齐
    # 生成，不进 covered_by（不驱动改分/改类型/裁条目）。
    fuzzy_only: dict[int, list[int]] = {i: [] for i in range(len(skeleton.rows))}
    for ci, (_c, tn) in enumerate(texts):
        if ci in allocated_criteria:
            continue
        for ri, row in enumerate(skeleton.rows):
            if _covers(tn, row):
                covered_by[ri].append(ci)
            elif _fuzzy_covers(tn, row):
                fuzzy_only[ri].append(ci)
                report["fuzzy_covered"].append(
                    {"name": criteria[ci].name, "row": _row_label(row),
                     "score": float(criteria[ci].max_score) if criteria[ci].max_score is not None else None})

    # 父项粒度：name 含组名 且 分值==组分值 → 整组覆盖
    for ci, (c, tn) in enumerate(texts):
        if ci in allocated_criteria:
            continue
        for gi, group in enumerate(sorted({r.group for r in skeleton.rows})):
            rows_g = [i for i, r in enumerate(skeleton.rows) if r.group == group]
            totals = {skeleton.rows[i].group_total for i in rows_g}
            gtotal = next(iter(totals)) if len(totals) == 1 else None
            if gtotal is None or c.max_score != gtotal:
                continue
            if _norm(group) in _norm(c.name) or any(covered_by[i] and ci in covered_by[i] for i in rows_g):
                for i in rows_g:
                    if ci not in covered_by[i]:
                        covered_by[i].append(ci)

    for ri, indices in allocated_rows.items():
        covered_by[ri].extend(indices)

    # score_type 校正（2026-11-18 列覆盖全面归正，用户拍板「主/客观分列=ground truth」）：
    # ① 骨架行有主/客观列标注、被 1:1 覆盖 → 按列+形态决策树归正（不信 LLM 自报；
    #    利群实证：财务制度/样品评审列标客观分却成 subjective）；
    # ② match（判断项，不计分）覆盖计分行 → 必然改写——match 带分值自相矛盾，
    #    分值永远兑现不了（利群 7 条实证 Σ 恒缺 15；prompt"match（满足条件得分）"
    #    误导是历史病根）。
    # veto/formula 不动；非 1:1 覆盖走缺口补齐（多行覆盖的合并项留原样）。
    retyped: set[int] = set()
    for ri, row in enumerate(skeleton.rows):
        cis = covered_by[ri]
        if len(cis) != 1:
            continue
        ci = cis[0]
        if ci in retyped:
            continue
        c = criteria[ci]
        if c.is_veto or c.score_type == "formula":
            continue
        others = [j for j, lst in covered_by.items() if j != ri and ci in lst]
        if others:
            continue  # 多行覆盖（父项/合并项）不动
        is_match = c.score_type == "match"
        has_column = row.subjectivity is not None
        if not (is_match or has_column):
            continue
        new_type, params = _score_type_for_row(row)
        if has_column:
            # 二轴制：列是 ground truth——文件口径按列覆盖（含 LLM 照抄值）
            c.score_column = row.subjectivity
            c.score_column_source = "file"
        if not is_match and new_type == c.score_type:
            # 与列一致：只补参数缺口（既有显式参数优先，不覆盖）
            if params:
                merged = dict(c.params or {})
                for k, v in params.items():
                    merged.setdefault(k, v)
                c.params = merged
            retyped.add(ci)
            continue
        report["score_type_fixed"].append(
            {"name": c.name, "from": c.score_type, "to": new_type,
             "by": "subj_column" if has_column else "form"})
        c.score_type = new_type  # type: ignore[assignment]
        if params:
            c.params = {**(c.params or {}), **params}
        retyped.add(ci)

    # 1:1 分值校正（恰一条 criterion 覆盖该行、且该 criterion 只覆盖这一行）
    for ri, row in enumerate(skeleton.rows):
        cis = covered_by[ri]
        if len(cis) != 1:
            continue
        c = criteria[cis[0]]
        others = [j for j, lst in covered_by.items() if j != ri and cis[0] in lst]
        if others:
            continue  # 多行覆盖（父项/合并项）不动
        if c.max_score != row.max_score and c.score_type != "veto":
            report["score_fixed"].append(
                {"name": c.name, "from": float(c.max_score) if c.max_score is not None else None,
                 "to": float(row.max_score)})
            c.max_score = row.max_score

    # category 校正：覆盖条目的类别以骨架章节位置为准（"1、商务部分（10 分）"标记定位）。
    # LLM 自报类别不稳（实测 c31 培训计划被标 commercial，node=None 时 category_map 管不到）。
    if index is not None:
        for ci, c in enumerate(criteria):
            if c.is_veto or c.score_type not in SCORING_TYPES:
                continue
            rows_cov = [ri for ri, lst in covered_by.items() if ci in lst]
            if not rows_cov:
                continue
            cats = {_category_for_row(skeleton.rows[ri], index) for ri in rows_cov}
            cats.discard(None)
            if len(cats) == 1:
                row_cat = cats.pop()
                if c.category != row_cat:
                    report["category_fixed"].append(
                        {"name": c.name, "from": c.category, "to": row_cat})
                    c.category = row_cat  # type: ignore[assignment]

    # 过覆盖裁剪（父子双计）：LLM 常同时抽出组父项（max=组分值）与子项
    # （4+4+2），两条都计分 → Σ 超出细则权威值（run 54 pkg22 Σ=109≠100 实证）。
    # 骨架行是权威：一条计分 criterion 覆盖的行集若被更细的计分条目完整平铺
    # 且分值之和相等 → 丢粗粒度保细粒度（评分粒度更有用），report 留痕。
    # 2026-11-26：父项候选放宽到「match 带分值」（c38 形态）——LLM 违约把组行
    # 抽成 match 父项时，旧口径把父排除在候选外，子项又因 match 不算覆盖走缺口
    # 补齐，父子并存进 UI（测试2 c38 vs c61/c62）。match 父不计分，Σ子<=父满分
    # 即可丢父保子；计分父保持严格相等（丢父会减总分）。
    dropped_idx: set[int] = set()
    scoring_idx = [
        i for i, c in enumerate(criteria)
        if not c.is_veto and (
            c.score_type in SCORING_TYPES
            or (c.score_type == "match" and c.max_score is not None)
        )
    ]
    rows_of = {i: {ri for ri, lst in covered_by.items() if i in lst} for i in scoring_idx}
    for i in scoring_idx:
        rows_i = rows_of[i]
        if len(rows_i) < 2:
            continue
        children = [
            j for j in scoring_idx
            if j != i and rows_of[j] and rows_of[j] < rows_i
            and criteria[j].score_type in SCORING_TYPES
        ]
        remain = set(rows_i)
        chosen: list[int] = []
        for j in sorted(children, key=lambda j: len(rows_of[j]), reverse=True):
            if rows_of[j] <= remain:
                chosen.append(j)
                remain -= rows_of[j]
        if not remain and chosen:
            sum_children = sum((criteria[j].max_score or Decimal(0)) for j in chosen)
            parent_max = criteria[i].max_score or Decimal(0)
            if criteria[i].score_type == "match":
                prunable = sum_children <= parent_max
            else:
                prunable = sum_children == parent_max
            if prunable:
                dropped_idx.add(i)
                report.setdefault("overcoverage_pruned", []).append(
                    {"name": criteria[i].name,
                     "kept": [criteria[j].name for j in chosen],
                     "max_score": float(criteria[i].max_score or 0)}
                )

    # 缺口补齐（match/veto 覆盖不计分——重写后仍无计分覆盖的行才算缺口）
    def _scoring_covered(ri: int) -> bool:
        if any(criteria[ci].score_type in SCORING_TYPES for ci in fuzzy_only.get(ri, [])):
            return True  # 模糊命中计分条目：抑制生成，但不驱动任何改写（双层口径）
        return any(criteria[ci].score_type in SCORING_TYPES for ci in covered_by[ri])

    # 片段覆盖对账（必须在生成循环之前：片段已足额闭合的行不再生成整行父项）
    _reconcile_fragments(
        criteria, skeleton.rows,
        covered_by=covered_by, scoring_idx=scoring_idx,
        rows_of=rows_of, dropped_idx=dropped_idx,
        index=index, report=report,
        fuzzy_covered=fuzzy_only,
    )

    row_gen: dict[int, ExtractedCriterion] = {}
    for ri, row in enumerate(skeleton.rows):
        if _scoring_covered(ri):
            continue
        category = ((_category_for_row(row, index) if index is not None else None)
                    or _category_for_group(row.group, pages_by_no))
        gen = _generate_for_row(row, pages_by_no, category)
        row_gen[ri] = gen
        report["generated"].append(gen.name)

    # 二次裁剪（match 带分值父项，2026-11-26）：首轮裁剪在缺口补齐之前跑，
    # 看不到这里刚生成的子项；补齐后父项覆盖行已被计分子/生成项平铺 → 丢父保子。
    # 这是 c38（match 父）vs c61/c62（补齐子）在编译期的根治口径。
    for i, c in enumerate(criteria):
        if (i in dropped_idx or c.is_veto or c.score_type != "match"
                or c.max_score is None):
            continue
        rows_i = rows_of.get(i) or set()
        if not rows_i:
            continue
        child_idx: set[int] = set()
        gen_idx: set[int] = set()
        for ri in rows_i:
            scoring_js = [
                j for j in covered_by[ri]
                if j != i and j not in dropped_idx
                and criteria[j].score_type in SCORING_TYPES
            ]
            if scoring_js:
                child_idx.update(scoring_js)
            elif ri in row_gen:
                gen_idx.add(ri)
            else:
                child_idx = set()
                gen_idx = set()
                break  # 仍有行无计分覆盖 → 父项保留
        if not child_idx and not gen_idx:
            continue
        sum_children = (
            sum((criteria[j].max_score or Decimal(0)) for j in child_idx)
            + sum((row_gen[ri].max_score or Decimal(0)) for ri in gen_idx)
        )
        if sum_children <= (c.max_score or Decimal(0)):
            dropped_idx.add(i)
            kept = [criteria[j].name for j in sorted(child_idx)]
            kept += [row_gen[ri].name for ri in sorted(gen_idx)]
            report.setdefault("overcoverage_pruned", []).append(
                {"name": c.name, "kept": kept,
                 "max_score": float(c.max_score or 0)}
            )

    # 落库前近重复裁剪（安全网，2026-12-04 测试2 Σ=104≠100 根因）：
    # ① 同行同分重复（行证明）：同一骨架行被 ≥2 条同分计分条目覆盖（LLM 自抽
    #    重复/模糊与精确各命中等形态）→ 可证明冗余，保 LLM 条目（名称语义化）
    #    退役生成条目、同侧保先出；report["duplicate_pruned"] 留痕。
    #    分值不等的多条不裁（可能是合法子项拆分，仍由 multi_covered_rows 披露）。
    # ② 近重复兜底（生成条目 vs 孤儿 LLM 条目、chunk 边界自抽重复）：内容近重复
    #    且同分/同类别/同页 ±1 → 裁；**行集豁免**——两条都有行映射且行集不同
    #    （同文不同行的合法条目）不裁。低于阈值不裁，留待 TOTAL_SCORE 阻断。
    if config.fuzzy_cover_enabled():
        for kept_list, dropped_list, ri in find_same_row_duplicates(
                criteria, skeleton.rows, covered_by, fuzzy_only):
            kept = criteria[kept_list[0]]
            for di in dropped_list:
                if di in dropped_idx:
                    continue
                merge_missing_fields(kept, criteria[di])
                dropped_idx.add(di)
                report["duplicate_pruned"].append({
                    "kept": kept.name, "dropped": criteria[di].name,
                    "row": _row_label(skeleton.rows[ri]),
                    "max_score": float(criteria[di].max_score or 0)})

    out = [c for i, c in enumerate(criteria) if i not in dropped_idx]
    out_rows: list[set[int]] = []
    for i in range(len(criteria)):
        if i in dropped_idx:
            continue
        out_rows.append({ri for ri, lst in covered_by.items() if i in lst}
                        | {ri for ri, lst in fuzzy_only.items() if i in lst})
    n_crit_out = len(out)
    for ri in sorted(row_gen):
        out.append(row_gen[ri])
        out_rows.append({ri})  # 生成条目 = 对应行

    if config.fuzzy_cover_enabled():
        # 近重复兜底（孤儿 LLM 条目互重、生成条目 vs 孤儿 LLM 条目、chunk 边界
        # 自抽重复）：内容近重复且同分/同类别/同页 ±1 → 裁。**行映射豁免**——
        # 两条都有非空行集（各自对应骨架行，含同文不同行的合法条目）→ 归
        # find_same_row_duplicates 的行内贪心（Σ≤行集满分即保）统一裁决，
        # 本兜底不碰。低于阈值不裁，留待 TOTAL_SCORE 阻断。
        gen_positions = set(range(n_crit_out, len(out)))
        keep = [True] * len(out)
        for kept_i, drop_i in find_near_duplicate_pairs(out, generated=gen_positions):
            if not keep[kept_i] or not keep[drop_i]:
                continue
            if out_rows[kept_i] and out_rows[drop_i]:
                continue  # 双行映射：由行内同分裁决处理（见 find_same_row_duplicates）
            merge_missing_fields(out[kept_i], out[drop_i])
            keep[drop_i] = False
            report["duplicate_pruned"].append({
                "kept": out[kept_i].name, "dropped": out[drop_i].name,
                "row": "", "max_score": float(out[drop_i].max_score or 0)})
        out = [c for k, c in enumerate(out) if keep[k]]

    # 表外声明段全额重复裁剪（2026-12-10 测试1 Σ=150 实证）：「3、报价部分
    # （50 分）」跨页段被 LLM 拆成两条各独占 50 分的条目（引文分居两页、内容
    # 不同文 → 近重复兜底不命中；又不在骨架表内 → 同行裁剪不适用）。同段两条
    # 全额声明（max == 段声明分值）必有一条冗余——骨架权威：这段只值这么多。
    # 保内容更全一方（带计价公式的长描述才是可执行评分依据），report 留痕。
    if config.fuzzy_cover_enabled() and skeleton.ledger:
        claim_anchors = [(e.label, e.text, e.max_score) for e in skeleton.ledger]
        full_claim_dropped: set[int] = set()
        for keep_i, drop_i in find_full_claim_duplicates(out, claim_anchors):
            if drop_i in full_claim_dropped or keep_i in full_claim_dropped:
                continue
            merge_missing_fields(out[keep_i], out[drop_i])
            full_claim_dropped.add(drop_i)
            report["duplicate_pruned"].append({
                "kept": out[keep_i].name, "dropped": out[drop_i].name,
                "row": "表外声明段", "max_score": float(out[drop_i].max_score or 0)})
        if full_claim_dropped:
            out = [c for k, c in enumerate(out) if k not in full_claim_dropped]

        # 续段归并（2026-12-10 测试4 c53 缺满分实证）：同声明段的 max=None
        # 尾段切片（「采用直线插入法计算报价得分…」）不是独立计分项，被
        # MAX_SCORE_MISSING + PRICE_PARAMS_INCOMPLETE 双 error 阻断确认。
        # 并入全额条目（文本追加，「直线插入法/离群重算」等补充评分规则不丢）。
        frag_dropped: set[int] = set()
        for keep_i, frag_i in find_claim_fragments(out, claim_anchors):
            if frag_i in frag_dropped or keep_i in frag_dropped:
                continue
            merge_fragment_into(out[keep_i], out[frag_i])
            frag_dropped.add(frag_i)
            report.setdefault("fragment_merged", []).append({
                "kept": out[keep_i].name, "dropped": out[frag_i].name,
                "row": "表外声明段"})
        if frag_dropped:
            out = [c for k, c in enumerate(out) if k not in frag_dropped]

    # 表外报价段（「商务报价部分」等复合组名用包含判定，不只看行首）
    for entry in skeleton.ledger:
        if "报价" in entry.label or "价格" in entry.label:
            has_price = any(
                c.score_type == "formula" or c.category == "price" for c in out)
            if not has_price:
                gen = _generate_for_price(entry, pages_by_no, out)
                if gen is not None:
                    out.append(gen)
                    report["price_generated"] = True

    # 客观列但落 subjective 代判的条目（全有全无/形态不可判）——诚实披露通道
    for c in out:
        of = (c.params or {}).get("_objective_form")
        if of in ("all_or_nothing", "unparsed_objective"):
            report["objective_as_subjective"].append(c.name)

    total = sum((c.max_score or Decimal(0) for c in out
                 if c.score_type in ("formula", "count", "subjective")), Decimal(0))
    report["final_sum"] = float(total)
    return out, report
