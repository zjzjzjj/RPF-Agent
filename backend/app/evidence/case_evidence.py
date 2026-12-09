"""计数类评分依据抽取（业绩表 → 案例行 → 材料块 → 三态材料）。

**确定性优先**：用标书自带索引「第X页到第Y页」+ 页脚印刷页码定位证据段；用
PyMuPDF `find_tables()` 还原交错 OCR 表（这是纯文本正则做不到的，2026-10-21 实测
4/4 家真实标书可正确还原）；按案例名前缀绑定材料页；用强信号判定
合同/发票/验收三态（true=确认有 / false=确认无 / null=页不可读或未提供）。

本模块**不调 LLM**：LLM 只在 `scoring_service` 里对歧义材料做裁决。定位/抽取
失败时返回空/低置信结果，调用方回退到 section-aware 的 LLM 路径。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal

log = logging.getLogger(__name__)

# ---- 材料强信号（宁可漏判也不要把合同付款条款里的"发票"字样当发票）----
_RE_CONTRACT_PARTY = re.compile(r"甲方|乙方|发包人|承包人|买受人|出卖人")
_RE_CONTRACT_HEAD = re.compile(r"合同扫描件|项目合同|采购合同|运维合同|服务合同|合同协议书|合同书")
# 发票：只认表单字段级强信号。"增值税专用发票"单独出现是合同付款条款
# （"收到乙方出具的…发票类型增值税专用发票…"）或报价表税率列；"纳税人
# 识别号"单独出现是合同乙方账户信息（先数 p165 实证）——先数全文无一张
# 真发票却靠此误判 invoice=True（2026-10-23 run 48-51 实证）。
_RE_INVOICE_STRONG = re.compile(
    r"发票代码|发票号码|开票日期|价税合计|校验码|发票专用章|购买方[：:]"
)


def _is_invoice_page(text: str) -> bool:
    """真发票页判定：表单字段强信号，或"增值税专用发票"+购买方/销售方字段。"""
    if _RE_INVOICE_STRONG.search(text):
        return True
    return "增值税专用发票" in text and bool(
        re.search(r"购买方|销售方|纳税人识别号|发票专用章", text)
    )


_RE_INVOICE = _RE_INVOICE_STRONG  # 兼容旧引用
_RE_ACCEPTANCE = re.compile(
    r"验收报告|验收结论|验收意见|验收日期|验收合格|验收单|终验证书|业主证明|用户证明"
)
_RE_ACCEPTANCE_HEADING = re.compile(
    r"验收报告|验收证明|验收单|终验证书|业主证明|用户证明"
)
_RE_MATERIAL_HEADING = re.compile(r"发票|验收|业主证明|用户证明|合同|证书|扫描件")

_RE_DATE = re.compile(r"(\d{4})\s*[年.\-/]\s*(\d{1,2})\s*[月.\-/]\s*(\d{1,2})\s*日?")
# 索引行主正则已泛化为 _re_index_range_kw(keyword)（见下），保留沿革注释：
# 索引行：业绩案例 …… 第118页到第167页 / 第45页到第71页 …… 业绩案例（7.10 实证：
# 真实行文是"第45 页到第71 页 2.8 投标人类似项目业绩案例"——**页码在前、业绩在后**，
# 旧正则只认"业绩在前"→不命中，随后被无邻近约束的 PAREN 变体抢配到同页其他模块的
# （112-127）页 → 段错位到技术方案章节）。故双向支持；分组 (1,2)=(前,后)。
# 括号变体**必须**限定在含"业绩"的行内匹配（同页其他模块的（X-Y）页不得抢配）
_RE_INDEX_RANGE_PAREN = re.compile(r"[（(]\s*(\d{1,4})\s*[-—~～至到]\s*(\d{1,4})\s*[）)]\s*页")
# 页脚印刷页码： ``- 118 -`` / ``第16 页`` / 裸数字行
_RE_FOOTER_DASH = re.compile(r"^[-—－]\s*(\d{1,4})\s*[-—－]$")
_RE_FOOTER_CN = re.compile(r"^第\s*(\d{1,4})\s*页$")
_RE_FOOTER_BARE = re.compile(r"^(\d{1,4})$")


@dataclass
class PageRec:
    page_no: int
    text: str
    source: str = "text"


@dataclass
class SectionGuess:
    start: int = 0
    end: int = 0
    method: str = "none"  # index_offset | index_offset_near | heading_window | none
    confidence: float = 0.0
    offset: int | None = None

    @property
    def found(self) -> bool:
        return self.start > 0 and self.end >= self.start


@dataclass
class CaseRow:
    index: int
    name: str
    amount_yuan: Decimal | None
    sign_date: str | None
    page: int | None
    raw: str = ""


@dataclass
class CaseBlock:
    row: CaseRow
    pages: list[int] = field(default_factory=list)  # 本案证据页区间（含材料页）
    status: dict[str, bool | None] = field(default_factory=dict)  # contract/invoice/acceptance
    pages_by_material: dict[str, list[int]] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    ambiguous: bool = False


# ---------------------------------------------------------------------------
# 页图片占比（材料页可见性判定）
# ---------------------------------------------------------------------------
def page_image_ratios(pdf_path: str) -> dict[int, float]:
    """每页图片块覆盖占比（图片面积 / 页面积）。失败返回 {}。"""
    try:
        import pymupdf as fitz
    except Exception:
        return {}
    out: dict[int, float] = {}
    try:
        doc = fitz.open(pdf_path)
    except Exception:
        return {}
    try:
        for i in range(doc.page_count):
            page = doc[i]
            area = max(1.0, float(page.rect.width * page.rect.height))
            img_area = 0.0
            try:
                blocks = page.get_text("dict").get("blocks", [])
            except Exception:
                blocks = []
            for b in blocks:
                if b.get("type") == 1:
                    x0, y0, x1, y1 = b["bbox"]
                    img_area += max(0.0, x1 - x0) * max(0.0, y1 - y0)
            out[i + 1] = min(1.0, img_area / area)
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return out


# ---------------------------------------------------------------------------
# 金额
# ---------------------------------------------------------------------------
def parse_amount_yuan(text: str | None, header_unit_yuan: int = 1) -> Decimal | None:
    """金额串 → 元（Decimal）。支持 ¥/￥/RMB、万/万元/元、OCR 拆字（RMB9 3.6 万元）。

    ``header_unit_yuan``：单元格无单位时按表头单位换算（表头"合同金额（万元）"→10000）。
    """
    if not text:
        return None
    t = str(text).replace(" ", "").replace("　", "").replace(",", "").replace("，", "")
    t = re.sub(r"(?i)rmb|¥|￥", "", t)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(万元|万|元)?", t)
    if not m:
        return None
    try:
        val = Decimal(m.group(1))
    except Exception:
        return None
    unit = m.group(2)
    if unit in ("万", "万元"):
        val *= Decimal(10000)
    elif unit == "元":
        pass
    else:
        val *= Decimal(int(header_unit_yuan or 1))
    return val if val > 0 else None


def _looks_amount(cell: str) -> bool:
    if not cell:
        return False
    if re.search(r"[¥￥]|\bRMB\b|万元|万|元", cell, re.IGNORECASE):
        return True
    # 纯数字/千分位且位数够（≥5 位数，排除序号/年份）
    return bool(re.fullmatch(r"[\d,，]{5,}(?:\.\d+)?", cell.strip()))


def _cell_date(cell: str) -> str | None:
    m = _RE_DATE.search((cell or "").replace(" ", ""))
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None


def _header_cols(cells: list[str]) -> dict[str, int | None]:
    """表头 → 列序号（项目名称/合同金额/签订时间/序号）。"""
    out: dict[str, int | None] = {"name": None, "amount": None, "date": None, "seq": None}
    for i, c in enumerate(cells):
        if out["name"] is None and _RE_HDR_NAME.search(c):
            out["name"] = i
        if out["amount"] is None and ("金额" in c):
            out["amount"] = i
        if out["date"] is None and ("签订" in c or "时间" in c or "日期" in c):
            out["date"] = i
        if out["seq"] is None and "序号" in c:
            out["seq"] = i
    return out


# ---------------------------------------------------------------------------
# 章节定位
# ---------------------------------------------------------------------------
def _printed_page(text: str) -> int | None:
    """从页文本的最后 3 个非空行里找印刷页码。"""
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    for ln in reversed(lines[-3:]):
        if len(ln) > 12:
            continue
        m = _RE_FOOTER_DASH.match(ln) or _RE_FOOTER_CN.match(ln) or _RE_FOOTER_BARE.match(ln)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                continue
    return None


# 业绩表表头三元组（2026-10-30 阶段3a，通用放宽、零项目拟合）：名称列词 + 金额列词 +
# 第三列词（序号/时间类）。旧口径硬绑"项目名称"，真实标书常见"业绩名称/案例名称/
# 合同名称 + 中标金额"变体 → 表路径整条落空；三元组仍**全要求**，防把目录/索引页
# （只有"项目名称+金额"或只有"序号"的模块表）误配成业绩表。
# 名称列词：除经典「项目/业绩/案例/合同名称」外，真实业绩表常见
# 「采购方名称/买方名称」等主体列（测试8 厦门、南京执锐实证）。
_RE_HDR_NAME = re.compile(
    r"项目名称|业绩名称|案例名称|合同名称|采购方名称|买方名称|服务名称|客户名称"
)
_RE_HDR_AMOUNT = re.compile(r"金额|中标金额|合同金额")  # "金额"已覆盖后两词，列此备查
_RE_HDR_THIRD = re.compile(r"序号|编号|时间|签订|日期")


def _is_case_header_text(t: str) -> bool:
    """通用业绩表表头判定：三元组词全命中（任意顺序、任意单元格）。"""
    compact = re.sub(r"\s+", "", t or "")
    return bool(
        _RE_HDR_NAME.search(compact) and _RE_HDR_AMOUNT.search(compact)
        and _RE_HDR_THIRD.search(compact)
    )


def _has_case_table_header(pages: list[PageRec], center: int, window: int) -> bool:
    lo, hi = center - window, center + window
    for p in pages:
        if lo <= p.page_no <= hi:
            if _is_case_header_text(p.text or ""):
                return True
    return False


def _find_case_table_header_page(pages: list[PageRec]) -> int | None:
    # 严格优先：业绩表的正式表头带“序号”“项目名称”“金额”（2026-12-05 测试4
    # 邮电 p38 详细评审索引表被通用三元组误判为表头页，真正表在 p58）。
    for p in pages:
        t = re.sub(r"\s+", "", p.text or "")
        if (_is_case_header_text(t) and "序号" in t and "项目名称" in t
                and ("合同金额" in t or "中标金额" in t or "金额" in t)):
            return p.page_no
    for p in pages:
        t = p.text or ""
        if _is_case_header_text(t) and ("业绩" in t or "案例" in t):
            return p.page_no
    # 退一步：只要有三元组表头
    for p in pages:
        if _is_case_header_text(p.text or ""):
            return p.page_no
    return None


_BOUNDARY = re.compile(r"保密承诺书|项目团队|技术方案|技术服务方案|服务方案|售后服务|培训服务")
# 章节边界命中必须落在**页首标题区**：扫描合同条款正文天然含"服务方案/技术方案"等词
# （7.10 实证：云锦案例#1 合同扫描页正文「经甲方审核通过的项目运维服务方案一份」@807
#  → 段被截在 p59，其后 60 余页材料全部丢失）。真正的下章节标题（p65「乙方项目团队」
#  @40）总在页首区。300 字符 = 通用标题区窗口，非项目拟合。
_BOUNDARY_HEADING_ZONE = 300


def _extend_until_boundary(pages: list[PageRec], start: int, max_pages: int) -> int:
    ordered = sorted(p.page_no for p in pages if p.page_no >= start)
    count = 0
    end = start
    for pno in ordered:
        p = next((x for x in pages if x.page_no == pno), None)
        if p is None:
            continue
        text = p.text or ""
        # 起始页之后遇到章节边界（且命中在页首标题区）且有较实质正文 → 截断
        m = _BOUNDARY.search(text)
        if (
            pno > start
            and m
            and m.start() < _BOUNDARY_HEADING_ZONE
            and len(text) > 200
        ):
            break
        end = pno
        count += 1
        if count >= max_pages:
            break
    return end


# 索引页页型判据：含"索引/详细评审/评审索引"字样，或本身就是"见投标文件（X-Y）页"
# 指针表（run77 实证：真实索引行页 p26 只有"见投标文件（342-344）页"，无"索引"字样——
# 旧门只认前三词会整页跳过）。
# 2026-12-01（run222 北京云锦索引页）：PDF 文本层常在汉字间插入空格（"见 投 标 文 件"），
# 门判据须容忍字间空白，否则整页索引被跳过、指针无从收集。
_RE_INDEX_GATE = re.compile(r"索引|详细评审|评审索引|见\s*投\s*标\s*文\s*件")


def _kw_norm(s: str) -> str:
    """关键词归一：去掉 、/与/和/空白与换行（只用于命中判定，不改原文）。"""
    return re.sub(r"[、,，和与\s\n]", "", str(s or ""))


def _keyword_lines(lines: list[str], kw: str) -> set[int]:
    """命中关键词的行号集合。

    L-4（2026-12-09，run1 龙即 c16 / run2 速腾 c19 实证）：细则写
    「故障响应流程**与**应急预案」，索引写「故障响应流程**、**应急预案」且被
    断成「应急预/案」；速腾把「服务质量管理体系及运维方案」拆到两行——逐字
    匹配永远不中，指针窗口为空（龙即 c16 Δ−1.10、速腾 c19 Δ−1.65）。
    归一后按字符区间反查行号，跨越换行的关键词也能命中其被拆开的各行。
    """
    norm_kw = _kw_norm(kw)
    if not norm_kw:
        return set()
    joined = ""
    owner: list[int] = []
    for i, ln in enumerate(lines):
        seg = _kw_norm(ln)
        joined += seg
        owner.extend([i] * len(seg))
    hits: set[int] = set()
    start = 0
    while True:
        pos = joined.find(norm_kw, start)
        if pos < 0:
            break
        for k in range(pos, pos + len(norm_kw)):
            if k < len(owner):
                hits.add(owner[k])
        start = pos + 1
    return hits


def _re_index_range_kw(kw: str) -> re.Pattern:
    """主正则泛化：「<kw>…第X页到第Y页」/「第X页到第Y页…<kw>」双向，同线 40 字符窗。"""
    k = re.escape(kw)
    return re.compile(
        rf"(?:{k}[^\n]{{0,40}}?第?\s*(\d{{1,4}})\s*页?\s*(?:到|至|—|－|-|~|～)\s*第?\s*(\d{{1,4}})\s*页"
        rf"|第?\s*(\d{{1,4}})\s*页?\s*(?:到|至|—|－|-|~|～)\s*第?\s*(\d{{1,4}})\s*页[^\n]{{0,40}}?{k})"
    )


# 单页指针变体：「见投标文件（39）页」（run77 c38 ITSS 实证形态）
_RE_INDEX_PAREN_SINGLE = re.compile(r"[（(]\s*(\d{1,4})\s*[）)]\s*页")


def _pointer_candidates(t: str, kw: str, line_window: int) -> list[tuple]:
    """页文本内的页码指针候选。

    返回 ``[(kind, kw_distance, order, (printed_start, printed_end))]``，升序优先。
    kind=0 主正则（同线双向）；kind=1 括号/单页变体。``kw_distance`` 是指针行与
    关键词行的行距（同线=0）——PDF 表格行常被拆行（run77：标签「服务承诺」与指针
    「见投标文件（342-344）页」隔 2 行），line_window>0 时容许邻近行关联；
    line_window=0 退化为"指针与关键词必须同线"（业绩旧口径）。
    防抢配：取 (kind, kw_distance) 最小者，同距取文本序最前。
    """
    out: list[tuple] = []
    m = _re_index_range_kw(kw).search(t)
    if m:
        g = (m.groups() + (None,) * 4)[:4]
        try:
            out.append((0, 0, 0, (int(g[0] or g[2]), int(g[1] or g[3]))))
        except (TypeError, ValueError):
            pass
    lines = t.splitlines()
    # 2026-11-19 索引表折行（run144 财务制度实证）：表格单元格把
    # 「见投标文件（898-1257）」与「页」拆到两行，且中间还夹着行标签行
    # （"3 得2 分…财务制度"），按行 finditer 永远匹配不到 range 变体。
    # 把独立成行的「页」并回最近的上方括号行；保持 splitlines 行数与行距不变，
    # 不影响现有「同页多模块不抢配」的 distance 排序。
    for i, ln in enumerate(lines):
        if ln.strip() != "页":
            continue
        for j in range(i - 1, max(-1, i - 4), -1):
            probe = lines[j].rstrip()
            if probe and re.search(r"[）)]$", probe) and re.search(r"\d", probe):
                lines[j] = probe + "页"
                lines[i] = ""
                break
    # 2026-12-09（L-3，run3 航天 c24 实证）：表格把「见投标文件（172-」与
    # 「173）页」拆到两行，中间还夹条目序号「5」，`_RE_INDEX_RANGE_PAREN`
    # 要求整段范围同一行，永远匹配不到 → 该格指针窗口为空。把「（N-」结尾行
    # 与下方「N）页」行拼回；只认整行形态的「N）页」，不会把条目序号误拼。
    # 与上面「页」并回同一套口径：保持 splitlines 行数与行距不变。
    for i, ln in enumerate(lines):
        if not re.search(r"[（(]\s*\d{1,4}\s*[-—~～至到]\s*$", ln):
            continue
        for j in range(i + 1, min(len(lines), i + 4)):
            m = re.match(r"^\s*(\d{1,4})\s*[）)]\s*页?\s*$", lines[j] or "")
            if m:
                lines[i] = f"{ln.rstrip()}{m.group(1)}）页"
                lines[j] = ""
                break
    order = 0
    kw_lines = _keyword_lines(lines, kw)
    for i, ln in enumerate(lines):
        if i in kw_lines:
            dist = 0
        else:
            dist = None
            for d in range(1, line_window + 1):
                if any(0 <= j < len(lines) and j in kw_lines
                       for j in (i - d, i + d)):
                    dist = d
                    break
            if dist is None:
                continue
        for pm in _RE_INDEX_RANGE_PAREN.finditer(ln):
            order += 1
            out.append((1, dist, order, (int(pm.group(1)), int(pm.group(2)))))
        for pm in _RE_INDEX_PAREN_SINGLE.finditer(ln):
            order += 1
            v = int(pm.group(1))
            out.append((1, dist, order, (v, v)))
    out.sort(key=lambda x: (x[0], x[1], x[2]))
    return out


def _is_title_page(text: str) -> bool:
    """标题页判据：正文过短，内容以章节标题为主（run78 ITSS p39 实证：41 字符
    只有「2.7.1 ITSS 信息技术服务标准符合性证书」标题，证书扫描件在其后页）。
    300 与 _BOUNDARY_HEADING_ZONE 同量纲（标题区窗口），非项目拟合。
    """
    return len((text or "").strip()) < 300


_REVERSED_POINTER_MAX_SPAN = 40


def _repair_reversed_pointer(start: int, end: int, max_span: int = _REVERSED_POINTER_MAX_SPAN) -> int | None:
    """索引指针区间反向的笔误修复（2026-12-01 run222 实证：投标人索引写「（269-173）页」）。

    结束页小于起始页时，取不小于起始页、且末两位（末位数字的区间取末一位）与笔误一致的最近页号；
    修复后跨度超过 max_span 视为不可可靠修复，返回 None（不猜）。区间正常则原样返回结束页。
    """
    if end >= start:
        return end
    if end <= 0:
        return None
    mod = 100 if end >= 10 else 10
    repaired = start + ((end - start) % mod)
    if repaired - start > max_span:
        return None
    return repaired


def collect_index_pointer_ranges(
    pages: list[PageRec], keywords: list[str], *, line_window: int = 3,
) -> list[tuple[int, int]]:
    """收集索引页上与任一关键词关联的页码指针（物理页区间，去重保序）。

    每个索引页、每个关键词只取最近的一条指针（与 resolve_index_pages 同一防抢配口径），
    反向笔误经 _repair_reversed_pointer 修复。供直评材料补入指针窗口页；不替代 resolve。
    """
    ranges: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for p in pages:
        t = p.text or ""
        if not _RE_INDEX_GATE.search(t):
            continue
        printed_here = _printed_page(t)
        offset = (p.page_no - printed_here) if printed_here else 0
        for keyword in keywords:
            kw = (keyword or "").strip()
            # L-4：命中判定走归一（、/与/和 与换行切断都不算差异）
            if not kw or _kw_norm(kw) not in _kw_norm(t):
                continue
            cands = _pointer_candidates(t, kw, line_window)
            if not cands:
                continue
            # L-2（2026-12-09，run3 派克 c23 实证）：平局不再取「文本序最前」。
            # 索引里「故障响应流程、应急预案」与「运维方案」两行到关键词距离都是
            # 4 行，先出现的 133（属运维方案行）胜出，正确的 145 被丢弃 → 该格
            # 0 分（人工 4）。指针窗口页允许多条，平局候选**全部**进窗口，
            # 由窗口排序（L-5）决定送审优先级，不在这里靠顺序猜。
            best_key = (cands[0][0], cands[0][1])
            for kind, dist, _order, (printed_start, printed_end) in cands:
                if (kind, dist) != best_key:
                    break  # 已按 (kind, dist, order) 升序
                end_fixed = _repair_reversed_pointer(printed_start, printed_end)
                if end_fixed is None:
                    continue
                start, end = printed_start + offset, end_fixed + offset
                if start <= 0 or end < start:
                    continue
                if (start, end) not in seen:
                    seen.add((start, end))
                    ranges.append((start, end))
    return ranges


def resolve_index_pages(
    pages: list[PageRec], keyword: str, *, line_window: int = 0,
    extend: bool = False, extend_max_pages: int = 15,
) -> SectionGuess:
    """索引页码指针泛化：在索引表页找「<keyword> …（X-Y）页 / 第X页到第Y页」指针，
    借同页页脚印刷页码换算物理页区间。供任意评分项复用（业绩/服务承诺/证书…）。

    ``line_window=0``：指针与关键词必须同线（旧口径）；>0：容许表格拆行的邻近行关联。
    ``extend=True``：单页指针落在**标题页**上时，窗口延伸到下一章节边界
    （_extend_until_boundary 页首标题区判界，封顶 extend_max_pages 页）——
    「见投标文件（39）页」常指章节起始页而非材料全貌（2026-11-03 run78 实证）。
    只解析指针，不含业绩表头核验（那是 locate_section 的后置细化）。
    """
    kw = (keyword or "").strip()
    if not kw:
        return SectionGuess(0, 0, "none", 0.0, None)
    for p in pages:
        t = p.text or ""
        if _kw_norm(kw) not in _kw_norm(t) or not _RE_INDEX_GATE.search(t):
            continue
        cands = _pointer_candidates(t, kw, line_window)
        if not cands:
            continue
        kind, dist, _order, (printed_start, printed_end) = cands[0]
        printed_end = _repair_reversed_pointer(printed_start, printed_end)
        if printed_end is None:
            continue
        printed_here = _printed_page(t)
        offset = (p.page_no - printed_here) if printed_here else 0
        start, end = printed_start + offset, printed_end + offset
        if start <= 0 or end < start:
            continue
        conf = 0.9 if kind == 0 or dist == 0 else 0.7
        if extend and start == end:
            target = next((x for x in pages if x.page_no == start), None)
            if target is not None and _is_title_page(target.text or ""):
                end = _extend_until_boundary(pages, start, max_pages=extend_max_pages)
        return SectionGuess(start, end, "index_offset", conf, offset)
    return SectionGuess(0, 0, "none", 0.0, None)


def locate_section(
    pages: list[PageRec], criterion_name: str = "", required_artifacts: str = ""
) -> SectionGuess:
    """定位业绩案例证据段（物理页码区间）。

    主判据：索引页「业绩…第X页到第Y页」+ 同页页脚印刷页码求 offset。
    回退：找表头页（项目名称+合同金额）后向前扩展到章节边界。
    """
    # 1) 索引 + 页脚 offset。表格索引里关键词与「见投标文件（X-Y）页」常被
    # 拆到不同行（测试8 实证行距可达 9 行），line_window=0 会整段扑空；
    # 放宽到 12，仍按 kw_distance 取最近指针，防抢配其他模块。
    guess = resolve_index_pages(pages, "业绩", line_window=12)
    if guess.found:
        start, end, offset = guess.start, guess.end, guess.offset
        if _has_case_table_header(pages, start, 3):
            return SectionGuess(start, end, "index_offset", 0.95, offset)
        for d in (-4, -3, -2, -1, 1, 2, 3, 4, 5, -5):
            if _has_case_table_header(pages, start + d, 0):
                return SectionGuess(start + d, end + d, "index_offset_near", 0.8, offset)
        # 表头找不到也接受索引区间（低置信），交给后续 parse 判断
        return SectionGuess(start, end, "index_offset", 0.5, offset)

    # 2) 表头页 + 前向扩展
    head = _find_case_table_header_page(pages)
    if head is not None:
        end = _extend_until_boundary(pages, head, max_pages=120)
        return SectionGuess(head, max(head, end), "heading_window", 0.6, None)
    return SectionGuess(0, 0, "none", 0.0, None)


# ---------------------------------------------------------------------------
# 业绩表解析（PyMuPDF find_tables）
# ---------------------------------------------------------------------------
def _norm_cell(cell: str) -> str:
    return re.sub(r"\s+", " ", (cell or "").replace("\n", " ")).strip()


def _is_header_row(cells: list[str]) -> bool:
    # 2026-10-30 阶段3a：与 _has_case_table_header 同源的通用三元组（_HEADER 词组），
    # 支持 业绩名称/案例名称/合同名称 + 中标金额 变体表头。
    return _is_case_header_text("".join(cells))


def _header_unit(cells: list[str]) -> int:
    for c in cells:
        if "金额" in c and ("万元" in c):
            return 10000
    return 1


def parse_case_table(
    pdf_path: str, start: int, end: int, max_pages: int = 4
) -> list[CaseRow]:
    """从证据段前几页解析业绩表行。无表返回 []。"""
    if start <= 0 or end < start:
        return []
    try:
        import pymupdf as fitz
    except Exception:
        try:
            import fitz  # type: ignore
        except Exception:
            log.warning("PyMuPDF 不可用，跳过业绩表解析")
            return []
    rows_out: list[CaseRow] = []
    last = min(end, start + max(1, max_pages) - 1)
    header_cols: dict[str, int | None] | None = None
    unit_yuan = 1
    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        log.warning("打开 PDF 失败 %s：%s", pdf_path, exc)
        return []
    try:
        for pno in range(start, last + 1):
            if pno < 1 or pno > doc.page_count:
                continue
            page = doc[pno - 1]
            try:
                tables = page.find_tables()
            except Exception:
                tables = None
            for table in tables or []:
                try:
                    data = table.extract()
                except Exception:
                    continue
                if not data:
                    continue
                for raw_row in data:
                    cells = [_norm_cell(c) for c in raw_row]
                    if not any(cells):
                        continue
                    if _is_header_row(cells):
                        header_cols = _header_cols(cells)
                        unit_yuan = _header_unit(cells)
                        continue
                    if header_cols is None:
                        # 没有表头时不猜测，避免把索引表当业绩表
                        continue

                    def at(key: str) -> str:
                        i = header_cols.get(key) if header_cols else None
                        return cells[i] if isinstance(i, int) and 0 <= i < len(cells) else ""

                    seq = at("seq")
                    name = at("name")
                    amount_raw = at("amount")
                    date_raw = at("date")
                    amount_val = parse_amount_yuan(amount_raw, unit_yuan) if amount_raw else None
                    date_val = _cell_date(date_raw) if date_raw else None
                    # 表头无项目名称列 → 回退"最长文本"启发
                    if header_cols.get("name") is None:
                        nonempty = [c for c in cells if c]
                        for c in nonempty:
                            d = _cell_date(c)
                            if d and date_val is None:
                                date_val = d
                                continue
                            if amount_val is None and _looks_amount(c) and not _cell_date(c):
                                amount_val = parse_amount_yuan(c, unit_yuan)
                        name = max(
                            (c for c in nonempty if not _looks_amount(c) and not _cell_date(c)),
                            key=len,
                            default="",
                        )
                    # 续行合并：无名称，或无序号且名称短 → 并入上一行。
                    # P2-1（2026-12-07 执行方案）：跨页/软换行续行（无序号且
                    # 金额格空）一律并回——旧门槛 len<10 漏掉长续行名，产生
                    # amount=None 幻影行，下游按最高档 fallback 计分（恒朴
                    # p68-69「造平台运维服 务项目」实证）。仅在明确表头
                    # （名称+金额列齐）下启用；无表头/短名分支保持原样。
                    wide_merge = False
                    if rows_out and header_cols:
                        from app import config as _config
                        wide_merge = (
                            header_cols.get("name") is not None
                            and header_cols.get("amount") is not None
                            and _config.case_table_cont_merge_enabled()
                        )
                    if rows_out and (not name or (not seq and (len(name) < 10
                            or (wide_merge and not amount_raw)))):
                        prev = rows_out[-1]
                        if name and len(prev.name) < 200:
                            prev.name = (prev.name + name)[:200]
                        if prev.amount_yuan is None and amount_val is not None:
                            prev.amount_yuan = amount_val
                        if prev.sign_date is None and date_val is not None:
                            prev.sign_date = date_val
                        continue
                    if not name:
                        continue
                    rows_out.append(
                        CaseRow(
                            index=len(rows_out) + 1,
                            name=name,
                            amount_yuan=amount_val,
                            sign_date=date_val,
                            page=pno,
                            raw=" | ".join(c for c in cells if c),
                        )
                    )
    finally:
        try:
            doc.close()
        except Exception:
            pass
    # 去掉明显不是案例的行（如只有表头/合计/序号）
    cleaned = [
        r
        for r in rows_out
        if r.name and not re.fullmatch(r"(合计|小计|序号|总计)\s*", r.name)
        and not re.fullmatch(r"\d{1,3}", r.name)
    ]
    for i, r in enumerate(cleaned, start=1):
        r.index = i
        if r.amount_yuan is None:
            r.amount_yuan = _amount_from_raw(r.raw)
    return cleaned




def _amount_from_raw(raw: str) -> Decimal | None:
    compact = re.sub(r"\s+", "", raw or "")
    match = re.search(r"(?:合同金额|中标金额|金额)?(\d+(?:\.\d+)?)(万元|万|元)", compact)
    if not match:
        return None
    value = Decimal(match.group(1))
    return value * Decimal(10000) if match.group(2) in ("万", "万元") else value


def _case_rows_from_text(
    pages: list[PageRec], start: int, end: int, max_pages: int = 4,
) -> list[CaseRow]:
    """Fallback for case tables exposed only as reading-order text."""
    if start <= 0 or end < start:
        return []
    selected = sorted(
        (page for page in pages
         if start <= page.page_no <= min(end, start + max(1, max_pages) - 1)),
        key=lambda page: page.page_no,
    )
    lines: list[tuple[int, str]] = []
    for page in selected:
        lines.extend((page.page_no, line.strip())
                     for line in (page.text or "").splitlines() if line.strip())
    header = next((
        index for index, (_page_no, line) in enumerate(lines)
        if _RE_HDR_NAME.search(line)
        and any(_RE_HDR_AMOUNT.search(other) for _p, other in lines[index:index + 8])
    ), None)
    if header is None:
        return []
    blocks: list[tuple[int, list[str]]] = []
    current: list[str] = []
    current_page = start
    expected = 1
    for page_no, line in lines[header + 1:]:
        if re.match(r"^(?:注[:：]|投标人[:：]|日期[:：])", line):
            if current:
                blocks.append((current_page, current))
            break
        if re.fullmatch(r"\d{1,2}", line) and int(line) == expected:
            if current:
                blocks.append((current_page, current))
            current, current_page = [], page_no
            expected += 1
            continue
        if current:
            current.append(line)
    if current:
        blocks.append((current_page, current))
    rows: list[CaseRow] = []
    for page_no, raw_lines in blocks:
        raw = " | ".join(raw_lines)
        date_value = _cell_date(raw)
        amount = _amount_from_raw(raw)
        name = re.sub(r"\s+", " ", " ".join(raw_lines[:4])).strip(" |：:")
        if len(name) < 4:
            name = re.sub(r"\s+", " ", raw)[:80]
        if name and amount:
            rows.append(CaseRow(len(rows) + 1, name[:200], amount,
                                date_value, page_no, raw))
    return rows


def parse_case_table_at_section(
    pdf_path: str,
    section: SectionGuess,
    pages: list[PageRec],
    scan_pages: int = 4,
) -> list[CaseRow]:
    """证据段首窗解析业绩表（阶段3a 的多起点重试已移除，2026-10-30 run 69 实测）。

    曾在首窗 0 行时按表头就近重试（scan_pages 4→8），run 69 实测表路径命中率
    8→8 毫无收益、count 墙钟 11→14.8min 反而恶化——表解析失败根因是表格结构
    解析不出，不是扫描窗/起点问题，重试纯加 PyMuPDF 解析开销。回退为单次首窗。
    scoring_service 与 ingest_service 共用此入口（保留函数签名，便于将来有
    真实命中的结构性修法时再接）。
    """
    # 2026-12-05 测试4 邮电 c17：索引页把 2.8 业绩案例指向 32-78 页，但真正
    # 的业绩表在 p58（索引区间内后段）。旧实现只扫 section.start 起 4-8 页，
    # 抽到的是评审索引表噪声行。首窗无表头时，在 section 全区间找表头页再解析。
    header = _find_case_table_header_page(
        [p for p in pages if section.start <= int(p.page_no) <= section.end])
    if header is not None and header != section.start:
        rows = parse_case_table(pdf_path, header, section.end, scan_pages)
        if rows:
            return rows
    if not _has_case_table_header(pages, section.start, scan_pages):
        if header is not None:
            rows = parse_case_table(pdf_path, header, section.end, scan_pages)
            return rows or _case_rows_from_text(pages, header, section.end, scan_pages)
    rows = parse_case_table(pdf_path, section.start, section.end, scan_pages)
    return rows or _case_rows_from_text(pages, section.start, section.end, scan_pages)


# ---------------------------------------------------------------------------
# 案例 → 材料页绑定
# ---------------------------------------------------------------------------
def _norm_text(text: str) -> str:
    from app.parsing.normalize import normalize_no_ws

    return normalize_no_ws(text or "")


def _name_prefixes(name: str, lengths: tuple[int, ...] | None = None) -> list[str]:
    """案例名归一化前缀（长→短）。默认尾长接 `config.case_name_prefix_min()`
    （默认 8），与 scoring_service `_sanitize_case._case_name_hit` 前缀梯同源
    （C2：消除两处硬编码漂移）。"""
    if lengths is None:
        from app import config

        lengths = (12, 10, config.case_name_prefix_min())
    n = _norm_text(name)
    out: list[str] = []
    for L in lengths:
        if len(n) >= L:
            out.append(n[:L])
    if n and not out:
        out.append(n)
    return out


def link_case_blocks(
    rows: list[CaseRow], pages: list[PageRec], section: SectionGuess
) -> list[CaseBlock]:
    """按案例名前缀定位每个案例的证据块起始页，块区间 = 到下一案例起始页前。"""
    if not rows:
        return []
    ordered_pages = sorted((p for p in pages if p.page_no >= section.start), key=lambda p: p.page_no)
    # 案例名会出现在业绩表页上——块起点必须从**表页之后**开始找，否则每个案例都
    # 绑到表页本身、材料页全被漏掉（2026-10-21 实证：doc2 #1-4 全绑 126-126）。
    table_end = max((r.page or 0) for r in rows) if rows else section.start
    search_from = max(section.start + 1, table_end + 1)
    starts: dict[int, int] = {}
    heading_candidates: list[tuple[int, str]] = []
    heading_pattern = re.compile(
        r"2\.8\.\d+(?!\.\d)[.、]?\s*(?:业绩\s*\d+\s*[:：]\s*)?(.{4,120})"
    )
    for page in ordered_pages:
        if page.page_no <= table_end:
            continue
        lines = [line.strip() for line in (page.text or "").splitlines() if line.strip()]
        for index, line in enumerate(lines):
            match = heading_pattern.match(line)
            if not match:
                continue
            title = match.group(1)
            if len(re.sub(r"\s+", "", title)) < 4 and index + 1 < len(lines):
                title += lines[index + 1]
            title = re.sub(r"[.。…\s]+$", "", title)
            material_title = re.sub(r"^[\d.、\s]+", "", title.strip())
            if (title and "投标文件" not in title
                    and not re.fullmatch(
                        r"(?:合同(?:原件)?复印件(?:（含项目成员）)?|合同扫描件|合同执行中发票|"
                        r"发票|发票(?:原件)?复印件|发票扫描件|验收报告|验收证明|验收单|"
                        r"终验证书|业主证明|用户证明)",
                        material_title)):
                heading_candidates.append((page.page_no, title[:200]))
            break
    if heading_candidates and len(heading_candidates) == len(rows):
        for row, (page_no, title) in zip(rows, heading_candidates):
            starts[row.index], row.name = page_no, title
    else:
        for row, (page_no, title) in zip(rows, heading_candidates):
            if any(prefix in _norm_text(title) for prefix in _name_prefixes(row.name)):
                starts[row.index], row.name = page_no, title
    if len(starts) != len(rows):
        starts = {}
    for r in rows:
        prefixes = _name_prefixes(r.name)
        if not prefixes:
            continue
        for p in ordered_pages:
            if p.page_no < search_from:
                continue
            if p.page_no > section.end:
                break
            pn = _norm_text(p.text)
            if any(pref and pref in pn for pref in prefixes):
                starts[r.index] = p.page_no
                break
    # OCR often loses the project title but preserves the contract amount.
    # Use the first later page containing that exact amount as the case start.
    for r in rows:
        if r.index in starts or r.amount_yuan is None:
            continue
        amount_key = re.sub(r"\D", "", str(r.amount_yuan))
        if len(amount_key) < 5:
            continue
        for p in ordered_pages:
            if p.page_no < search_from or p.page_no > section.end:
                continue
            if amount_key in re.sub(r"\D", "", p.text or ""):
                starts[r.index] = p.page_no
                break
    known = sorted(set(starts.values()))
    blocks: list[CaseBlock] = []
    for r in rows:
        st = starts.get(r.index)
        if st is None:
            blocks.append(CaseBlock(row=r, ambiguous=True))
            continue
        nxt = next((s for s in known if s > st), section.end + 1)
        block_pages = [p.page_no for p in ordered_pages if st <= p.page_no < nxt]
        blocks.append(CaseBlock(row=r, pages=block_pages))
    return blocks


def _low_evidence(text: str, ratio: float) -> bool:
    """低证据页（统一口径）：图占比≥0.10 且文本<800 字符。

    800 = `config.OCR_MIXED_PAGE_MAX_CHARS`（救援选靶与混合页 OCR 触发同口径）。
    旧分类口径用 <200，与选靶的 <800 不一致——200~800 字的「标题+扫描图」页被
    判 False/absent（"确认缺失"）且**永远进不了救援名单**（7.10 派克实证 5 页）。
    """
    return ratio >= 0.10 and len((text or "").strip()) < 800


def classify_materials(
    blocks: list[CaseBlock],
    pages: list[PageRec],
    image_ratios: dict[int, float] | None = None,
    tag_pages: dict | None = None,
) -> None:
    """对每个案例块按强信号判定 contract/invoice/acceptance 三态（就地修改）。

    - 强信号命中且页可读 → True(reason=signal)
    - 材料索引页级强标签命中（`tag_pages`，阶段4 2026-10-30）→ True(reason=tag_signal)
    - 页在但低证据（短文本 + 图片占比≥0.10，`_low_evidence` 口径）→ None(reason=unreadable)
    - **扫描页无特征 → None(reason=scan_unverified)**：图占比高或 OCR 来源的页
      上找不到票据特征 = 不可见 ≠ 不存在（2026-10-27 训练集测试2 实证：有业主
      证明但发票是扫描件，旧口径判 False「确认缺失」→ 业绩全灭，人工照计）
    - 全部页均为文字层可读且无信号 → False(reason=absent)——absent 分支**永不**
      被 tag_pages 翻转（标签只补"看不见"，不推翻"可读页已确认无"）
    - 案例未绑定页 → None(reason=unlinked, ambiguous)

    `tag_pages`: page_no → {material: (tag, confidence)}（hints.page_material_tags
    产出；rule 层 CONF_STRONG 页级标签）。None/空 = 无先验，行为与旧口径一致。
    """
    by_no = {p.page_no: p for p in pages}
    ratios = image_ratios or {}
    tag_tp = tag_pages or {}
    for b in blocks:
        if b.ambiguous or not b.pages:
            for m in ("contract", "invoice", "acceptance"):
                b.status[m] = None
                b.reasons[m] = "unlinked"
            continue
        unreadable_pages = [
            no
            for no in b.pages
            if _low_evidence(
                by_no.get(no).text if by_no.get(no) else "", ratios.get(no, 0.0)
            )
        ]
        # 扫描页（图占比 ≥0.35 或 OCR 来源）：文本层不可信，缺席判定不成立
        scan_pages = [
            no
            for no in b.pages
            if ratios.get(no, 0.0) >= 0.35
            or (by_no.get(no) is not None and (by_no.get(no).source or "text") != "text")
        ]
        declared: set[str] = set()
        for no in b.pages:
            text = str((by_no.get(no).text if by_no.get(no) else "") or "")
            if re.search(r"合同(?:原件)?复印件|合同扫描件|合同发票", text):
                declared.add("contract")
            if re.search(r"发票(?:原件)?复印件|发票扫描件|合同发票", text):
                declared.add("invoice")
            if _RE_ACCEPTANCE_HEADING.search(text):
                declared.add("acceptance")
        for mat, pat in (
            ("contract", None),
            ("invoice", _RE_INVOICE),
            ("acceptance", _RE_ACCEPTANCE),
        ):
            if declared and mat == "acceptance" and mat not in declared:
                b.status[mat] = False
                b.reasons[mat] = "material_heading_absent"
                continue
            heading_hits: list[int] = []
            for no in b.pages:
                page = by_no.get(no)
                text = str(page.text if page else "")
                if mat == "contract" and re.search(r"合同(?:原件)?复印件|合同扫描件", text):
                    heading_hits.append(no)
                elif mat == "invoice" and re.search(
                        r"发票(?:原件)?复印件|发票扫描件|^\s*(?:\d+(?:\.\d+)+\s*)?发票\s*$",
                        text, re.M):
                    heading_hits.append(no)
                elif mat == "acceptance" and _RE_ACCEPTANCE_HEADING.search(text):
                    heading_hits.append(no)
            def heading_only(no: int) -> bool:
                text = str(by_no[no].text) if no in by_no else ""
                patterns = {
                    "contract": r"(?:合同(?:原件)?复印件|合同扫描件)",
                    "invoice": r"(?:发票(?:原件)?复印件|发票扫描件|(?:^|\n)\s*(?:\d+(?:\.\d+)+\s*)?发票\s*$)",
                    "acceptance": r"(?:验收报告|验收证明|验收单|终验证书|业主证明|用户证明)",
                }
                match = re.search(patterns[mat], text, re.M)
                return bool(match and len(text[:match.start()].strip()) <= 120
                            and len(text[match.end():].strip()) <= 80)

            if heading_hits and all(heading_only(no) for no in heading_hits):
                b.status[mat] = True
                b.pages_by_material[mat] = heading_hits[:3]
                b.reasons[mat] = "material_heading"
                continue
            hit_pages: list[int] = []
            for no in b.pages:
                p = by_no.get(no)
                if p is None:
                    continue
                text = p.text or ""
                if mat == "contract":
                    ok = bool(
                        _RE_CONTRACT_PARTY.search(text)
                        and ("合同" in text or _RE_CONTRACT_HEAD.search(text))
                    ) or bool(_RE_CONTRACT_HEAD.search(text) and len(text) >= 200)
                elif mat == "invoice":
                    ok = _is_invoice_page(text)
                else:
                    ok = bool(pat.search(text)) if pat else False
                if ok:
                    hit_pages.append(no)
            if hit_pages:
                b.status[mat] = True
                b.pages_by_material[mat] = hit_pages[:3]
                b.reasons[mat] = "signal"
            else:
                # tag_signal（阶段4）：不可读/扫描候选页上有材料索引页级强标签 →
                # 判 True（标签是入库时对同类页的确定性盖章，文本层看不见 ≠ 无）。
                # 插在 unreadable/scan_unverified 分支判断前；absent 分支不受影响。
                tag_hits = [no for no in unreadable_pages if mat in tag_tp.get(no, {})]
                tag_hits += [
                    no
                    for no in scan_pages
                    if no not in unreadable_pages and mat in tag_tp.get(no, {})
                ]
                if tag_hits:
                    b.status[mat] = True
                    b.pages_by_material[mat] = tag_hits[:3]
                    b.reasons[mat] = "tag_signal"
                elif unreadable_pages:
                    b.status[mat] = None
                    b.pages_by_material[mat] = unreadable_pages[:3]
                    b.reasons[mat] = "unreadable"
                elif scan_pages:
                    # 扫描页无特征：不可见 ≠ 缺失，留 null 走疑问/救援，不判 False
                    b.status[mat] = None
                    b.pages_by_material[mat] = scan_pages[:3]
                    b.reasons[mat] = "scan_unverified"
                else:
                    b.status[mat] = False
                    b.reasons[mat] = "absent"


def material_ocr_targets(
    pages: list[PageRec],
    image_ratios: dict[int, float],
    section: SectionGuess,
    blocks: list[CaseBlock] | None = None,
    per_block: int = 2,
    max_total: int | None = None,
) -> list[int]:
    """选出需定向 OCR 的材料页。

    有案例块时**只救援"材料不可读/扫描待核"的案例块**（reasons ∈ unreadable/
    scan_unverified——scan_unverified 页同样需要 OCR 后才能核验信号），且每块每轮
    最多 `per_block` 页——证据段里短文本+图片页可能几十页，全送 OCR 会打爆服务
    （2026-10-21 doc24 61 页断言实证：远程 OCR 熔断→整本救援失败）。
    块间**轮转分配**（第一轮每块 ≤per_block，预算未用完第二轮追加）——旧实现按
    块顺序截断，排在后面的案例块整批饿死（run 60 实证）。
    块内排序：材料标题命中 → 图占比降序 → 页码升序（把预算花在最像材料页的页上）。
    无块时回退为证据段内低证据页（限 `max_total` 或 8 页），同排序。
    """
    if not section.found:
        return []
    by_no = {p.page_no: p for p in pages}

    def unreadable(no: int) -> bool:
        p = by_no.get(no)
        if p is None or (p.source or "") != "text":
            return False
        return _low_evidence(p.text or "", image_ratios.get(no, 0.0))

    def _rank(no: int) -> tuple:
        p = by_no.get(no)
        t = ((p.text if p else "") or "")
        return (
            0 if _RE_MATERIAL_HEADING.search(t) else 1,
            -image_ratios.get(no, 0.0),
            no,
        )

    out: list[int] = []
    seen: set[int] = set()
    if blocks:
        needing: list[list[int]] = []
        for b in blocks:
            needs = any(
                (b.status or {}).get(m) is None
                and (b.reasons or {}).get(m) in ("unreadable", "scan_unverified")
                for m in ("contract", "invoice", "acceptance")
            )
            if not needs:
                continue
            cand = [no for no in b.pages if no not in seen and unreadable(no)]
            if cand:
                needing.append(sorted(cand, key=_rank))
        if not needing:
            return []
        cap = max(1, per_block)
        # 第一轮：每块 ≤per_block 页，块间轮转（防顺序偏置）
        for k in range(cap):
            for cand in needing:
                if max_total is not None and len(out) >= max_total:
                    return out
                remaining = [no for no in cand if no not in seen]
                if remaining:
                    out.append(remaining[0])
                    seen.add(remaining[0])
        # 第二轮：仅在有总预算时追加（无预算时 per_block 即上限，防失控扩张）
        if max_total is None:
            return out
        while len(out) < max_total:
            progressed = False
            for cand in needing:
                if max_total is not None and len(out) >= max_total:
                    return out
                remaining = [no for no in cand if no not in seen]
                if remaining:
                    out.append(remaining[0])
                    seen.add(remaining[0])
                    progressed = True
            if not progressed:
                break
        return out
    # 无块兜底：段内低证据页（旧硬编码 8 页 → max_total 驱动）
    limit = max_total if max_total is not None else 8
    cands = [
        p.page_no
        for p in pages
        if section.start <= p.page_no <= section.end and unreadable(p.page_no)
    ]
    return sorted(cands, key=_rank)[: max(0, limit)]


# ---------------------------------------------------------------------------
# LLM 摘要（只送歧义材料所需的最小证据）
# ---------------------------------------------------------------------------
def build_case_digest(
    blocks: list[CaseBlock], pages: list[PageRec], max_chars: int = 12000
) -> str:
    by_no = {p.page_no: p for p in pages}
    parts: list[str] = []
    used = 0
    for b in blocks:
        r = b.row
        head = (
            f"【案例{b.row.index}】{r.name}｜金额={r.amount_yuan or '未知'}"
            f"｜签订={r.sign_date or '未知'}｜表页={r.page}"
        )
        parts.append(head)
        used += len(head)
        # 每材料块取 1-2 页摘要
        for mat, pnos in b.pages_by_material.items():
            for no in pnos[:2]:
                p = by_no.get(no)
                if p is None:
                    continue
                snippet = re.sub(r"\s+", " ", (p.text or "")).strip()[:700]
                if not snippet:
                    continue
                piece = f"  <{mat} 第{no}页> {snippet}"
                if used + len(piece) > max_chars:
                    return "\n".join(parts)
                parts.append(piece)
                used += len(piece)
    return "\n".join(parts)


def summarize_status(blocks: list[CaseBlock]) -> str:
    """供日志/诊断的一行摘要。"""
    out = []
    for b in blocks:
        st = b.status
        out.append(
            f"#{b.row.index}:{b.row.name[:12]} 合{_sym(st.get('contract'))}"
            f"票{_sym(st.get('invoice'))}验{_sym(st.get('acceptance'))}"
        )
    return "；".join(out)


def _sym(v: bool | None) -> str:
    return "✓" if v is True else ("✗" if v is False else "△")
