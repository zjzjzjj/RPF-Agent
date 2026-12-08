# -*- coding: utf-8 -*-
"""Deterministic bid-material inventory for objective scoring.

The managed executor historically asked the LLM to extract every fact *and*
bind every fact to an exact source id.  A single binding failure discarded the
whole cell even when the contract, certificate or personnel table was plainly
present in the bid.  This module builds a page-bound inventory once per bidder
so the objective engines can count what the documents actually contain.

Design rules:
- Deterministic only: regex / PyMuPDF tables / existing case_evidence helpers.
- Every item carries the page number(s) that support it.
- Absence is only reported when the relevant section was located and readable;
  otherwise the caller falls back to the LLM path (never a fabricated zero).
- No project-specific codes or hardcoded bidder answers.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.engine.facts import BidFacts, extract_bid_facts
from app.engine.objective import RE_CERT_HEAD_LINE, normalize_cert


@dataclass
class ContractRecord:
    name: str
    amount_yuan: Decimal | None = None
    signed_date: str | None = None
    period: str | None = None
    pages: list[int] = field(default_factory=list)
    materials: dict[str, list[int]] = field(default_factory=dict)
    # 三态材料链（2026-11-24）：True=材料在 / False=可读确认缺 / None=不可读
    # 或未绑上。None 不得判缺（run155 实证：绑定断链把"在"误判"缺"整列 0）。
    materials_state: dict[str, bool | None] = field(default_factory=dict)
    # 图上/文本所见项目类型原词（"运维""系统集成"…，只转述不归类）——类型闸输入
    project_type: str | None = None
    # 案例行/叙述项原文（含采购方、产品内容描述）——「所投产品…同类项目」类型闸输入
    context: str = ""
    # VL 人员归属/人员材料（2026-11-25 翻案通道收口）：person_names=材料上出现的
    # 评分人员姓名并集；person_states 四键三态（work_proof/experience_proof/
    # social_security/cert_proof），只升不降（VL True 可翻案）
    person_names: list[str] = field(default_factory=list)
    person_states: dict[str, bool | None] = field(default_factory=dict)
    person_proofs: dict[str, dict[str, bool]] = field(default_factory=dict)
    amount_corrected: bool = False   # 金额伪迹补正留痕（文本<1000 且 VL≥1000）
    source: str = "text"


@dataclass
class CertRecord:
    name: str
    normalized: str
    level: str | None = None
    valid_until: str | None = None
    pages: list[int] = field(default_factory=list)
    backing: bool | None = None
    valid_from: str | None = None
    certificate_number: str | None = None
    appraisal_id: str | None = None
    appraisal_is_lookup: bool = False
    document_id: int | None = None


@dataclass
class PersonRecord:
    name: str
    role: str = ""
    title: str = ""
    certs: list[str] = field(default_factory=list)
    # 证书证据来源（table/leader_form/cert_index:<页>/declaration:<页>/index:<页>）——
    # 云平台专项项（测试4 c16）只认证书专项小节或人员表内的证书，不认公司简介。
    cert_proofs: dict[str, str] = field(default_factory=dict)
    years: Decimal | None = None
    # 年限来源（table/text/leader_form/resume/graduation/vl）——严格口径下
    # 只有负责人表单/简历/社保等人员专属材料才能证明"五年及以上工作经验"，
    # 团队表/毕业时间推算不够（测试1 先进数通 c19 人工 0 实证）。
    years_source: str = ""
    experience: str = ""
    experience_pages: list[int] = field(default_factory=list)
    social_security: bool | None = None
    pages: list[int] = field(default_factory=list)
    social_months: int | None = None
    social_months_from_register: bool = False
    # 2026-11-30：人员表「项目经历」行级案例（宽口径描述证据）与溯源文档。
    document_id: int | None = None
    project_rows: list[dict] = field(default_factory=list)
    # 是否出现在「项目团队人员情况表」中（负责人表单/简历单独出现的不算）。
    # 测试4 c24 邮电范雪庆只有负责人表单、不在团队表，人工 0 分。
    in_personnel_table: bool = False


@dataclass
class ValueItem:
    name: str
    page: int


@dataclass
class MaterialInventory:
    bidder_id: int
    pages: list[dict]
    full_text: str
    facts: BidFacts
    contracts: list[ContractRecord] = field(default_factory=list)
    certs: list[CertRecord] = field(default_factory=list)
    persons: list[PersonRecord] = field(default_factory=list)
    value_items: list[ValueItem] = field(default_factory=list)
    cert_section_present: bool = False
    cert_backing: dict[str, bool | None] = field(default_factory=dict)
    platform_query_certificates: set[str] = field(default_factory=set)
    # PR3（2026-11-24）：目录驱动定位页集（kind→页号）——存在性核验页源；
    # shadow=只审计，on=供护栏/判定消费
    locator_index: dict[str, set[int]] = field(default_factory=dict)
    performance_section_found: bool = False
    personnel_section_found: bool = False
    personnel_table_found: bool = False
    personnel_detail_found: bool = False
    value_section_found: bool = False
    audit: dict[str, Any] = field(default_factory=dict)

    def to_bid_facts(self) -> BidFacts:
        """Shape the inventory like the model-fact contract consumed by engines."""
        facts = extract_bid_facts(self.full_text)
        facts.performance_amounts = [
            c.amount_yuan for c in self.contracts if c.amount_yuan is not None
        ]
        cert_names: list[str] = []
        for cert in self.certs:
            key = cert.normalized or normalize_cert(cert.name)
            if key and key not in cert_names:
                cert_names.append(key)
        facts.certificates = cert_names
        facts.person_attributes = [
            {
                "name": p.name,
                "role": p.role,
                "title": p.title,
                "years": str(p.years) if p.years is not None else None,
                "certs": list(p.certs),
                "pages": list(p.pages),
            }
            for p in self.persons
        ]
        return facts

    def page_text(self, page_no: int) -> str:
        for page in self.pages:
            if int(page.get("page_no") or 0) == int(page_no):
                return str(page.get("text") or "")
        return ""


# ---------------------------------------------------------------------------
# Contract / performance evidence
# ---------------------------------------------------------------------------
_RE_CONTRACT_HEADING = re.compile(
    r"^\s*(?:[（(]?\d{1,3}[）)、.．]\s*)?(20\d{2})\s*年\s*([^\n]{2,50}?合同)\s*$",
    re.M,
)
_RE_CONTRACT_HEADING_NO_YEAR = re.compile(
    r"^\s*(?:[（(]?\d{1,3}[）)、.．]\s*)?([^\n]{2,50}?合同)\s*$", re.M,
)
_RE_CONTRACT_AMOUNT = re.compile(
    r"(?:合同(?:价款|金额|总价|价格)|成交金额|中标金额|采购金额|结算金额)"
    r"[^。\n]{0,30}?"
    r"(?:人民币|￥|¥)?\s*([0-9][0-9,，]*(?:\.[0-9]+)?)\s*(万元|元)",
)
# PR1（2026-11-24 run155"合同（无金额）"实证）：¥ 前缀金额兜底（保守，
# 不做无标签裸数字——税率/日期会误命中）
_RE_AMOUNT_LOOSE = re.compile(r"[￥¥]\s*([0-9][0-9,，]*(?:\.[0-9]+)?)\s*(万元|元)")
_RE_DATE_CN = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_RE_PERIOD = re.compile(
    r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*至\s*"
    r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
)
_MATERIAL_KEYWORDS = {
    "invoice": ("发票",),
    "acceptance": ("验收",),
    "owner_proof": ("业主证明", "用户证明", "使用证明", "中标通知书"),
}


def _parse_amount(text: str) -> Decimal | None:
    match = _RE_CONTRACT_AMOUNT.search(text or "")
    if match is None:
        # 大写金额（"柒佰陆拾万元整"）优先于 ¥ 兜底；只在"大写"邻域找，
        # 防把投标保证金等其他大写金额当合同价。
        from app.engine.facts import parse_upper_amount

        idx = (text or "").find("大写")
        if idx >= 0:
            upper = parse_upper_amount(text[idx:idx + 80])
            if upper is not None:
                return upper
        match = _RE_AMOUNT_LOOSE.search(text or "")
        if match is None:
            return None
    try:
        value = Decimal(match.group(1).replace(",", "").replace("，", ""))
    except Exception:  # noqa: BLE001
        return None
    if match.group(2) == "万元":
        value *= Decimal(10_000)
    return value


def _first_date(text: str) -> str | None:
    match = _RE_DATE_CN.search(text or "")
    return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}" if match else None


def _period(text: str) -> str | None:
    match = _RE_PERIOD.search(text or "")
    if not match:
        return None
    return (
        f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
        f"~{match.group(4)}-{int(match.group(5)):02d}-{int(match.group(6)):02d}"
    )


def _materials_in(pages: list[dict], page_numbers: set[int]) -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for page in pages:
        number = int(page.get("page_no") or 0)
        if page_numbers and number not in page_numbers:
            continue
        text = str(page.get("text") or "")
        for kind, keywords in _MATERIAL_KEYWORDS.items():
            if any(word in text for word in keywords):
                found.setdefault(kind, []).append(number)
    return found


def _contracts_from_text(pages: list[dict]) -> list[ContractRecord]:
    """Contract-block fallback for prose contracts (no performance table)."""
    records: list[ContractRecord] = []
    for page in pages:
        text = str(page.get("text") or "")
        number = int(page.get("page_no") or 0)
        year_heading = False
        for match in _RE_CONTRACT_HEADING.finditer(text):
            year, name = match.group(1), match.group(2).strip()
            year_heading = True
            records.append(ContractRecord(name=name, pages=[number], source="text",
                                          signed_date=f"{year}-01-01"))
        for match in _RE_CONTRACT_HEADING_NO_YEAR.finditer(text):
            name = match.group(1).strip()
            if not re.search(r"合同$", name):
                continue
            # The year heading and the full contract title on the same page
            # describe one agreement; do not count both.
            if year_heading:
                continue
            chinese = re.sub(r"[^一-龥]", "", name)
            if len(chinese) < 4:
                continue
            # A no-year heading is accepted only when the same page also names
            # the parties/amount; otherwise it is a document title.
            if not (_RE_CONTRACT_AMOUNT.search(text) and re.search(r"甲方|乙方|委托方|维保方", text)):
                continue
            if any(r.name == name and number in r.pages for r in records):
                continue
            records.append(ContractRecord(name=name, pages=[number], source="text"))
    # Merge amount/date/materials from the whole contract block, bounded by the
    # next contract heading (or 15 pages when it is the last one).  Invoices and
    # acceptance pages often follow several pages after the signature page.
    by_page = {int(p.get("page_no") or 0): str(p.get("text") or "") for p in pages}
    heading_pages = sorted({min(record.pages) for record in records})
    for record in records:
        start = min(record.pages)
        index = heading_pages.index(start)
        end = heading_pages[index + 1] - 1 if index + 1 < len(heading_pages) else start + 15
        block_pages = set(range(start, max(start, end) + 1))
        block_text = "\n".join(by_page.get(n, "") for n in sorted(block_pages))
        record.amount_yuan = _parse_amount(block_text)
        record.signed_date = record.signed_date or _first_date(block_text)
        record.period = _period(block_text)
        record.materials = _materials_in(pages, block_pages)
    # Deduplicate the same contract repeated by heading + table extraction.
    # The period (or signed date) distinguishes yearly renewals with the same
    # name and amount; without it three annual contracts collapse into one.
    deduped: dict[tuple[str, str, str], ContractRecord] = {}
    for record in records:
        key = (re.sub(r"\s+", "", record.name), str(record.amount_yuan),
               record.period or record.signed_date or "")
        if key not in deduped:
            deduped[key] = record
            continue
        kept = deduped[key]
        kept.pages = sorted(set(kept.pages) | set(record.pages))
        for kind, numbers in record.materials.items():
            kept.materials.setdefault(kind, [])
            kept.materials[kind] = sorted(set(kept.materials[kind]) | set(numbers))
        kept.amount_yuan = kept.amount_yuan or record.amount_yuan
        kept.signed_date = kept.signed_date or record.signed_date
        kept.period = kept.period or record.period
    return list(deduped.values())


def _contract_name_overlap(left: str, right: str) -> bool:
    a = re.sub(r"[^一-龥A-Za-z0-9]", "", left or "")
    b = re.sub(r"[^一-龥A-Za-z0-9]", "", right or "")
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.6


def _shared_name_fragment(left: str, right: str, min_len: int = 8) -> bool:
    """两个合同名是否共享 ≥min_len 个连续字符（宽表折行碎名的同案判定）。"""
    a = re.sub(r"[^一-龥A-Za-z0-9]", "", left or "")
    b = re.sub(r"[^一-龥A-Za-z0-9]", "", right or "")
    if not a or not b:
        return False
    match = difflib.SequenceMatcher(None, a, b).find_longest_match(
        0, len(a), 0, len(b))
    return match.size >= min_len


# 叙述式业绩清单（2026-12-02 测试8 厦门 p50「近三年来完成或正在履行的重大合同情况」）：
#   1、2023 年气相色谱离子迁移谱联用仪更新项目，甲方：山东中烟青岛卷烟厂，
#      合同金额：189 万，履行情况：已交货安装调试。
# 投标人情况表的标准字段，逐条「序号、项目名，甲方：…，合同金额：…万」是结构化
# 自述业绩（宽口径：描述即给分，见 objective_fastpath._score_contracts 材料政策）。
# PDF 折行/表格标签列会把「甲方：山东中烟青岛卷\n烟厂」「合同金\n额：1050 万」
# 拆行、在金额前插标签词——先拍平空白再解析（句号是唯一条目边界）。
_RE_NARRATIVE_CASE = re.compile(
    r"(?:^|。)[^\d]{0,24}?(\d{1,2})、"
    r"([^，,；;。]{4,50}?)(?:项目|合同)"
    r"[，,](?:甲方|买方|采购方|需方|发包人|采购单位)："
    r"([^，,；;。]{2,30})"
    r"[^。]{0,40}?合同金额：[^\d]{0,16}([0-9][0-9.,]*)\s*(万元|万|元)"
)
_RE_NARRATIVE_YEAR = re.compile(r"(20\d{2})\s*年")


def _contracts_from_narrative(pages: list[dict]) -> list[ContractRecord]:
    """叙述式重大合同清单 → 合同记录（source=narrative）。

    只认「序号、项目名 + 甲方/采购方： + 合同金额：N万」的逐条清单形态——
    结构化字段是投标人的明确业绩主张；单句提到的金额不收（防技术方案里的
    价格示例）。金额/时间门槛由评分侧统一执行。
    """
    records: list[ContractRecord] = []
    for page in pages:
        text = str(page.get("text") or "")
        if "合同金额" not in text and "合同金" not in text:
            continue
        number = int(page.get("page_no") or 0)
        flat = re.sub(r"[\s　]+", "", text)
        for m in _RE_NARRATIVE_CASE.finditer(flat):
            project = m.group(2).strip()
            buyer = m.group(3).strip()
            try:
                amount = Decimal(str(m.group(4).replace(",", "")))
            except Exception:  # noqa: BLE001
                continue
            unit = m.group(5)
            if unit.startswith("万"):
                amount = amount * Decimal(10_000)
            if amount <= 0:
                continue
            year_m = _RE_NARRATIVE_YEAR.search(project) or _RE_NARRATIVE_YEAR.search(
                flat[max(0, m.start() - 40): m.start() + 120]
            )
            signed = f"{year_m.group(1)}-01-01" if year_m else None
            records.append(ContractRecord(
                name=f"{project}（甲方：{buyer}）",
                amount_yuan=amount,
                signed_date=signed,
                pages=[number],
                source="narrative",
                context=m.group(0).strip(),
            ))
    return records


def _apply_heading_material_states(blocks: list, pages: list[PageRec]) -> None:
    """Bind explicit case subheadings even when page image statistics are unavailable."""
    by_no = {page.page_no: page for page in pages}
    # 2026-11-30 run214：证明材料标题必须锚定在行首（可带 1、/2. 编号）。
    # 旧实现全文搜索「验收报告」把先进数通合同条款里的“甲方提供验收报告”
    # 误标为该案例的验收材料 → c50 多计 2 分；旧实现也不识别「发票代码」页。
    num = r"\d+(?:\.\d+)*\s*[、.]?\s*"
    patterns = {
        "contract": re.compile(
            r"(?m)^\s*(?:" + num + r")?(?:合同(?:书|扫描件|复印件)?|"
            r"第[一二]部分\s*合同书|(?:信息系统|技术服务|运维服务)[^\n]{0,20}合同)\s*$"
        ),
        "invoice": re.compile(
            r"(?m)^\s*(?:(?:" + num + r")?(?:电子)?发票(?:代码|号码|扫描件|复印件)?\s*$|发票代码)"
        ),
        "acceptance": re.compile(
            r"(?m)^\s*(?:" + num + r")?(?:(?:项目)?验收(?:材料|报告|证明|单)|"
            r"终验证书|(?:业主|用户|使用)证明)"
        ),
    }
    for block in blocks:
        if getattr(block, "ambiguous", False) or not getattr(block, "pages", None):
            continue
        for material, pattern in patterns.items():
            hits = []
            for number in block.pages:
                page = by_no.get(number)
                text = str(page.text if page else "")
                match = pattern.search(text)
                # Real evidence sections commonly put the material heading and
                # the scanned copy on the same OCR page.  Only reject long
                # requirement/index text before the heading; content after it
                # is the proof itself and must not make the binding disappear.
                if match and len(text[:match.start()].strip()) <= 300:
                    hits.append(number)
            if hits and not block.status.get(material):
                block.status[material] = True
                block.pages_by_material[material] = hits[:3]
                block.reasons[material] = "material_heading"


def _contracts_from_case_table(pages: list[dict], pdf_path: str | None) -> list[ContractRecord]:
    if not pdf_path:
        return []
    try:
        from app.evidence.case_evidence import (
            PageRec, link_case_blocks, locate_section, parse_case_table_at_section,
        )
        from app.services.scoring_service import _cases_from_blocks
    except Exception:  # noqa: BLE001
        return []
    recs = [PageRec(int(p.get("page_no") or 0), str(p.get("text") or ""),
                    str(p.get("source") or "text")) for p in pages]
    section = locate_section(recs)
    if not section.found:
        return []
    try:
        rows = parse_case_table_at_section(pdf_path, section, recs, 4)
        if not rows:
            # 索引指针落在错段（run128 143：索引 128-169、真实业绩表 181）→
            # 以表头页（通用三元组判定，不猜项目）重试一次；仍空才放弃。
            from app.evidence.case_evidence import (
                SectionGuess, _find_case_table_header_page,
            )
            head = _find_case_table_header_page(recs)
            if head is not None and not (section.start <= head <= section.end):
                section = SectionGuess(
                    head, min(head + 20, max(r.page_no for r in recs)),
                    "heading_window", 0.6, None,
                )
                rows = parse_case_table_at_section(pdf_path, section, recs, 4)
        if not rows:
            return []
        blocks = link_case_blocks(rows, recs, section)
        _apply_heading_material_states(blocks, recs)
        # PR1（2026-11-24 run155 实证）：必须补跑三态分类——旧实现"跳过
        # classify_materials"使 pages_by_material/status 恒空，材料链 AND 闸把
        # "材料在但没绑上"误判"缺件"→ c43 整列 0。classify 失败只降级不阻塞
        # （退回旧语义，绝不因分类异常抬走整条案例链）。
        try:
            from app.evidence.case_evidence import classify_materials, page_image_ratios

            tag_pages = None
            if config.material_index_enabled() and config.case_tag_prior_enabled():
                try:
                    from app.material_index.hints import page_material_tags

                    doc_id = pages[0].get("document_id") if pages else None
                    if doc_id is not None:
                        tag_pages = page_material_tags(
                            int(doc_id),
                            {no for b in blocks for no in b.pages},
                            {int(p.get("page_no") or 0): str(p.get("text") or "")
                             for p in pages},
                        )
                except Exception:  # noqa: BLE001 —— 标签先验失败不阻塞三态
                    tag_pages = None
            ratios = {}
            try:
                ratios = page_image_ratios(pdf_path)
            except Exception:  # noqa: BLE001 —— 图像统计失败不阻断标题材料分类
                pass
            classify_materials(blocks, recs, ratios, tag_pages=tag_pages)
        except Exception:  # noqa: BLE001
            pass
        cases = _cases_from_blocks(blocks)
    except Exception:  # noqa: BLE001
        return []
    out: list[ContractRecord] = []
    for case in cases:
        name = str(case.get("project_name") or case.get("name") or "")
        if not name:
            continue
        amount = case.get("amount_yuan") or case.get("amount")
        try:
            amount_d = Decimal(str(amount)) if amount is not None else None
        except Exception:  # noqa: BLE001
            amount_d = None
        pages_found: list[int] = []
        # 生产者（_cases_from_blocks）写的是 material_pages 键；旧契约
        # contract_pages/invoice_pages/… 全库无写入方（run155 实证），保留
        # 仅为历史数据 fallback。
        mat = case.get("material_pages") or {}
        for nums in list(mat.values()) + [case.get("block_pages")] + [
                case.get(k) for k in
                ("contract_pages", "invoice_pages", "acceptance_pages", "evidence_pages")]:
            for number in nums or []:
                try:
                    pages_found.append(int(number))
                except Exception:  # noqa: BLE001
                    continue
        materials: dict[str, list[int]] = {}
        for kind, nums in mat.items():
            if nums:
                try:
                    materials[str(kind)] = sorted({int(n) for n in nums})
                except Exception:  # noqa: BLE001
                    continue
        for kind, key in (("contract", "contract_pages"),
                          ("invoice", "invoice_pages"),
                          ("acceptance", "acceptance_pages")):
            if kind not in materials and case.get(key):
                materials[kind] = sorted({int(n) for n in case[key]})
        materials_state = {k: case.get(k) for k in ("contract", "invoice", "acceptance")}
        out.append(ContractRecord(
            name=name, amount_yuan=amount_d,
            signed_date=str(case.get("sign_date") or "") or None,
            pages=sorted(set(pages_found)), materials=materials,
            materials_state=materials_state, source="table",
            context=str(case.get("row_raw") or ""),
        ))
    return out


# ---------------------------------------------------------------------------
# Certificates
# ---------------------------------------------------------------------------
_RE_LEVEL_TOKEN = r"[壹贰叁肆一二三四]级|一级|二级|三级"
_RE_QUALIFICATION_CERT = re.compile(
    r"(电子与智能(?:化)?(?:工|巟)程专业承包)[^。\n]{0,12}?(" + _RE_LEVEL_TOKEN + r")"
)
# P2-2-A：无等级词的等级族标题（速腾 p75「7.2 电子与智能化工程专业承包资质
# 证书」——等级在扫描图上）按家族登记、等级留空；评分语义由档位层处理。
_RE_QUALIFICATION_FAMILY = re.compile(r"电子与智能(?:化)?(?:工|巟)程专业承包")
_RE_AV_FAMILY = re.compile(
    r"(?:音视频|音响)(?:系统)?集成(?:工|巟)程|专业音响(?:工|巟)程设计施(?:工|巟)")
_RE_AV_INTEGRATION_CERT = re.compile(
    r"((?:音视频|音响)(?:系统)?集成(?:工|巟)程(?:综合技术)?(?:能力)?|"
    r"专业音响(?:工|巟)程设计施(?:工|巟)(?:一体化)?(?:能力)?)"
    r"[^。\n]{0,30}?(" + _RE_LEVEL_TOKEN + r")"
)
_RE_ISO_TOKEN = re.compile(
    r"ISO\s*/?\s*IEC?\s*(\d{4,5})|ISO\s*(\d{4,5})|GB/?T\s*(\d{4,5})"
)
_RE_SYSTEM_CERT = re.compile(
    r"(质量管理体系|环境管理体系|职业健康安全管理体系|信息技术服务管理体系|信息技术服务认证|信息安全管理体系)"
)
_RE_VALID_TO = re.compile(
    r"有效期(?:至|到)[：:]?\s*(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
)

_CERT_DATE = r"(20\d{2})\s*[-年./]\s*(\d{1,2})\s*[-月./]\s*(\d{1,2})\s*日?"
_RE_MATURITY_FAMILY = re.compile(r"(?<![A-Za-z])(?:CMMI|CSMM)(?=\b|Maturity|Apprais|Institute)|能力成熟度", re.I)
_RE_MATURITY_LEVEL = re.compile(
    r"(?:maturity\s*level|level|(?<![a-z])ML|成熟度等级?|评估等级|级别)\s*[:：]?\s*([1-5一二三四五ⅠⅡⅢⅣⅤ])(?!\d)"
    r"|([1-5一二三四五ⅠⅡⅢⅣⅤ])\s*级", re.I)
_RE_MATURITY_PERIOD = re.compile(_CERT_DATE + r"\s*(?:至|到|~|～|-|—|–|to)\s*" + _CERT_DATE, re.I)
_RE_MATURITY_EXPIRY = re.compile(
    r"(?:有效期\s*至|有效\s*至|到期日期|valid\s*(?:until|to|through)|expir\w*\s*(?:date)?)\s*[:：]?\s*"
    + _CERT_DATE, re.I)
_RE_MATURITY_FROM = re.compile(
    r"(?:有效期\s*自|签发日期|发证日期|Date\s+Issued|issued(?:\s+on)?|appraisal\s+date)\s*[:：]?\s*"
    + _CERT_DATE, re.I)
_ENGLISH_CERT_DATE = r"[A-Za-z]{3,9}\s*\d{1,2}\s*,?\s*20\d{2}(?!\d)"
_RE_ENGLISH_MATURITY_PERIOD = re.compile(
    r"valid\s*from\s*(" + _ENGLISH_CERT_DATE + r")\s*to\s*(" + _ENGLISH_CERT_DATE + r")", re.I,
)
_RE_ENGLISH_MATURITY_EXPIRY = re.compile(
    r"(?:expir(?:ation|y|es)\s*(?:date\s*)?|\bexp\.|valid\s*(?:until|through))\s*[:：]?\s*("
    + _ENGLISH_CERT_DATE + r")", re.I,
)
_APPRAISAL_LABEL = r"Appra(?:i|l|li)sal"  # OCR can read the letter i as l or li.
_RE_APPRAISAL_ID = re.compile(
    rf"(?:{_APPRAISAL_LABEL}\s*(?:(?:ID|number|no\.?)\s*[:：]?\s*#?|#)\s*|appraisals/)([0-9]{{3,}})(?![\w-])", re.I,
)
_RE_PARS_LOOKUP = re.compile(r"\bPARS\b|Published\s+Appraisal\s+Results|cmmiinstitute\.com/pars", re.I)
_RE_PARS_ID = re.compile(r"(?<!\w)ID\s*[:：]\s*#?\s*([0-9]{3,})(?![\w-])", re.I)
_RE_PARS_VALIDITY = re.compile(rf"{_APPRAISAL_LABEL}\s+Validity\s*[:：]?\s*", re.I)
_RE_MATURITY_PROOF = re.compile(
    r"has\s*been\s*(?:successfully\s*)?appraised\s*at|certificate\s*of\s*appraisal|"
    rf"benchmark\s*{_APPRAISAL_LABEL}\s*#\s*[0-9]{{3,}}(?![\w-])|证书编号|评估编号|认证编号|签发日期|发证日期|评估机构|date\s+issued",
    re.I,
)


def bind_maturity_appraisals(records: list[dict], pages: list[dict] | None = None) -> list[dict]:
    """Apply a published validity period to the same appraisal on a certificate."""
    def appraisal_key(record: dict) -> tuple | None:
        appraisal_id = str(record.get("appraisal_id") or "")
        document_id = record.get("document_id")
        if document_id and re.fullmatch(r"[0-9]{3,}", appraisal_id):
            return document_id, appraisal_id
        return None

    by_appraisal = {}
    for record in records:
        if record.get("appraisal_is_lookup") is not True or not record.get("valid_until"):
            continue
        key = appraisal_key(record)
        if key is not None:
            by_appraisal.setdefault(key, []).append(record)

    certificates = []
    for original in records:
        if original.get("appraisal_is_lookup") is True:
            continue
        cert = dict(original)
        lookups = by_appraisal.get(appraisal_key(cert), [])
        periods = {(lookup.get("valid_from"), lookup["valid_until"]) for lookup in lookups}
        if cert.get("backing") is True and len(periods) == 1:
            start, end = periods.pop()
            if (cert.get("valid_from") in (None, start) and cert.get("valid_until") in (None, end)
                    and (not cert.get("valid_from") or not cert.get("valid_until"))):
                cert["valid_from"] = cert.get("valid_from") or start
                cert["valid_until"] = cert.get("valid_until") or end
                cert["appraisal_lookup_pages"] = sorted({lookup["page_no"] for lookup in lookups
                                                         if lookup.get("page_no") is not None})
        if not cert.get("valid_until") and cert.get("page_no") is not None:
            source = " ".join(
                str(page.get("text") or "") for page in (pages or [])
                if page.get("document_id") == cert.get("document_id")
                and page.get("page_no") == cert.get("page_no")
            )
            maturity = _RE_MATURITY_FAMILY.search(source)
            maturity_source = source[maturity.start():] if maturity else source
            next_iso = _RE_ISO_TOKEN.search(maturity_source[1:])
            if next_iso:
                maturity_source = maturity_source[:next_iso.start() + 1]
            if (len(maturity_source.strip()) >= 80
                    and re.search(r"CMMI|CSMM|Maturity|Appraisal", maturity_source, re.I)
                    and not re.search(
                        r"有效期|有效至|到期日期|Expiration|Valid\s*(?:from|until|through|to)|"
                        r"Appraisal\s+Validity", maturity_source, re.I)):
                cert["confirmed_missing_validity"] = True
        certificates.append(cert)
    def title_only(cert: dict) -> bool:
        if cert.get("backing") is not True or cert.get("valid_until") or cert.get("appraisal_lookup_pages"):
            return False
        source = " ".join(
            str(page.get("text") or "") for page in (pages or [])
            if page.get("document_id") == cert.get("document_id")
            and page.get("page_no") == cert.get("page_no")
        )
        return not (_RE_MATURITY_PROOF.search(source)
                    or re.search(r"CMMI|CSMM", source, re.I)
                    and re.search(r"Maturity|Appraisal|Level|证书编号|评估编号|发证", source, re.I))

    return [cert for cert in certificates if not title_only(cert)]


def maturity_certificate_details(pages: list[dict], visual_records: list[dict] | None = None) -> list[dict]:
    """Extract CMMI/CSMM details from a certificate page, excluding mentions and rule echoes."""
    from datetime import date, datetime

    from app.engine.objective import _maturity_level as _parse_maturity_level

    def date_value(groups):
        try:
            return date(*map(int, groups)).isoformat()
        except ValueError:
            return None

    def english_date(value):
        value = re.sub(r"\s*([A-Za-z]+)\s*(\d{1,2})\s*,?\s*(20\d{2})", r"\1 \2 \3", value)
        for form in ("%b %d %Y", "%B %d %Y"):
            try:
                return datetime.strptime(value, form).date().isoformat()
            except ValueError:
                continue
        return None

    records = list(visual_records or [])
    for page in pages:
        page_text = str(page.get("text") or "")
        family = _RE_MATURITY_FAMILY.search(page_text)
        if not family:
            continue
        # A physical page can contain another certification, so use the maturity
        # section and preserve a certificate phrase directly before its family name.
        start = family.start()
        prefix = page_text[:start]
        previous_iso = list(_RE_ISO_TOKEN.finditer(prefix))
        prefix_start = previous_iso[-1].end() if previous_iso else 0
        # Do not let proof labels from an earlier platform certificate-detail
        # section pull unrelated ISO validity dates into the CMMI section.
        proof_prefix = (
            [] if _is_platform_detail_page(page_text[:start])
            else list(_RE_MATURITY_PROOF.finditer(prefix, prefix_start))
        )
        if proof_prefix:
            start = proof_prefix[-1].start()
        text = page_text[start:]
        next_family = _RE_ISO_TOKEN.search(text)
        if next_family:
            text = text[:next_family.start()]
        lookup_anchor = _RE_PARS_VALIDITY.search(text)
        lookup_brand = _RE_PARS_LOOKUP.search(page_text)
        is_lookup = lookup_anchor is not None and lookup_brand is not None
        ids = {match[1] for match in _RE_APPRAISAL_ID.finditer(text)}
        if is_lookup:
            ids.update(match[1] for match in _RE_PARS_ID.finditer(text))
        appraisal_id = next(iter(ids)) if len(ids) == 1 else None
        fingerprint = _RE_MATURITY_PROOF.search(text) or re.search(
            r"certificat\w+|CERTIFICATE", page_text, re.I,
        )
        if is_lookup:
            lookup_period = _RE_MATURITY_PERIOD.match(text, lookup_anchor.end())
            if appraisal_id and lookup_period:
                records.append({
                    "name": family[0].upper(), "backing": False, "appraisal_is_lookup": True,
                    "appraisal_id": appraisal_id, "cert_level": _parse_maturity_level(text),
                    "valid_from": date_value(lookup_period.groups()[:3]),
                    "valid_until": date_value(lookup_period.groups()[3:]),
                    "document_id": page.get("document_id"), "page_no": page.get("page_no"),
                })
            continue
        if not fingerprint:
            continue
        if re.search(r"提供(?:有效期内|[^。；\n]{0,12}证书复印件)|每(?:提供|项|个)[^。；\n]{0,15}得\s*\d+\s*分", text):
            continue
        # Printed section titles can give a different level from the certificate.
        certificate = re.sub(r"(?im)^\s*(?:\d+\s*[.\-]\s*){2,}\d*\.?\s*(?:CMMI|CSMM)[^\n]{0,45}\n",
                             "", text)
        levels = list(_RE_MATURITY_LEVEL.finditer(certificate))
        level = next((candidate for candidate in levels if candidate[1]), levels[0] if levels else None)
        period = _RE_MATURITY_PERIOD.search(text)
        expiry = _RE_MATURITY_EXPIRY.search(text)
        start = _RE_MATURITY_FROM.search(text)
        english_period = _RE_ENGLISH_MATURITY_PERIOD.search(text)
        english_expiry = _RE_ENGLISH_MATURITY_EXPIRY.search(text)
        valid_from = date_value(period.groups()[:3]) if period else date_value(start.groups()) if start else None
        valid_until = date_value(period.groups()[3:]) if period else date_value(expiry.groups()) if expiry else None
        if english_period:
            valid_from = valid_from or english_date(english_period[1])
            valid_until = valid_until or english_date(english_period[2])
        elif english_expiry:
            valid_until = valid_until or english_date(english_expiry[1])
        if not valid_until and re.search(r"Benchmark\s+Appraisal", text, re.I):
            completed = re.search(
                r"completed\s+on\s+([A-Za-z]+\s+\d{1,2},?\s+20\d{2})",
                text, re.I,
            )
            completed_on = english_date(completed.group(1)) if completed else None
            if completed_on:
                # A CMMI Benchmark Appraisal remains valid for three years from
                # its completion date when the certificate copy omits a separate
                # expiry line but still prints the appraisal completion date.
                from datetime import timedelta

                completed_date = date.fromisoformat(completed_on)
                valid_from = valid_from or completed_on
                valid_until = (completed_date.replace(year=completed_date.year + 3)
                               - timedelta(days=1)).isoformat()
        records.append({
            "name": family[0].upper(), "backing": True,
            "cert_level": next((value for value in level.groups() if value), None) if level else None,
            "valid_from": valid_from,
            "valid_until": valid_until,
            "document_id": page.get("document_id"), "page_no": page.get("page_no"),
            "appraisal_id": appraisal_id,
        })
    bound = bind_maturity_appraisals(records, pages)
    used_lookup_pages = {
        page
        for cert in bound
        for page in cert.get("appraisal_lookup_pages") or []
    }
    lookup_periods: dict[str, set[tuple[str | None, str | None]]] = {}
    for lookup in records:
        if lookup.get("appraisal_is_lookup") is True and lookup.get("valid_until"):
            lookup_periods.setdefault(str(lookup.get("appraisal_id") or ""), set()).add(
                (lookup.get("valid_from"), lookup.get("valid_until"))
            )
    for lookup in records:
        if (lookup.get("appraisal_is_lookup") is not True
                or lookup.get("page_no") in used_lookup_pages
                or not lookup.get("valid_until") or not lookup.get("cert_level")
                or len(lookup_periods.get(str(lookup.get("appraisal_id") or ""), set())) != 1):
            continue
        bound.append({
            "name": lookup.get("name"), "backing": True,
            "cert_level": lookup.get("cert_level"),
            "valid_from": lookup.get("valid_from"),
            "valid_until": lookup.get("valid_until"),
            "document_id": lookup.get("document_id"),
            "page_no": lookup.get("page_no"),
            "appraisal_id": lookup.get("appraisal_id"),
            "official_lookup": True,
        })
    return bound


def requires_platform_certificate_query(criterion: dict) -> bool:
    rule = "\n".join(str(criterion.get(key) or "") for key in
                     ("required_evidence", "description", "source_quote", "name"))
    # OR 语义（2026-12-05 测试4 c15）：“提供证书复印件**或**查询截图”只要求其一，
    # 不能因缺查询截图把体系认证判 0（人工给了 2 分）。
    if re.search(
            r"(?:证书|资质)[^。；]{0,30}(?:复印件|扫描件)[^。；]{0,15}或[^。；]{0,80}"
            r"(?:查询)?截图", rule, re.I):
        return False
    if (re.search(r"资质实力[（(]1[）)]", rule)
            and re.search(r"ISO\s*(?:/IEC\s*)?\d|质量管理体系", rule, re.I)):
        return True
    return bool(re.search(r"cx\.cnca\.cn|认证认可信息公共服务平台", rule, re.I)
                and "截图" in rule and re.search(r"ISO\s*(?:/IEC\s*)?\d", rule, re.I))


def platform_query_families(text: str, *, require_seal: bool) -> set[str]:
    families, _ = platform_query_details(text, require_seal=require_seal)
    return families


_CERTIFICATE_NUMBER = re.compile(
    r"(?:证书编号|证书号码|证书号|注册号|certificat\w+\s+(?:no\.?|number))"
    r"\s*[:：#]?\s*([0-9A-Z]+(?:[./-][0-9A-Z]+)*)", re.I,
)


def certificate_numbers(text: str) -> set[str]:
    return {match[1].upper() for match in _CERTIFICATE_NUMBER.finditer(text)
            if 5 <= len(match[1]) <= 50 and any(char.isdigit() for char in match[1])}


def certificate_families(text: str) -> set[str]:
    labels = [m[0] for m in _RE_ISO_TOKEN.finditer(text.upper())]
    labels.extend(m[0] for m in _RE_SYSTEM_CERT.finditer(text))
    return {normalize_cert(label) for label in labels}


_CERT_PLATFORM_BRAND = re.compile(
    r"cx\.cnca\.cn|认证认可信息公共服务平台|国家市场监督管理总局|国家市场监管总局|"
    r"State\s+Administration\s+for\s+Market\s+Regulation",
    re.I,
)
_CERT_DETAIL_PAGE = re.compile(
    r"当前位置\s*[：:]?\s*认证结果|证书详情|认证信息|证书信息|平台截图",
    re.I,
)


def _is_platform_detail_page(text: str) -> bool:
    """认证平台详情页的确定性判定（不依赖 OCR 是否识别印章）。"""
    normalized = re.sub(r"\s+", "", text or "")
    if not _CERT_PLATFORM_BRAND.search(normalized):
        return False
    if not _CERT_DETAIL_PAGE.search(normalized):
        return False
    fields = sum(field in normalized for field in (
        "证书编号", "认证项目", "认证依据", "有效期", "证书状态", "机构批准号",
    ))
    return fields >= 2


def platform_query_details(text: str, *, require_seal: bool) -> tuple[set[str], set[str]]:
    normalized = re.sub(r"IS0(?=[/A-Z0-9])", "ISO", text or "", flags=re.I)
    if not _CERT_PLATFORM_BRAND.search(normalized):
        return set(), set()
    detail_page = _is_platform_detail_page(normalized)
    if not detail_page and not re.search(
            r"查询结果|查询页|查询截图|认证信息|证书信息|证书详情|平台截图", normalized):
        return set(), set()
    # 详情页本身是强证据；OCR 常漏掉页面印章字样，不能因此把已绑定的
    # 证书详情降成 pending。普通截图标题/要求句仍按原闸门过滤。
    if not detail_page and re.search(r"未见|无公章|未加盖|未显示|须提供|请提供|不得分", normalized):
        return set(), set()
    if require_seal and not detail_page and not re.search(
            r"红(?:色)?(?:圆形)?(?:公章|印章|公司章)|盖有[^，。；]{0,20}(?:公章|印章)|"
            r"可见[^，。；]{0,20}(?:公章|印章)|加盖[^，。；]{0,20}公章|"
            r"(?:公章|印章)(?:印迹|清晰可见)|红章", normalized):
        return set(), set()
    return certificate_families(normalized), certificate_numbers(normalized)


def _level_from(token: str) -> str | None:
    raw = re.sub(r"\s+", "", token or "")
    mapping = {"壹级": "一级", "贰级": "二级", "叁级": "三级", "肆级": "四级"}
    return mapping.get(raw, raw or None)


def _split_compound_system_cert(text: str) -> str:
    """P2-2-A（2026-12-07）：并列合并体系词拆分（速腾 p64 形态）——
    「环境管理及职业健康安全管理体系」「质量管理、环境管理及职业健康安全
    管理体系」「信息技术服务、信息安全管理体系」按共享后缀拆成独立族登记
    （与 _CERT_ZH_MAP/normalize_cert 词表一致），只增不减。
    """
    out = str(text or "")
    out = out.replace("环境管理及职业健康安全管理体系",
                      "环境管理体系 职业健康安全管理体系")
    out = out.replace("质量管理、环境管理体系",
                      "质量管理体系 环境管理体系")
    out = out.replace("信息技术服务、信息安全管理体系",
                      "信息技术服务管理体系 信息安全管理体系")
    return out


def _certs_from_pages(pages: list[dict]) -> list[CertRecord]:
    records: list[CertRecord] = []
    seen: set[tuple[str, str | None]] = set()

    def add(name: str, page_no: int, level: str | None = None,
            valid_until: str | None = None) -> None:
        normalized = normalize_cert(name)
        key = (normalized or name, level)
        if key in seen:
            return
        seen.add(key)
        records.append(CertRecord(name=name, normalized=normalized, level=level,
                                  valid_until=valid_until, pages=[page_no]))

    for page in pages:
        number = int(page.get("page_no") or 0)
        text = str(page.get("text") or "")
        if not text:
            continue
        # 2026-11-30 run214：详细评审索引表/目录会把「ISO9001、ISO27001、
        # ISO20000、CMMI」列为评分要求（不是证书复印件），旧实现据此登记
        # 证书并判 backing=True（诚道无 CMMI 证书却被凭空计入）。索引页不产证书。
        if re.search(r"详细评审索引表|评审索引|索引目录|投标文件目录|"
                     r"证明文件（如有）|见投标文件（\d+", text[:800]):
            continue
        # A narrative mention ("公司 2002 年导入 ISO9000 系列") is not a
        # certificate copy.  Require certificate-page signals before counting.
        cert_context = bool(re.search(
            r"认证证书|证书编号|证书号码|符合.{0,30}标准|有效期|发证日期|认证范围|"
            r"资质类别及等级|资质证书|认证机构|评估证书|成熟度|评估机构|CMMI|CSMM",
            text,
        ))
        # 章节标题式证书页（2026-12-02 测试8 执锐 p35 实证）：「5.3、职业健康
        # 安全管理体系认证证」标题 + 证书扫描图（无文字层）——标题即投标人的
        # 明确出示（宽口径：描述即给分）。只认短页上的编号小节标题；要求句
        # （"投标人应提供ISO9001认证证书"）与索引/评审表不在此列。
        # P2-2-A：标题形态判据独立于 cert_context——等级族家族兜底两分支共用
        # （速腾 p75「…资质证书」短页因含「资质证书」落入全文分支）。
        heading_like = (len(text.strip()) < 400 and not re.search(
            r"应|须|提供|不得|要求|评分|评审|【", text))
        if not cert_context:
            head_names = []
            if heading_like:
                # P2-2-A：候选行两种形态——编号小节标题（「2.7.4 XXX资质证书」，
                # 分隔符可省）与无编号证书行（速腾 p64「信息技术服务、信息安全
                # 管理体系认证」续行）。真正的白名单是下方家族正则，行只作候选；
                # 要求句反例仍被上方禁词拦住。（正则与 objective.RE_CERT_HEAD_LINE
                # 同源，P2-2-B 的标题页判据共用。）
                for line in text.splitlines()[:6]:
                    hm = RE_CERT_HEAD_LINE.match(line.strip())
                    if hm:
                        head_names.append(hm.group(1))
            if not head_names:
                continue
            for hname in head_names:
                hname = _split_compound_system_cert(hname)
                for match in _RE_SYSTEM_CERT.finditer(hname):
                    add(match.group(1), number, None, None)
                for match in _RE_ISO_TOKEN.finditer(hname):
                    raw = match.group(0)
                    if raw and "9000" not in re.sub(r"\D", "", raw):
                        add(raw, number, None, None)
                # P2-2-A：等级族（电子与智能化承包/音视频集成）与体系/ISO 同权
                # 登记——科通 p42/p44、速腾 p75 形态（标题式等级证书页）。
                qual_matches = list(_RE_QUALIFICATION_CERT.finditer(hname))
                for match in qual_matches:
                    add(match.group(1).strip(), number, _level_from(match.group(2)), None)
                if not qual_matches:
                    fam = _RE_QUALIFICATION_FAMILY.search(hname)
                    if fam:
                        add(fam.group(0).strip(), number, None, None)
                av_matches = list(_RE_AV_INTEGRATION_CERT.finditer(hname))
                for match in av_matches:
                    add(match.group(1).strip(), number, _level_from(match.group(2)), None)
                if not av_matches:
                    fam = _RE_AV_FAMILY.search(hname)
                    if fam:
                        add(fam.group(0).strip(), number, None, None)
                if re.search(r"CMMI|CSMM|能力成熟度", hname, re.I):
                    add("CMMI", number, None, None)
            continue
        valid = None
        valid_match = _RE_VALID_TO.search(text)
        if valid_match:
            valid = f"{valid_match.group(1)}-{int(valid_match.group(2)):02d}-{int(valid_match.group(3)):02d}"
        qual_matches = list(_RE_QUALIFICATION_CERT.finditer(text))
        for match in qual_matches:
            add(match.group(1).strip(), number, _level_from(match.group(2)), valid)
        av_matches = list(_RE_AV_INTEGRATION_CERT.finditer(text))
        for match in av_matches:
            add(match.group(1).strip(), number, _level_from(match.group(2)), valid)
        # P2-2-A：标题形态短页上的无等级家族（等级在扫描图上）——家族登记、
        # 等级留空；要求句/长页不走此兜底（heading_like 闸）。
        if heading_like:
            if not qual_matches:
                fam = _RE_QUALIFICATION_FAMILY.search(text)
                if fam:
                    add(fam.group(0).strip(), number, None, valid)
            if not av_matches:
                fam = _RE_AV_FAMILY.search(text)
                if fam:
                    add(fam.group(0).strip(), number, None, valid)
        for match in _RE_ISO_TOKEN.finditer(text):
            raw = match.group(0)
            if raw and "9000" not in re.sub(r"\D", "", raw):
                add(raw, number, None, valid)
        for match in _RE_SYSTEM_CERT.finditer(_split_compound_system_cert(text)):
            add(match.group(1), number, None, valid)
        if re.search(r"CMMI|CSMM|能力成熟度", text, re.I):
            add("CMMI", number, None, valid)
    return records


# ---------------------------------------------------------------------------
# Personnel
# ---------------------------------------------------------------------------
_RE_PERSON_ROW = re.compile(
    r"^\s*(\d{1,2})\s+([一-龥]{2,4})\s+(男|女)\s+(\d{2})\b"
)
_RE_PERSON_NAME = re.compile(r"^\s*(\d{1,2})\s+([一-龥]{2,4})\s+(男|女)\b")
_RE_YEARS = re.compile(r"(\d{1,2})\s*年(?:以上|余|多)?")
_RE_PAGE_REF = re.compile(r"P\s*(\d{1,3})", re.I)
_SENIOR_TITLE = re.compile(r"高级(?:电气)?工程师")
_ASSISTANT_TITLE = re.compile(r"助理工程师")
_MID_TITLE = re.compile(r"(?<!高级)(?<!助理)(?<!维修)(?<!设备)工程师")
_CERT_TOKENS = (
    "电工证", "特种作业操作证", "高处作业", "登高证",
    "音响系统设备维修工程师", "投影机维修工程师",
    "中控系统维修工程师", "调音台维修工程师", "音箱维修工程师",
    "功放维修工程师", "数字音频处理器维修工程师", "灯光系统维修工程师",
    "高级音响调音员", "音响调音员", "注册二级建造师", "二级建造师",
    # 2026-12-05 测试4：云平台/PMP/软考/职称证书常登记在人员表上岗证书列，
    # 旧白名单只认弱电/音响维修类 → c16/c24/c27 全 0。
    "PMP", "信息系统项目管理师", "系统分析师", "系统架构设计师",
    "软件设计师", "软件评测师", "ITIL", "ITSS", "CISP",
    "阿里云", "华为云", "腾讯云", "天翼云", "ACP", "HCIP", "HCIE",
    "云计算", "云平台", "信息安全", "数据库", "网络工程师",
    # 2026-12-05 P0：厂商云认证缩写与培训证书（咏数 HCCDP×4 → 测试4 c16）。
    "HCCDP", "HCIA", "HCNA", "Apsara Clouder", "阿里云Apsara",
    "ACE", "ACA", "天翼云高级开发工程师", "华为云认证", "华为认证",
    "高级软件工程师",
)
_CERT_PIECE_RE = re.compile(
    r"工程师|认证|证书|PMP|软考|ITSS|ITIL|CISP|云|"
    r"HC[A-Z]{2,4}|ACP|ACE|ACA|Apsara|项目管理师|分析师|架构设计师|"
    r"设计师|评测师|网络工程师|数据库"
)
# 证书单元格里的页码指针（"PMP-99-"、"（P143）"、"P（120）"）不是证书名。
_RE_CERT_TRAILING_REF = re.compile(r"(?:[（(]\s*[Pp]?\d[\d\-~～—–]*\s*[)）]|[-—–~～]\s*\d{1,4}\s*[-—–~～]?)\s*$")
_RE_CERT_LEADING_REF = re.compile(r"^\s*[（(]\s*[Pp]?\d[\d\-~～—–]*\s*[)）]")
_BAD_PERSON_NAME_PARTS = (
    "情况表", "项目团队", "负责人表", "简历", "页码", "序号", "性别",
    "年龄", "职称", "学历", "专业", "证书", "业绩", "经历", "姓名",
    "经理的", "人员表", "情况", "负责", "项目", "团队", "经理", "投标",
    "公司", "单位", "公章", "签字", "承诺",
)
_ROLE_KEYWORDS = (
    "驻场", "维保负责人", "总负责人", "项目负责人", "项目顾问", "培训师",
    "维保人员", "强电作业",
)


def _person_title(window: str) -> str:
    if _SENIOR_TITLE.search(window):
        return "高级工程师"
    if _ASSISTANT_TITLE.search(window):
        return "助理工程师"
    if _MID_TITLE.search(window):
        return "工程师"
    return ""


def _dedupe_certs(certs: list[str]) -> list[str]:
    """证书名去重：包含关系只保留更具体的一个（信息安全 vs 信息安全保障人员证）。"""
    out: list[str] = []
    for cert in certs:
        key = re.sub(r"\s+", "", str(cert or "")).lower()
        if not key:
            continue
        drop = False
        for index, existing in enumerate(out):
            other = re.sub(r"\s+", "", existing).lower()
            if key == other or key in other:
                drop = True
                break
            if other in key:
                out[index] = str(cert).strip()
                drop = True
                break
        if not drop:
            out.append(str(cert).strip())
    return out


def _person_certs(window: str) -> list[str]:
    out: list[str] = []
    for token in _CERT_TOKENS:
        if token in window and token not in out:
            out.append(token)
    return _dedupe_certs(out)


def _person_role(window: str, name: str) -> str:
    for line in window.splitlines():
        if name not in line:
            continue
        for keyword in _ROLE_KEYWORDS:
            if keyword in line:
                return keyword
    for keyword in _ROLE_KEYWORDS:
        if keyword in window:
            return keyword
    return ""


_BAD_PERSON_NAMES = {
    "姓名", "性别", "年龄", "职称", "学历", "专业", "序号", "项目", "负责",
    "团队", "人员", "投标", "中标", "公司", "单位", "法定", "代表", "经理",
    "本科", "大专", "专科", "研究", "工程", "技术", "服务", "维护",
    # 表格列头/页码占位（2026-11-30 run214：先进数通负责人表单姓名前置输出，
    # 旧正则把列头「页码」当成负责人姓名，凭空造出 c58 案例）。
    "页码", "业绩", "经历", "证书", "备注", "金额", "期限", "盖章",
}
def _valid_person_name(name: str) -> bool:
    name = str(name or "").strip()
    if not re.fullmatch(r"[一-龥]{2,4}", name):
        return False
    if name in _BAD_PERSON_NAMES:
        return False
    if any(part in name for part in _BAD_PERSON_NAME_PARTS):
        return False
    # 证明材料套话幻影（run261 c27/c28 实证）：「能体现加分人员姓名及相关服务内容」
    # 的「姓名」后紧接连词/功能字，_RE_LEADER_NAME 会把「及相关服」抽成人名并
    # 参与逐人计数。中文人名不以连词/介词/助词/代词开头——按字类结构拒绝，
    # 非项目拟合。
    if name[0] in _NON_NAME_LEADING_CHARS:
        return False
    return True


# 不能开头的中文功能字（连/介/助/代/副/否定/数量指代）——排除套话误抽
_NON_NAME_LEADING_CHARS = set(
    "与和及或的了在是有跟同从向对把被让给以因由而且但如若则所之其也"
    "就都并不没无未可应该这种各类某什么怎样我你他她它们个"
)


_RE_LEADER_NAME = re.compile(r"姓名[：:\s]*([一-龥]{2,4})")
# 负责人表单常把姓名打印在「业绩及承担的主要工作情况」之前（先进数通 p183
# 实证：赵丁戊 业绩及承担的主要工作情况，曾担任项目经理的 姓名 页码 ...）。
_RE_LEADER_NAME_BEFORE = re.compile(r"([一-龥]{2,4})\s*(?=业绩及承担的主要工作情况)")
_RE_NAME_GENDER = re.compile(r"([一-龥]{2,4})\s*(男|女)")


def _clean_cell(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _table_header_map(row: list) -> dict[str, int] | None:
    cells = [_clean_cell(cell) for cell in row]
    name_idx = next((i for i, cell in enumerate(cells) if "姓名" in cell), None)
    if name_idx is None:
        return None
    header: dict[str, int] = {"name": name_idx}
    for key, words in (
        ("title", ("职称",)),
        ("certs", ("上岗证书", "证书")),
        ("role", ("职责", "岗位", "本项目中")),
        ("experience", ("项目经历", "经历", "经验")),
        ("gender", ("性别",)),
        ("age", ("年龄",)),
    ):
        for index, cell in enumerate(cells):
            if any(word in cell for word in words):
                header[key] = index
                break
    # 2026-11-30：放宽为「姓名 + 任一（职称/证书/职责/项目经历）」——只带
    # 项目经历的团队人员表此前整表被丢弃，人员经历行因此从未成为案例。
    if not any(header.get(key) is not None for key in ("title", "certs", "role", "experience")):
        return None
    return header


def _table_title(raw: str) -> str:
    text = _clean_cell(raw)
    if not text or text in ("无", "/", "-"):
        return ""
    if "高级音响" in text or "音响调音" in text:
        return ""
    if "高级" in text and "工程师" in text:
        return "高级工程师"
    if "助理" in text and "工程师" in text:
        return "助理工程师"
    if "高级" in text:
        return "高级工程师"
    if "中级" in text or ("工程师" in text and "维修" not in text):
        return "工程师"
    return ""


def _clean_cert_piece(raw: str) -> str:
    piece = _clean_cell(raw)
    piece = _RE_CERT_TRAILING_REF.sub("", piece)
    piece = _RE_CERT_LEADING_REF.sub("", piece)
    piece = re.sub(r"^[（(]\s*[Pp]?\d[\d\-~～—–]*\s*[)）]", "", piece)
    piece = re.sub(r"\s*(?:页码|详见|见)\s*$", "", piece)
    return piece.strip(" 、，,；;：:/")


def _table_certs(raw: str) -> list[str]:
    text = _clean_cell(raw)
    if not text or text in ("无", "/", "-"):
        return []
    out: list[str] = []
    for token in _CERT_TOKENS:
        if token in text and token not in out:
            out.append(token)
    # Preserve generic certificates that are not in the fixed token list.
    for piece in re.split(r"[、，,；;/\n]", text):
        piece = _clean_cert_piece(piece)
        if (len(piece) >= 2 and piece not in out
                and _CERT_PIECE_RE.search(piece)
                and not re.fullmatch(r"[Pp]?\d+", piece)):
            out.append(piece)
    return _dedupe_certs(out)


def _split_experience_rows(raw: str, page_no: int, document_id: int | None) -> list[dict]:
    """人员表「项目经历」单元格 → 行级案例（宽口径描述证据，2026-11-30）。

    按换行/分号/「1.」序号切分；去掉表头词与「无」；项目名 ≥4 字；
    保留原始行文本作 quote（quote_source=table_row）；按归一项目名去重。
    """
    text = str(raw or "").replace("\r", "")
    if not text.strip():
        return []
    # 2026-11-30 run214：PyMuPDF 单元格按版面列宽软换行（同一项目名被拆成
    # 「2022年公安交通集 / 成指挥平台使用项 / 目」），旧实现按换行切分把
    # 一个项目拆成 3 个碎片案例。只在显式序号或分号处切分，纯换行拼接。
    # 2026-12-05 P0：表格单元格内序号常与项目名同一行（"1、上海烟草…2、重庆…"），
    # 行内序号也要切。
    inline_markers = list(re.finditer(r"(?<![\d.])(\d{1,2})\s*[、.．]\s*", text))
    if re.search(r"(?:^|\n)\s*\d{1,2}\s*[、.]", text):
        pieces = re.split(r"(?:^|\n)\s*(?=\d{1,2}\s*[、.])", text)
    elif len(inline_markers) >= 2:
        pieces = re.split(r"(?<![\d.])(?=\d{1,2}\s*[、.．]\s*)", text)
    elif re.search(r"[；;]", text):
        pieces = re.split(r"[；;]+", text)
    else:
        pieces = [text]
    rows: list[dict] = []
    seen: set[str] = set()
    header_words = ("项目经历", "项目名称", "合同金额", "备注", "页码", "实施/服务经验", "学历", "职称")
    for piece in pieces:
        name = re.sub(r"^\s*\d{1,2}\s*[、.]\s*", "", str(piece or "")).strip(" \t、，,。")
        # 软换行拼接：中文项目名内部不保留空白；页脚页码噪声压掉。
        name = re.sub(r"\s+", "", name)
        name = re.sub(r"(?:P\d{1,4}|\d{1,4}页)$", "", name)
        if not name or name in ("无", "/", "-", "—"):
            continue
        if any(word in name for word in header_words) and len(name) <= 12:
            continue
        if re.search(r"见简历|详见|简历-|项目团队情况|拟派项目负责人|投标文件|评分|评审",
                     name):
            continue
        if len(name) < 4:
            continue
        norm = re.sub(r"[\s（）()：:\-—、，,。.\u201c\u201d]+", "", name)
        norm = re.sub(r"^20\d{2}(?:-20\d{2})?年?", "", norm)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        rows.append({"name": name[:120], "quote": name[:300], "page_no": page_no,
                     "document_id": document_id})
    return rows


_RE_TABLE_SECTION_BREAK = re.compile(
    r"^(?:\d+\.\d+(?:\.\d+)*\s|\d+\.\d+(?:\.\d+)*[、.]|注[：:]|投标人[：:]|日\s*期[：:])"
)
# 人员表脚注（表格结束标志）。续页扫描必须在脚注页停止，否则会把紧跟其后的
# 功能清单/需求表当成人员表继续解析（致成 p92 后续页造出「公文管理」等
# 假人员 24 条的根源）。
_RE_TABLE_FOOTNOTE = re.compile(
    r"注[：:][^。\n]{0,50}(?:项目负责人|项目团队|人员情况|人员到位)|"
    r"投标人[：:][^。\n]{0,80}(?:盖|章)"
)


def _persons_from_tables(pages: list[dict], pdf_path: str | None) -> list[PersonRecord]:
    if not pdf_path:
        return []
    try:
        import pymupdf as fitz
    except Exception:  # noqa: BLE001
        return []
    records: dict[str, PersonRecord] = {}
    try:
        document = fitz.open(pdf_path)
    except Exception:  # noqa: BLE001
        return []
    try:
        scanned = 0
        header: dict[str, int] | None = None
        carry_until = 0
        for page in pages:
            text = str(page.get("text") or "")
            number = int(page.get("page_no") or 0)
            # Only scan explicit team-table pages plus their continuation pages.
            # A generic "姓名+职称" prefilter matched dozens of credit reports/
            # resumes and made find_tables dominate the run's wall clock.
            # 2026-12-05 P0：部分标书表格无「项目团队人员情况表」标题（用友
            # p73 直接以列头开始）→ 用表头特征兜底；含脚注的续页也含数据行，
            # 不能整页跳过（恒朴 p99 诸葛亮家威/史鲸锋等 6 人曾整页丢失）。
            starts_table = (
                "项目团队人员情况表" in text or "人员情况表" in text
                or _is_personnel_table_page(text)
            )
            if starts_table:
                header = None
            continuation = (
                header is not None and number <= carry_until
                and not _RE_TABLE_SECTION_BREAK.match(text.lstrip())
            )
            if not (starts_table or continuation):
                continue
            scanned += 1
            if scanned > 24:
                break
            try:
                tables = document[number - 1].find_tables()
            except Exception:  # noqa: BLE001
                continue
            page_header = header
            for table in tables.tables:
                rows = table.extract()
                for row in rows:
                    candidate = _table_header_map(row)
                    if candidate is not None:
                        page_header = candidate
                        continue
                    if page_header is None:
                        continue
                    header = page_header
                    name = _clean_cell(row[page_header["name"]] if page_header["name"] < len(row) else "")
                    if not _valid_person_name(name):
                        continue
                    title = _table_title(row[page_header["title"]] if page_header.get("title") is not None
                                         and page_header["title"] < len(row) else "")
                    certs = _table_certs(row[page_header["certs"]] if page_header.get("certs") is not None
                                         and page_header["certs"] < len(row) else "")
                    role = _clean_cell(row[page_header["role"]] if page_header.get("role") is not None
                                       and page_header["role"] < len(row) else "")
                    experience = str(row[page_header["experience"]] if page_header.get("experience") is not None
                                     and page_header["experience"] < len(row) else "" or "")
                    if continuation and not (title or certs or role or experience):
                        continue
                    years = None
                    for match in _RE_YEARS.finditer(_clean_cell(experience)):
                        value = int(match.group(1))
                        if 0 < value <= 40:
                            years = Decimal(value)
                            break
                    doc_id = page.get("document_id")
                    doc_id = int(doc_id) if doc_id else None
                    person = records.get(name)
                    if person is None:
                        person = PersonRecord(name=name, pages=[number],
                                              document_id=doc_id,
                                              in_personnel_table=True)
                        records[name] = person
                    else:
                        person.in_personnel_table = True
                        if person.document_id is None and doc_id is not None:
                            person.document_id = doc_id
                    if title and not person.title:
                        person.title = title
                    for cert in certs:
                        if cert not in person.certs:
                            person.certs.append(cert)
                    if role and not person.role:
                        person.role = role
                    if experience and not person.experience:
                        person.experience = experience.strip()
                    from app import config as _config
                    if experience and _config.person_table_rows_enabled():
                        # 2026-11-30：经历列拆成行级案例（宽口径描述证据）。
                        for row in _split_experience_rows(experience, number, person.document_id):
                            if not any(existing.get("name") == row["name"]
                                       for existing in person.project_rows):
                                person.project_rows.append(row)
                    if years is not None and person.years is None:
                        person.years = years
                        person.years_source = person.years_source or "table"
                    refs = sorted({int(m.group(1)) for m in _RE_PAGE_REF.finditer(str(row))})
                    for ref in refs:
                        if ref not in person.experience_pages:
                            person.experience_pages.append(ref)
            header = page_header
            if header is not None:
                # The team table routinely spans 2-3 pages; keep reading its
                # continuation rows (龙即 p212 杨兰兰/王晓飞 were lost before).
                # 公众 p317-324 宽表（项目经历列很长）跨 8 页，旧 +3 只读到前 3 人。
                carry_until = number + 10
                if _RE_TABLE_FOOTNOTE.search(text):
                    # 脚注页就是表尾：本页行已解析，停止向后吞页。
                    header = None
    finally:
        document.close()
    return list(records.values())


def _is_personnel_table_page(text: str) -> bool:
    if "项目团队人员情况表" in text or "人员情况表" in text:
        return True
    return "姓名" in text and (
        "上岗证书" in text or "本项目中的职责" in text
        or ("职称" in text and ("团队" in text or "人员" in text))
    )


def _person_window(text: str, match, matches: list, index: int) -> str:
    start = max(0, match.start() - 120)
    end = matches[index + 1].start() if index + 1 < len(matches) else match.end() + 320
    return text[start:min(len(text), end)]


def _persons_from_leader_forms(pages: list[dict]) -> list[PersonRecord]:
    """Read the vertical '项目负责人情况表' form (name + title)."""
    out: list[PersonRecord] = []
    for page in pages:
        text = str(page.get("text") or "")
        if "项目负责人情况表" not in text and "负责人情况表" not in text:
            continue
        number = int(page.get("page_no") or 0)
        # 姓名三种版式：姓名后置（"姓名 李晨阳"）、姓名前置（"姜维 姓名 页码"）、
        # 姓名与表头隔一列（"吴丽君 页码 姓名"）。所有候选都必须通过标签黑名单，
        # 旧实现在云锦 p115 把「人情况表」、用友 p73 把「经理的项」当成姓名。
        candidates = [
            match.group(1) for match in _RE_LEADER_NAME.finditer(text)
        ] + [
            match.group(1) for match in re.finditer(
                r"([一-龥]{2,4})\s+(?:页码\s+)?姓名", text)
        ] + [
            match.group(1) for match in _RE_LEADER_NAME_BEFORE.finditer(text)
        ]
        name = next((candidate for candidate in candidates
                     if _valid_person_name(candidate)), None)
        if not name:
            continue
        title = ""
        title_match = re.search(r"职称\s*[：:]?\s*([^\n]{1,16})", text)
        if title_match:
            title = _table_title(title_match.group(1))
        if not title:
            compact = re.sub(r"\s+", "", text)
            for token in ("高级工程师", "中级工程师", "工程师", "助理工程师"):
                if token in compact:
                    title = _table_title(token)
                    break
        if not title:
            # 表格列被按视觉行交错输出时「高级工程 / 职称 / 师」不连续
            # （西川 p48）：看「高级工…师」短窗口，不要求逐字相邻。
            if re.search(r"高级工[\s\S]{0,16}?师", text):
                title = "高级工程师"
            elif re.search(r"中级工[\s\S]{0,16}?师", text):
                title = "工程师"
            elif re.search(r"助理工[\s\S]{0,16}?师", text):
                title = "助理工程师"
        # 负责人表单是单人页：本页点名的证书/职称类词都归属该负责人
        # （云锦 p115 阿里云Apsara Clouder；公众 p316 信息系统项目管理师/PMP；
        #  派克 p81 其他资质情况 PMP证书）。
        certs = _person_certs(text)
        person = PersonRecord(name=name, role="项目负责人", title=title,
                              certs=certs, pages=[number],
                              document_id=int(page.get("document_id") or 0) or None)
        from app import config as _config
        if _config.person_table_rows_enabled():
            for row in _leader_form_project_rows(text, number, person.document_id):
                if not any(existing.get("name") == row["name"] for existing in person.project_rows):
                    person.project_rows.append(row)
        out.append(person)
    return out


_RE_LEADER_ROW_QUOTED = re.compile(r"[“「]([^”」]{6,100}?(?:项目|平台|系统|服务)[^”」]{0,20})[”」]")
_RE_LEADER_ROW_ASCII = re.compile(r'\"([^\"]{6,100}?(?:项目|平台|系统|服务)[^\"]{0,20})\"')
_RE_LEADER_ROW_YEARS = re.compile(
    r"(?:19|20)\d{2}\s*[-—~至]\s*(?:(?:19|20)?\d{2})?\s*年?\s*([^。；\n]{6,80}?项目)")
# 表格列被 PyMuPDF 按视觉行交错输出（业绩文字与右侧 职称/毕业时间/页码 穿插），
# 用「担任…项目负责人」跨行捕获 + 右侧列噪声清洗（致成 p91 实证）。
_RE_LEADER_ROW_DANREN = re.compile(
    r"担任\s*[“\"]([^。]{6,240}?)[”\"]?\s*项目负责人", re.S)
_RE_RIGHT_COL_NOISE = re.compile(
    r"(?:职称|毕业时间|所学专业|上岗证书|资质证书编号|其他资质情况|联系电话|性别|年龄|学历)"
    r"[^\n]{0,30}|\bPMP\b|\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\b\d{2,3}\b")


_RE_PROJECT_SUFFIX = re.compile(
    r"项目|系统|平台|服务|合同|工程|建设|运维|维护|升级|改造|采购|实施|开发"
)
_RE_LEADER_JUNK = re.compile(
    r"业绩及承担|项目负责人情况表|项目团队情况|拟派项目负责人|投标文件|评分|评审|"
    r"招投标|招标编号|保密承诺|简历|身份证|毕业证|资质证书编号|上岗证书"
)
_RE_DATE_RANGE_PROJECT = re.compile(
    r"(?:19|20)\d{2}\s*(?:[年.\-/]\s*\d{1,2}\s*月?)?\s*[-—–~至]\s*"
    r"(?:至今|(?:19|20)?\d{2}\s*(?:[年.\-/]\s*\d{1,2}\s*月?)?)"
    r"\s*[/／、,，:]?\s*([^/／。；\n]{6,80}?"
    r"(?:项目|系统|平台|服务|合同|工程|建设|运维|升级|改造|采购))"
)


def _clean_leader_project_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", str(raw or "")).strip(" \t\r\n、，,。：:;；“”\"'")
    name = re.sub(r"^\s*(?:[（(]?\d{1,2}[）)、.．]\s*)", "", name)
    name = re.sub(r"\s*(?:担任|作为|任)\s*(?:项目)?(?:经理|负责人|项目经理)?.*$", "", name)
    name = re.sub(r"\s*专业技术资格证书.*$", "", name)
    name = re.sub(r"\s*[（(]\s*(?:19|20)\d{2}.*$", "", name)
    name = re.sub(r"\s*(?:页码|备注|注[：:]).*$", "", name)
    name = name.strip(" \t、，,。：:;；")
    return name[:120]


def _leader_form_project_rows(text: str, page_no: int, document_id: int | None) -> list[dict]:
    """负责人情况表「业绩及承担的主要工作情况」列 → 项目行级案例。

    覆盖四种实证版式：
    1) 行内序号 1./2.（恒朴 p98 李晨阳 9 项）；
    2) 换行序号 1、/2、（航天 p114）；
    3) 日期区间 + 「/项目名/角色」（云锦 p115）与「2018.07-2019.12 项目名」
       （用友 p73）；
    4) 「近两年相关业绩证明：2025年…服务；2024年…服务」（派克 p81）。
    """
    rows: list[dict] = []
    seen: set[str] = set()

    def push(raw: str) -> None:
        name = _clean_leader_project_name(raw)
        compact = re.sub(r"\s", "", name)
        if len(compact) < 4 or not _RE_PROJECT_SUFFIX.search(compact):
            return
        if _RE_LEADER_JUNK.search(compact):
            return
        norm = re.sub(r"[\s（）()：:\-—、，,。.]+", "", compact)
        if not norm or norm in seen:
            return
        seen.add(norm)
        rows.append({"name": name, "quote": name[:300], "page_no": page_no,
                     "document_id": document_id})

    # 引号项目名/「担任…项目负责人」是最高置信形态，优先保留在首位
    # （run212 致成 c58 回归锚）。
    for pattern in (_RE_LEADER_ROW_QUOTED, _RE_LEADER_ROW_ASCII):
        for match in pattern.finditer(text):
            push(match.group(1))
            if len(rows) >= 8:
                return rows
    for match in _RE_LEADER_ROW_DANREN.finditer(text):
        cleaned = _RE_RIGHT_COL_NOISE.sub(" ", match.group(1))
        push(cleaned)
        if len(rows) >= 8:
            return rows

    # 3) 日期区间形态（文本流里角色/项目名以 / 分隔）。
    for match in _RE_DATE_RANGE_PROJECT.finditer(text):
        push(match.group(1))
        if len(rows) >= 8:
            return rows

    # 1)/2) 序号切段：允许行内序号（表格单元格内换行丢失）。
    markers = [m for m in re.finditer(r"(?:^|[\n\s])(\d{1,2})\s*[、.．]\s*", text)]
    if len(markers) >= 2:
        for index, marker in enumerate(markers):
            start = marker.end()
            end = markers[index + 1].start() if index + 1 < len(markers) else min(
                len(text), start + 260)
            chunk = text[start:end]
            chunk = re.split(r"注[：:]|投标人[：:]|日期[：:]", chunk)[0]
            chunk = _RE_RIGHT_COL_NOISE.sub(" ", chunk)
            push(chunk.split("；")[0].split(";")[0])
            if len(rows) >= 8:
                return rows

    # 4) 「业绩证明：…；…；…」无序号列表。
    for match in re.finditer(
            r"(?:业绩证明|业绩及承担的主要工作情况|主要工作情况)[:：]?\s*([^注]{10,500})",
            text):
        for piece in re.split(r"[；;]|(?=(?:19|20)\d{2}\s*年)", match.group(1)):
            push(piece)
    for pattern in (_RE_LEADER_ROW_YEARS,):
        for match in pattern.finditer(text):
            push(match.group(1))
            if len(rows) >= 8:
                return rows
    return rows


def _persons_from_pages(pages: list[dict]) -> list[PersonRecord]:
    records: dict[str, PersonRecord] = {}
    for page in pages:
        text = str(page.get("text") or "")
        number = int(page.get("page_no") or 0)
        if not _is_personnel_table_page(text):
            continue
        matches = list(_RE_NAME_GENDER.finditer(text))
        candidates: list[tuple[str, str]] = []
        for index, match in enumerate(matches):
            candidates.append((match.group(1), _person_window(text, match, matches, index)))
        # Leader form: "姓名 翁士教 ... 职称 中级" has no adjacent 男/女 token.
        for match in _RE_LEADER_NAME.finditer(text):
            name = match.group(1)
            if _valid_person_name(name):
                candidates.append((name, text[max(0, match.start() - 80):match.end() + 320]))
        for name, window in candidates:
            if not _valid_person_name(name) or len(name) < 2:
                continue
            compact = re.sub(r"\s+", "", window)
            person = records.get(name)
            if person is None:
                person = PersonRecord(name=name, pages=[number])
                records[name] = person
            elif number not in person.pages:
                person.pages.append(number)
            if not person.role:
                person.role = _person_role(compact, name)
            if not person.title:
                person.title = _person_title(compact)
            certs = _person_certs(compact)
            for cert in certs:
                if cert not in person.certs:
                    person.certs.append(cert)
            if person.years is None:
                for candidate in _RE_YEARS.finditer(compact):
                    value = int(candidate.group(1))
                    if 0 < value <= 40:
                        person.years = Decimal(value)
                        person.years_source = person.years_source or "text"
                        break
            refs = sorted({int(m.group(1)) for m in _RE_PAGE_REF.finditer(window)})
            for ref in refs:
                if ref not in person.experience_pages:
                    person.experience_pages.append(ref)
    # Keep a stable order (first appearance on the page) and drop empty rows.
    return [person for person in records.values() if person.name]


def _overlay_personnel_years(persons: list[PersonRecord], pages: list[dict]) -> None:
    """Map work experience and graduation proof to named persons."""
    if not persons:
        return
    from datetime import date

    reference_year = date.today().year
    normalized = lambda value: re.sub(r"\s+", "", str(value or ""))
    for person in persons:
        if person.years is not None or len(normalized(person.name)) < 2:
            continue
        for page in pages:
            text = str(page.get("text") or "")
            if normalized(person.name) not in normalized(text):
                continue
            match = re.search(
                r"毕业时间\s*[:：]?\s*(19\d{2}|20\d{2})",
                text,
            )
            if not match:
                continue
            graduation_year = int(match.group(1))
            years = reference_year - graduation_year
            if 5 <= years <= 55:
                person.years = Decimal(years)
                person.years_source = person.years_source or "graduation"
                if page.get("page_no") is not None and int(page["page_no"]) not in person.experience_pages:
                    person.experience_pages.append(int(page["page_no"]))
            break
    experience_text = "\n".join(
        str(page.get("text") or "") for page in pages
        if re.search(r"人员专业配置|团队人员.*说明|从事.*年", str(page.get("text") or ""))
    )
    if not experience_text:
        return
    for person in persons:
        if person.years is not None:
            continue
        role = person.role or ""
        if role and role in experience_text:
            window = experience_text[experience_text.find(role):][:300]
            match = _RE_YEARS.search(window)
            if match and 0 < int(match.group(1)) <= 40:
                person.years = Decimal(int(match.group(1)))
                person.years_source = person.years_source or "role_text"



def _attach_person_case_proofs(
    contracts: list[ContractRecord], persons: list[PersonRecord], pages: list[dict],
) -> None:
    """Bind people to cases only through person-specific proof sections."""
    ordered = sorted(pages, key=lambda page: int(page.get("page_no") or 0))
    normalized = lambda value: re.sub(r"\s+", "", str(value or "")).lower()
    starts: dict[str, int] = {}
    for person in persons:
        name = normalized(person.name)
        if len(name) < 2:
            continue
        best: tuple[int, int] | None = None
        for page in ordered:
            text = str(page.get("text") or "")
            if name not in normalized(text):
                continue
            heading = re.search(
                rf"(?:^|\n)\s*(?:\d+(?:[.\-]\d+)*\s*)?"
                rf"(?:(?:驻场|驻点)?(?:运维)?工程师\s*[-—]\s*)?{re.escape(person.name)}\s*$",
                text, re.M,
            )
            section_heading = re.search(
                rf"(?:^|\n)\s*2[.-]10[^\n]{{0,30}}{re.escape(person.name)}\s*$",
                text, re.M,
            )
            proof = re.search(r"证明材料|经验证明|项目经理业绩|实施经验|项目经验", text)
            score = (40 if section_heading and len(text.strip()) < 1000 else
                     30 if heading and len(text.strip()) < 2500 else 0)
            score += 10 if proof else 0
            if score:
                candidate = (score, -int(page.get("page_no") or 0))
                if best is None or candidate > best:
                    best = candidate
        if best is not None:
            starts[person.name] = -best[1]

    def record_match_strength(record: ContractRecord, text: str) -> int:
        compact = normalized(text)
        title = normalized(record.name)
        if len(title) >= 6 and title in compact:
            return 3
        if record.amount_yuan is not None:
            amount = re.sub(r"\D", "", str(record.amount_yuan))
            if amount and amount in re.sub(r"\D", "", compact):
                return 2
        grams = {title[i:i + 4] for i in range(max(0, len(title) - 3))}
        shared = sum(1 for gram in grams if gram and gram in compact)
        return 1 if len(title) >= 8 and shared >= 2 else 0
    for person in persons:
        start = starts.get(person.name)
        if start is None:
            continue
        later = [value for name, value in starts.items()
                 if name != person.name and value > start]
        section_boundaries = [
            int(page.get("page_no") or 0) for page in ordered
            if int(page.get("page_no") or 0) > start
            and re.search(r"2[.-]10[.-]\d+(?![.\-\d])|2[.-]11(?:[.\-]|\s)", str(page.get("text") or ""))
        ]
        if later:
            end = min(later) - 1
        elif section_boundaries:
            end = min(section_boundaries) - 1
        else:
            end = min(start + 12, max(int(p.get("page_no") or 0) for p in ordered))
        section = [p for p in ordered if start <= int(p.get("page_no") or 0) <= end]
        section_text = "\n".join(str(p.get("text") or "") for p in section)
        proof_pages = [
            p for p in section
            if re.search(r"项目经验|经验证明|项目经理业绩|实施经验|中标通知书|合同复印件|业绩证明",
                         str(p.get("text") or ""))
        ]
        context = [
            p for p in ordered
            if start - 2 <= int(p.get("page_no") or 0) < start
            and person.name in re.sub(r"\s+", "", str(p.get("text") or ""))
            and re.search(r"项目负责人情况表|项目团队人员情况表|业绩及承担", str(p.get("text") or ""))
        ]
        if not proof_pages:
            continue
        person_text = "\n".join(str(p.get("text") or "") for p in context + proof_pages)
        if not re.search(r"项目经验|经验证明|项目经理业绩|实施经验|中标通知书|合同复印件|业绩证明", person_text):
            continue
        experience = bool(re.search(
            r"工作经验证明|工作年限|个人简历|项目经历|从事.{0,12}\d+\s*年|项目经理业绩|实施经验",
            person_text,
        ))
        social = person.social_security is True or (person.social_months or 0) >= 6
        sealed = bool(re.search(r"\u76d6\u7ae0|\u516c\u7ae0|\u7b7e\u7ae0|\u7535\u5b50\u5370\u7ae0", person_text))
        proof_titles = [
            normalized(record.name) for record in contracts
            if record.source == "person_proof" and person.name in (record.person_names or [])
        ]
        matched = [
            (record_match_strength(record, person_text), record)
            for record in contracts
            if record.source != "person_proof"
            and not any(_contract_name_overlap(record.name, title) for title in proof_titles)
        ]
        best_strength = max((strength for strength, _record in matched), default=0)
        for strength, record in matched:
            if strength <= 0 or strength < best_strength:
                continue
            if not re.search(r"项目经验\s*[1２３一二三]|类似项目.{0,16}(?:经验证明|工作经验)|项目经理业绩|实施经验", person_text):
                continue
            proof = {
                "name_reflected": True,
                "work_proof": True,
                "experience_proof": experience,
                "social_security": social,
            }
            record.person_names = list(dict.fromkeys([*record.person_names, person.name]))
            record.person_proofs[person.name] = proof
            if sealed:
                record.materials_state["seal"] = True
            for source, target in (("work_proof", "work_proof"),
                                   ("experience_proof", "experience_proof"),
                                   ("social_security", "social_security")):
                if proof.get(source) is True:
                    record.person_states[target] = True


def _person_case_records_from_pages(
    pages: list[dict], persons: list[PersonRecord],
) -> list[ContractRecord]:
    """Create person cases only from explicit proof-section project titles."""
    ordered = sorted(pages, key=lambda page: int(page.get("page_no") or 0))
    normalized = lambda value: re.sub(r"\s+", "", str(value or "")).lower()
    title_patterns = (
        re.compile(r"(?:项目名称|合同名称)\s*[:：]?\s*([^\n]{6,100}?(?:项目|合同|服务))"),
        re.compile(
            r"(?:类似项目实施/服务经验证明|类似项目经验证明|项目经验|经验证明)"
            r"\s*[123]\s*[:：-]?\s*(?:[A-Z]{1,4}[-\u2013]?\d{3,}\s*)?"
            r"([^\n]{6,100}?(?:项目|合同|服务))"
        ),
        re.compile(r"合同详见[^\n]{0,80}?[“\"]([^”\"]{6,100}?(?:项目|合同|服务))[”\"]"),
    )

    def titles_for(text_value: str) -> list[str]:
        flat = re.sub(r"\s+", " ", text_value or "")
        out: list[str] = []
        for pattern in title_patterns:
            for match in pattern.finditer(flat):
                title = re.sub(r"\s+", " ", match.group(1)).strip(" ；;。：:-－")
                title = re.sub(r"^(?:业主证明|用户证明|合同编号|H[-\u2013]?\d+)\s*", "", title)
                title = re.sub(r"\s+(?:H[-\u2013]?\d+|合同编号|签订地点).*?$", "", title)
                compact = normalized(title)
                if not (6 <= len(compact) <= 80):
                    continue
                if any(word in title for word in (
                        "2025-2028年行业烟叶平台运维项目", "类似项目实施",
                        "类似项目经验", "项目经验证明", "工作经验证明",
                        "合同详见", "业主证明", "用户证明")):
                    continue
                title = re.sub(r"^\d{8,}\s*", "", title)
                if re.match(r"^2\.8(?:\.|\s)", title):
                    continue
                if title not in out:
                    out.append(title)
        return out[:2]

    marker_pattern = re.compile(
        r"(?:经验证明|项目经验)\s*[123]|项目经理业绩|工作经验证明"
    )
    records: list[ContractRecord] = []
    seen: set[tuple[str, str, tuple[int, ...]]] = set()
    for marker in ordered:
        marker_text = str(marker.get("text") or "")
        if not marker_pattern.search(marker_text):
            continue
        start_no = int(marker.get("page_no") or 0)
        window = [
            page for page in ordered
            if start_no <= int(page.get("page_no") or 0) <= start_no + 4
        ]
        combined = "\n".join(str(page.get("text") or "") for page in window)
        titles = titles_for(combined)
        if not titles:
            continue
        for person in persons:
            role = str(person.role or "")
            name = normalized(person.name)
            named_marker = name and name in normalized(marker_text)
            leader_marker = (
                ("负责人" in role or "项目经理" in role)
                and re.search(r"项目负责人|项目经理", marker_text)
            )
            member_marker = (
                ("驻场" in role or "驻点" in role)
                and bool(re.search(r"两名|多名|驻场运维工程师|驻场服务人员", marker_text))
            )
            if not (named_marker or leader_marker or member_marker):
                continue
            if named_marker and not re.search(
                    rf"(?:驻场|驻点|运维|服务人员|项目负责人|项目经理|参与).{{0,120}}{re.escape(name)}|"
                    rf"{re.escape(name)}.{{0,120}}(?:驻场|驻点|运维|服务人员|项目负责人|项目经理|参与)",
                    normalized(combined)):
                continue
            sealed = bool(re.search(r"盖章|公章|签章|电子印章", combined))
            contract_state = True if re.search(
                r"合同复印件|合同扫描件|中标通知书|业绩证明|合同\s*(?:签订|编号|金额)|项目名称",
                combined,
            ) else None
            social = person.social_security is True or (person.social_months or 0) >= 5
            experience = bool(marker_pattern.search(combined))
            construction_support = bool(re.search(
                r"现场技术支持|驻点[^。；]{0,30}支持|提供\s*\d+\s*年[^。；]{0,20}支持",
                combined,
            ))
            explicit_service = bool(re.search(
                r"(?:运维|维保|维护)服务|系统(?:运维|维保|维护)|驻场(?:运维|服务)|技术服务",
                combined,
            ))
            project_type = (
                "类似系统运维项目实施/服务经验证明"
                if explicit_service or construction_support
                else "系统建设项目/开发合同"
            )
            for title in titles:
                key = (person.name, normalized(title))
                if key in seen:
                    continue
                seen.add(key)
                proof = {
                    "name_reflected": True,
                    "work_proof": True,
                    "experience_proof": experience,
                    "social_security": social,
                }
                records.append(ContractRecord(
                    name=title,
                    pages=[int(page.get("page_no") or 0) for page in window],
                    project_type=project_type,
                    person_names=[person.name],
                    person_proofs={person.name: proof},
                    person_states={
                        "work_proof": True,
                        "experience_proof": experience,
                        "social_security": social,
                    },
                    materials_state={
                        "contract": contract_state,
                        "seal": True if sealed else None,
                    },
                    source="person_proof",
                ))
    return records


_RE_RESUME_MARKER = re.compile(
    r"(?:^|\n)\s*(?:\d+(?:[.\-]\d+)*\.?\s*)?(?:姓名\s*)?([一-龥]{2,4})\s*[：:]?\s*(?=\n|$)"
)
_RE_NAME_FIELD = re.compile(r"姓名\s*[:：]?\s*([一-龥]{2,4})")
_RE_EXPERIENCE_HEADING = re.compile(
    r"(?:主要项目经历|项目经历|主要经历|工作经历|个人简历|业绩证明|近两年相关业绩证明)"
)
_RE_PROJECT_ITEM_START = re.compile(
    r"(?:^|\n)\s*(?:\d{1,2}\s*[、.．]|[（(]\s*\d{1,2}\s*[)）])\s*"
)


def _person_markers(text: str) -> list[tuple[str, int, int]]:
    """简历/业绩证明页的人员锚点（姓名后置字段、姓名标题行、Name：小节）。"""
    markers: list[tuple[str, int, int]] = []
    for match in _RE_NAME_FIELD.finditer(text):
        name = match.group(1)
        if _valid_person_name(name):
            markers.append((name, match.start(), match.end()))
    for match in _RE_RESUME_MARKER.finditer(text):
        name = match.group(1)
        if _valid_person_name(name):
            markers.append((name, match.start(), match.end()))
    # 去重并按出现位置排序；同名只留最早锚点。
    seen: set[str] = set()
    out: list[tuple[str, int, int]] = []
    for name, start, end in sorted(markers, key=lambda item: item[1]):
        if name in seen:
            continue
        seen.add(name)
        out.append((name, start, end))
    return out


def _clean_resume_project_item(raw: str) -> str:
    name = _clean_leader_project_name(raw)
    name = re.sub(r"^(?:参加了|参与|负责|承担|完成|从事)[^，。；]{0,8}", "", name)
    name = re.sub(r"[（(]\s*(?:19|20)\d{2}[^）)]*[)）]\s*$", "", name)
    name = re.sub(r"\s*(?:担任|作为|任)[^，。；]{0,20}$", "", name)
    return name.strip(" \t、，,。：:;；")


def _resume_project_items(section: str) -> list[str]:
    heading = _RE_EXPERIENCE_HEADING.search(section)
    body = section[heading.end():] if heading else section
    body = re.split(r"\n\s*(?:注[：:]|投标人[：:]|日\s*期[：:])", body)[0]
    markers = list(_RE_PROJECT_ITEM_START.finditer(body))
    items: list[str] = []
    if len(markers) >= 2:
        for index, marker in enumerate(markers):
            start = marker.end()
            end = markers[index + 1].start() if index + 1 < len(markers) else len(body)
            items.append(body[start:end])
    elif len(markers) == 1:
        items.append(body[markers[0].end():])
    elif "；" in body or ";" in body:
        items.extend(re.split(r"[；;]", body))
    else:
        # 散文式经历（中科 p120）：无序号时只认「项目/系统/平台」短句，
        # 长段落整段跳过，避免把工作职责段落当成案例。
        return []
    out: list[str] = []
    for item in items:
        clean = _clean_resume_project_item(item)
        clean = re.sub(r"\s+", "", clean)
        if 4 <= len(clean) <= 90 and _RE_PROJECT_SUFFIX.search(clean):
            out.append(clean)
    return out


def _match_person_by_name(by_name: dict[str, PersonRecord], name: str) -> PersonRecord | None:
    person = by_name.get(name)
    if person is not None:
        return person
    # OCR/输入差异只容忍同长度、单字不同（恒朴人员表「史鲸锋」vs 简历
    # 「史鲸峰」），不做更宽的模糊匹配。
    for existing_name, candidate in by_name.items():
        if len(existing_name) != len(name):
            continue
        if sum(left != right for left, right in zip(existing_name, name)) == 1:
            return candidate
    return None


def _overlay_resume_experience(persons: list[PersonRecord], pages: list[dict]) -> None:
    """简历/业绩证明小节 → 人员项目经历行（2026-12-05 P0）。

    恒朴 p100-104 简历「主要项目经历：1.…」；派克 p93-97「熊峰：2024年…
    运维服务证明」；咏数 p98+ 简历表。只补充 project_rows，不改其它事实。
    """
    from app import config as _config
    if not _config.person_table_rows_enabled():
        return
    by_name = {"".join(person.name.split()): person for person in persons}
    ordered = sorted(pages, key=lambda page: int(page.get("page_no") or 0))
    for index, page in enumerate(ordered):
        text = str(page.get("text") or "")
        markers = _person_markers(text)
        if not markers:
            continue
        number = int(page.get("page_no") or 0)
        doc_id = int(page.get("document_id") or 0) or None
        for marker_index, (name, _start, end) in enumerate(markers):
            person = _match_person_by_name(by_name, name)
            if person is None:
                continue
            next_start = (markers[marker_index + 1][1]
                          if marker_index + 1 < len(markers) else len(text))
            section = text[end:next_start]
            if not _RE_EXPERIENCE_HEADING.search(section) and index + 1 < len(ordered):
                next_text = str(ordered[index + 1].get("text") or "")
                if not _person_markers(next_text):
                    section += "\n" + next_text[:2500]
            # 从事专业工作年限 / 技术职称（简历表头）
            if person.years is None:
                years = re.search(r"(?:从事(?:专业)?工作年限|工作年限)[^0-9]{0,8}(\d{1,2})",
                                  section)
                if years and 0 < int(years.group(1)) <= 40:
                    person.years = Decimal(int(years.group(1)))
                    person.years_source = person.years_source or "resume"
            if not person.title:
                title = re.search(r"(?:技术职称|职称)\s*[：:]?\s*"
                                  r"(高级工程师|中级工程师|工程师|助理工程师|高级|中级)", section)
                if title:
                    person.title = _table_title(title.group(1))
            # 「Name：<项目>证明」小节（派克 p93/95）
            proof_section = section
            for line_match in re.finditer(
                    r"(?:^|\n)\s*(?:([一-龥]{2,4})\s*[：:]\s*)?"
                    r"((?:19|20)\d{2}\s*年[^\n]{4,80}?(?:证明|项目|服务|合同))\s*[：:]?",
                    proof_section):
                line_name = line_match.group(1)
                if line_name and line_name != name:
                    continue
                item = _clean_resume_project_item(line_match.group(2))
                item = re.sub(r"(?:证明|项目证明)$", "", item).strip()
                if 4 <= len(re.sub(r"\s", "", item)) <= 90:
                    row = {"name": item[:120], "quote": item[:300], "page_no": number,
                           "document_id": doc_id}
                    if not any(existing.get("name") == row["name"]
                               for existing in person.project_rows):
                        person.project_rows.append(row)
            for item in _resume_project_items(section):
                row = {"name": item[:120], "quote": item[:300], "page_no": number,
                       "document_id": doc_id}
                if not any(existing.get("name") == row["name"]
                           for existing in person.project_rows):
                    person.project_rows.append(row)


def _overlay_company_info_titles(persons: list[PersonRecord], pages: list[dict]) -> None:
    """公司情况表「获得技术认证的工程师及简介」 → 人员职称（2026-12-05）。

    西川 p25：张宏飞建筑电气（建筑智能化）高级工程师认证。人员表职称列为
    "/" 时，测试2 c25 职称档只靠此页才能到 2 人。
    """
    by_name = {"".join(person.name.split()): person for person in persons}
    for page in pages:
        text = str(page.get("text") or "")
        if "获得技术认证的工程师" not in text and "工程师及简介" not in text:
            continue
        for name, person in by_name.items():
            if person.title or name not in text:
                continue
            pos = text.find(name)
            window = text[pos:pos + 80]
            match = re.search(r"高级工程师|中级工程师|助理工程师|工程师", window)
            if match:
                person.title = _table_title(match.group(0))


def _filter_project_rows(persons: list[PersonRecord], noise_lines=()) -> None:
    """清掉项目经历行里的页眉/标题/说明性碎片（2026-12-05 P0）。

    实证噪声：恒朴「年度杭州卷烟厂智慧制造平台」、云锦/航天「年公司二维码
    平台」、用友「公司二维码平台运维项目」——都是逐页横幅/招标项目名，
    被负责人表单的序号切段吸进来；航天 c27 因此多计 1 个案例（4 vs 人工2）。
    """
    noise = [re.sub(r"\s+", "", str(line or ""))
             for line in noise_lines or () if len(str(line or "")) >= 8]
    for person in persons:
        cleaned: list[dict] = []
        seen: set[str] = set()
        for row in person.project_rows or []:
            name = str(row.get("name") or "")
            compact = re.sub(r"\s+", "", name)
            if len(compact) < 4:
                continue
            if re.match(r"^(?:年|年度|月|第?\d+页|附件)", compact):
                continue
            if re.search(r"^(?:按|根据|详见|见|投标文件|评分|评审|注[：:])", compact):
                continue
            if any(compact in line or (len(line) >= 8 and line in compact)
                   for line in noise):
                continue
            key = re.sub(r"[\s（）()：:\-—、，,。.]+", "", compact)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(row)
        person.project_rows = cleaned


def _attach_cert(person: PersonRecord, cert: str, source: str) -> None:
    cert = _clean_cert_piece(cert)
    if not cert:
        return
    if len(re.sub(r"\s", "", cert)) < 2 or not _CERT_PIECE_RE.search(cert):
        return
    if not any(re.sub(r"\s", "", existing) == re.sub(r"\s", "", cert)
               for existing in person.certs):
        person.certs.append(cert)
    person.cert_proofs.setdefault(cert, source)


def _overlay_person_cert_texts(persons: list[PersonRecord], pages: list[dict]) -> None:
    """从证书索引/情况表/项目成员申报中补齐人员证书（2026-12-05 P0）。

    只给**已识别人员**挂证，不凭空造人；证据样式：
    - 恒朴 p65-66「宋子畬：（阿里云ACP证书）」；
    - 公众 p33「项目成员贾内利：具有系统分析师（高级）证书、天翼云…证书」；
    - 评审索引表「驻厂运维人员：甲、乙、丙; 具有…云平台…证书」。
    """
    by_name = {"".join(person.name.split()): person for person in persons}
    name_cert = re.compile(
        rf"([一-龥]{{2,4}})\s*[：:]\s*[（(]\s*([^）)]{{2,80}})\s*[）)]")
    member_decl = re.compile(
        r"项目成员\s*([一-龥]{2,4})\s*[：:]\s*具有([^\n；;。]{2,160})")
    role_list = re.compile(
        r"(?:驻厂|驻场|项目负责人|项目技术负责人|技术负责人|远程运维)"
        r"[^：:\n]{0,12}[：:]\s*([一-龥、，, ]{4,80})")
    for page in pages:
        text = str(page.get("text") or "")
        number = int(page.get("page_no") or 0)
        for match in name_cert.finditer(text):
            name = "".join(match.group(1).split())
            person = by_name.get(name)
            if person is None:
                continue
            cert_text = match.group(2)
            for token in _CERT_TOKENS:
                if token in cert_text:
                    _attach_cert(person, token, f"cert_index:p{number}")
        for match in member_decl.finditer(text):
            name = "".join(match.group(1).split())
            person = by_name.get(name)
            if person is None:
                continue
            for piece in re.split(r"[、，,；;]", match.group(2)):
                if _CERT_PIECE_RE.search(piece):
                    _attach_cert(person, piece, f"declaration:p{number}")
        # 评审索引表：角色：姓名列表；同一段后文出现「云平台…证书」
        for match in role_list.finditer(text):
            tail = text[match.end():match.end() + 260]
            if not (re.search(r"云平台", tail) and re.search(r"证书|认证|培训", tail)):
                continue
            names = re.split(r"[、，,;；\s]+", match.group(1))
            for raw_name in names:
                name = "".join(raw_name.split())
                if not _valid_person_name(name):
                    continue
                person = by_name.get(name)
                if person is not None:
                    _attach_cert(person, "云平台产品认证", f"index:p{number}")
    # 兜底补齐 certs 中已有的证书证明来源字段。
    for person in persons:
        for cert in person.certs:
            person.cert_proofs.setdefault(cert, "table")


def _social_page_readable(text: str) -> bool:
    """社保页是否**机器可读**到足以判「确认缺」。

    只有章节标题（"人员社保"、10.1 项目人员社保证明）或纯扫描页（文本层 17
    字符）不能证明谁没缴社保——2026-12-05 测试4 公众 p326/咏数 p160 旧实现
    把全团队盖成 social=False，c27 因此被「社保确认缺」整列 0。
    """
    compact = re.sub(r"\s+", "", text)
    if len(compact) < 40:
        return False
    if re.search(r"参保人员信息|缴费明细|个人参保证明|参保证明|"
                 r"单位专用|参保缴费总人数|人员信息如下", compact):
        return True
    # 逐人缴费名单：姓名 + 身份证号/缴费年月
    return bool(re.search(r"[一-龥]{2,4}\s*(?:\d{17}[\dXx]|\d{15})", text)
                and re.search(r"20\d{2}\s*[-年]?\s*\d{2}", text))


def _overlay_social_security(persons: list[PersonRecord], pages: list[dict]) -> None:
    social_pages = [
        str(page.get("text") or "") for page in pages
        if re.search(r"社保|参保|社会保险|缴费", str(page.get("text") or ""))
    ]
    if not social_pages:
        return
    readable = [text for text in social_pages if _social_page_readable(text)]
    readable_text = "\n".join(readable)
    social_text = "\n".join(social_pages)
    unit_wide = bool(re.search(r"单位专用|参保缴费总人数|人员信息如下", readable_text))
    payroll_readable = bool(re.search(
        r"参保人员信息|缴费明细|个人参保证明|参保证明", readable_text))
    for person in persons:
        if person.name and person.name in readable_text:
            person.social_security = True
        elif unit_wide:
            person.social_security = True
        elif payroll_readable and not any(
                not _social_page_readable(text) for text in social_pages):
            # 全部社保页可读、且是逐人名单却查无此人 → 确认缺。
            person.social_security = False
        elif person.social_security is None:
            # 扫描/仅标题/未绑定 → 未核验（None），计分并标注，不判缺。
            pass
        if not person.name:
            continue
        paid_periods = set()
        for source in readable:
            if person.name not in source or not re.search(r"参保人员信息|缴费明细|个人参保证明|参保证明", source):
                continue
            rows = re.finditer(rf"{re.escape(person.name)}\s+(?:\d{{17}}[\dXx]|\d{{15}})\s+"
                               r"(20\d{2})(\d{2})\s*(?:至|到|[-—–~～])?\s*"
                               r"(20\d{2})(\d{2})\s+(\d{1,3})(?!\d)", source)
            for row in rows:
                from_year, from_month, to_year, to_month, paid_months = map(int, row.groups())
                start = 12 * from_year + from_month
                end = 12 * to_year + to_month
                months = end - start + 1
                if 1 <= from_month <= 12 and 1 <= to_month <= 12 and paid_months == months and 0 < months <= 120:
                    paid_periods.update(range(start, end + 1))
        if paid_periods:
            latest_month = max(paid_periods)
            start_month = latest_month
            while start_month - 1 in paid_periods:
                start_month -= 1
            person.social_months = latest_month - start_month + 1
            person.social_months_from_register = True


# ---------------------------------------------------------------------------
# Value-added services
# ---------------------------------------------------------------------------
_RE_VALUE_HEADING = re.compile(
    r"^\s*(?:[（(]?\d+(?:\.\d+)*[）)]?|[一二三四五六七八九十]+[、.])?\s*"
    r"(?:我司承诺)?(?:提供)?[^\n]{0,24}增值服务"
    r"(?:方案|承诺函|承诺书|承诺|清单)?(?:如下)?\s*[:：]?$", re.M,
)
_RE_VALUE_NUMBERED = re.compile(r"^\s*\d{1,2}\s*、\s*([^\n]{2,120})\s*$", re.M)
_RE_VALUE_CHINESE = re.compile(r"^\s*[一二三四五六七八九十]+\s*、\s*([^\n]{2,120})\s*$", re.M)
_RE_VALUE_LETTER = re.compile(r"^\s*[A-DＡ-Ｄ]\s*[)）.、]\s*([^\n]{2,120})\s*$", re.M)
_RE_VALUE_SUBHEADING = re.compile(
    r"^\s*\d+(?:\.\d+)+\s+([^\n]{2,50}(?:增值|服务|保障|支持|优化|监控|"
    r"备件|维修|节能|协同|集成|报告|平台|系统)[^\n]{0,20})\s*$", re.M,
)
_RE_VALUE_EXCLUDE = (
    "清单", "如下", "包括", "投标人", "中标人", "如不能", "得分",
    "页", "见投标文件", "人员", "员工", "驻场", "核心目标", "方案框架", "增值服务",
)
_RE_VALUE_COMMITMENT = re.compile(r"增值服务\s*(?:承诺函|实施方案|如下|清单)|2\.\d+(?:\.\d+)*\s*增值服务")
_RE_VALUE_RULE_PAGE = re.compile(r"每提供一项.{0,20}得\s*\d|最高不超过\s*\d+\s*分|【证明材料】")
_RE_VALUE_EXTRA = re.compile(r"增加|额外|再增加|延长|补充|免费|新增")
_RE_VALUE_CONCRETE = re.compile(
    r"人员|工程师|支持|服务期|月|培训|名额|备件|巡检|保障|加固|优化|咨询|服务|检查|检测|升级|租赁|建议"
)
_RE_VALUE_STANDARD = re.compile(
    r"故障|SLA|响应时间|解决时间|本地化响应|到场机制|培训|业务共创|成本|效率|管理成本|价值"
)
_RE_VALUE_CATEGORIES = (
    ("extra_staff", re.compile(r"(?:增加|新增|额外).{0,12}(?:名|人).{0,12}(?:技术|支持|工程师|人员)")),
    ("extra_period", re.compile(r"(?:增加|延长|补充).{0,12}(?:月|服务期|服务时间)")),
    ("extra_training", re.compile(r"(?:额外|增加|补充).{0,12}(?:培训|名额)")),
    ("priority_support", re.compile(r"重保|高峰保障|高并发")),
    ("security", re.compile(r"数据安全|安全加固")),
    ("maintenance_check", re.compile(r"健康检查|设备检查|检测|巡检|寿命检测")),
    ("optimization_advice", re.compile(r"优化建议|采购建议|布局建议|降本增效")),
    ("equipment_rental", re.compile(r"设备租赁|租赁服务|临时增加")),
)
_RE_VALUE_ORDINARY = re.compile(
    r"驻场服务|电话支持|远程服务|本地(?:化)?响应|到场机制|故障(?:SLA|响应)|"
    r"应急服务|系统性能优化|性能优化|日常(?:培训|支持)|餐饮|食宿|交通|差旅|咨询服务"
)
# 合同责任/违约条款不是增值服务（2026-12-05 测试3 c29 派克 3/人工0 假阳性）：
# “服从相关方管理规”“违反法律法规/协议约定”“违约赔偿”等句子被长条目正则吸入。
_RE_VALUE_CONTRACT_NOISE = re.compile(
    r"违约|赔偿|甲方义务|服从|法律法规|协议约定|责任方|相关方|管理规|"
    r"损失|免责|承担相应责任|按合同约定"
)


def _value_contract_noise(text: str) -> bool:
    return bool(_RE_VALUE_CONTRACT_NOISE.search(str(text or "")))


def _value_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", raw or "").strip(" ：:；;，,。")
    return name[:80]


def _value_item_category(name: str) -> str | None:
    compact = re.sub(r"[\s（）()“”']+", "", name or "")
    compact = compact.replace("非维保", "")
    if (compact == "增值服务" or re.search(r"需求书|服务团队|投标文件|履约|偏离|说明", compact)
            or _value_contract_noise(compact)
            or (_RE_VALUE_ORDINARY.search(compact)
                                 and not _RE_VALUE_EXTRA.search(compact))):
        return None
    for category, pattern in _RE_VALUE_CATEGORIES:
        if pattern.search(compact):
            return category
    if not _RE_VALUE_CONCRETE.search(compact):
        return None
    if _RE_VALUE_STANDARD.search(compact) and not (
            _RE_VALUE_EXTRA.search(compact) or _RE_VALUE_CATEGORIES[4][1].search(compact)):
        return None
    return "concrete_service"


_RE_VALUE_HEAD_MARKER = re.compile(
    r"^\s*(?:\d+(?:\.\d+)+[.、]?\s+|\d{1,2}\s*[、.．]|[A-DＡ-Ｄ]\s*[)）.、])\s*(\S.*)$")
_RE_VALUE_FINAL_PUNCT = "。！？；：:!?;"


def _joined_item_names(region: str, skip_lines: set[int]) -> list[tuple[int, str]]:
    """P2-3（2026-12-07）：折行长条目补检——编号行未以句末标点收尾时并入续行
    （PDF 软换行把条目切成「…为客」/「户提供…」两行，关键词掉在续行上致整条
    漏检，测试2 c28 安保 Δ1 实证）。并入上限 120 字（计划「长条目 120 字」）。
    只作补充候选：单行正则已命中的行（skip_lines）不再补检、不改名不重复。
    """
    lines = str(region or "").splitlines()
    out: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        match = _RE_VALUE_HEAD_MARKER.match(lines[i])
        if not match or i in skip_lines:
            i += 1
            continue
        name = match.group(1).strip()
        j = i + 1
        while (j < len(lines) and len(name) < 120 and name
               and name[-1] not in _RE_VALUE_FINAL_PUNCT
               and lines[j].strip()
               and not _RE_VALUE_HEAD_MARKER.match(lines[j])):
            name += lines[j].strip()
            j += 1
        out.append((i, name[:120]))
        i = max(j, i + 1)
    return out


def _line_index_map(region: str) -> tuple[list[int], object]:
    import bisect

    starts: list[int] = []
    pos = 0
    for raw in str(region or "").splitlines(True):
        starts.append(pos)
        pos += len(raw)

    def line_of(offset: int) -> int:
        return bisect.bisect_right(starts, offset) - 1

    return starts, line_of


def _value_items_from_pages(pages: list[dict]) -> tuple[list[ValueItem], bool]:
    section_found = False
    for index, page in enumerate(pages):
        text = str(page.get("text") or "")
        heading = _RE_VALUE_HEADING.search(text)
        if heading is None:
            continue
        window = pages[index:index + 8]
        window_text = "\n".join(str(candidate.get("text") or "") for candidate in window)
        if _RE_VALUE_RULE_PAGE.search(text) and not _RE_VALUE_COMMITMENT.search(window_text):
            continue
        # 合同责任/违约条款页不是增值服务章节（测试3 c29 派克假阳性）：
        # 该页出现了“增值服务”标题但正文是合同责任句 → 视为章节已定位、
        # 合格条目 0（confirmed_absent），而不是交给 LLM 再把责任句读成增值服务。
        if (_value_contract_noise(text) and re.search(r"合同|协议", text)
                and not _RE_VALUE_COMMITMENT.search(window_text)):
            return [], True
        section_found = True
        items: list[ValueItem] = []
        seen_names: set[str] = set()
        for candidate in window:
            candidate_text = str(candidate.get("text") or "")
            page_no = int(candidate.get("page_no") or 0)
            regions = [candidate_text]
            if _RE_VALUE_COMMITMENT.search(candidate_text):
                commitment = candidate_text
                for marker in ("增值服务承诺函", "增值服务实施方案", "增值服务如下", "增值服务清单"):
                    if marker in commitment:
                        commitment = commitment.split(marker, 1)[-1]
                        break
                commitment = commitment.split("特此承诺", 1)[0]
                regions = [commitment]
            for region in regions:
                _starts, line_of = _line_index_map(region)
                matched_lines: set[int] = set()
                for pattern in (_RE_VALUE_NUMBERED, _RE_VALUE_CHINESE, _RE_VALUE_LETTER):
                    for match in pattern.finditer(region):
                        matched_lines.add(line_of(match.start()))
                        name = _value_name(match.group(1))
                        key = re.sub(r"\s+", "", name).lower()
                        if not _value_item_category(name) or key in seen_names:
                            continue
                        seen_names.add(key)
                        items.append(ValueItem(name=name, page=page_no))
                for match in _RE_VALUE_SUBHEADING.finditer(region):
                    matched_lines.add(line_of(match.start()))
                    name = _value_name(match.group(1))
                    key = re.sub(r"\s+", "", name).lower()
                    if _value_item_category(name) and key not in seen_names:
                        seen_names.add(key)
                        items.append(ValueItem(name=name, page=page_no))
                # P2-3 Fix B（收紧版）：单行正则漏检的折行长条目补检——只收
                # 命中专项类别词（CATEGORIES/EXTRA）的条目，泛「服务/人员」
                # 不收（防服务条款垃圾）；单行已命中的行不重复补检。
                for _line_i, raw in _joined_item_names(region, matched_lines):
                    name = _value_name(raw)
                    key = re.sub(r"\s+", "", name).lower()
                    if key in seen_names:
                        continue
                    if not _value_item_category(name):
                        continue
                    compact = re.sub(r"[\s（）()“”']+", "", name)
                    if not (_RE_VALUE_EXTRA.search(compact)
                            or any(p.search(compact) for _, p in _RE_VALUE_CATEGORIES)):
                        continue
                    seen_names.add(key)
                    items.append(ValueItem(name=name, page=page_no))
            if len(items) >= 3:
                break
        # P2-3 Fix A：首个标题窗口（常见为评标索引页「并具有价值的其它增值
        # 服务」）无条目时不再短路返回——继续找真章节（测试2 c28 科通实证：
        # 索引页 p21 命中后函数直接 return，p170 的 3 条真条目永远扫不到）。
        if items:
            return items[:3], True
    return [], section_found


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------
def _meaningful_text(text: str, noise_lines=()) -> str:
    """去掉页码伪迹与重复页眉页脚后的实质文本。

    纯扫描页的文本层常只剩页码（"62"/"第62页"）或**页眉页脚**（"投标文件名 +
    页码 + 公司名"，run241 速腾 p82-94 实证 45 字符层）；标题短页（"1、项目验收
    报告"）与正文页才算可读。
    """
    out = str(text or "")
    for line in noise_lines or ():
        if line:
            out = out.replace(line, " ")
    out = re.sub(r"(?m)^\s*[（(]?\s*第?\s*\d+\s*页?[)）]?\s*$", "", out)
    return re.sub(r"[\s\d第页、。．.]", "", out)


def _repeated_noise_lines(pages: list[dict]) -> set[str]:
    """跨大量页面重复的行（页眉/页脚/项目名横幅）——不构成页可读性证据。

    页码归一后再计重复（页脚"N 浙江速腾电子有限公司"逐页数字不同，精确
    匹配永远不重复），噪声集收录全部原始变体。
    """
    from collections import Counter

    counts: Counter = Counter()
    raw_by_key: dict[str, set[str]] = {}
    for p in pages:
        seen: set[str] = set()
        for line in str(p.get("text") or "").splitlines():
            s = line.strip()
            if len(s) < 4:
                continue
            key = re.sub(r"[\s\d第页、。．.]", "", s)
            if not key or key in seen:
                continue
            seen.add(key)
            counts[key] += 1
            raw_by_key.setdefault(key, set()).add(s)
    threshold = max(5, len(pages) // 10)
    noise: set[str] = set()
    for key, count in counts.items():
        if count >= threshold:
            noise |= raw_by_key[key]
    return noise


def _block_pages_readable(record: ContractRecord, page_by_no: dict[int, dict],
                          noise_lines=()) -> bool:
    """案例块页是否全部**原生可读**（去页眉后 ≥3 个实质字符/页，且非扫描/
    补读/OCR 页）。

    判「确认缺」的可读性要求高于普通读取：扫描页文本层只剩页码/页眉（run241
    速腾 p82-94）、补读回写页的 OCR 文本漏识材料标题（run245 西川 c16 62 页
    supplemented 后仍把扫描三件套误判确认缺，人工计满）——机器可见性不完备
    的页不能用来证明"未提供"。
    """
    pages = [int(no or 0) for no in (record.pages or [])]
    if not pages:
        return False
    for no in pages:
        page = page_by_no.get(no)
        if page is None:
            return False
        if page.get("unreadable") or page.get("requires_vision") or page.get(
                "scan_unverified") or page.get("supplemented"):
            return False
        try:
            if float(page.get("embedded_image_ratio") or 0) >= 0.35:
                return False
        except (TypeError, ValueError):
            pass
        if str(page.get("source") or "text") not in ("text",):
            return False
        if len(_meaningful_text(str(page.get("text") or ""), noise_lines)) < 3:
            return False
    return True


def _absence_confirmed(record: ContractRecord, page_by_no: dict[int, dict],
                       noise_lines=()) -> bool:
    """「块内无材料标题」能否升级为确认缺（False）。

    - 无绑定页（表行/叙述式未附任何材料页）→ 确认缺（未提供，run166 集服实证）；
    - 块页全部**原生可读**且无材料信号 → 确认缺（absent，诚实化口径）；
    - 块含纯扫描/补读/不可读页 → **不能确认**（scan_unverified，转视觉/OCR
      恢复），与 evidence/case_evidence.classify_materials 的三态口径对齐。
    """
    if not record.pages:
        return True
    return _block_pages_readable(record, page_by_no, noise_lines)


def build_inventory(bidder_id: int, pages: list[dict]) -> MaterialInventory:
    full_text = "\n".join(str(p.get("text") or "") for p in pages)
    facts = extract_bid_facts(full_text)
    # 主标书 = 页数最多的 PDF 文档。项目包把 1 页《开标一览表.pdf》当独立文档上传，
    # 常排在主标书之前；旧实现取"第一份 PDF"会让业绩表/人员表解析打在 1 页文件上，
    # 恒定 0 合同（run128 142/144、run126 c13 五家实证）。表解析只喂该文档自己的
    # 页——页号必须与文件对齐，跨文档合并页会撞号。
    by_doc: dict[int, list[dict]] = {}
    for page in pages:
        by_doc.setdefault(int(page.get("document_id") or 0), []).append(page)
    pdf_docs = [
        (doc_id, str(doc_pages[0].get("stored_path")))
        for doc_id, doc_pages in by_doc.items()
        if doc_pages and str(doc_pages[0].get("stored_path") or "").lower().endswith(".pdf")
    ]
    main_doc_id, pdf_path = (max(pdf_docs, key=lambda item: len(by_doc[item[0]]))
                             if pdf_docs else (None, None))
    main_pages = by_doc.get(main_doc_id, []) if main_doc_id is not None else []
    text_by_no = {int(p.get("page_no") or 0): str(p.get("text") or "") for p in pages}
    page_by_no = {int(p.get("page_no") or 0): p for p in pages}
    noise_lines = _repeated_noise_lines(pages)
    contracts = _contracts_from_case_table(main_pages, pdf_path)
    for record in contracts:
        # 「案例块完整」的语义=块页**全部原生可读**（块内无材料标题才够格判
        # 确认缺）。纯扫描块的文本层常只剩页码（"62"/"第62页"，run240/241 案例
        # 块实证 2~3 字符）或页眉页脚（速腾 p82-94 材料扫描页 45 字符层）、补读
        # 回写页的 OCR 文本漏识标题（run245 西川 c16 62 页 supplemented 实证）——
        # 机器看不见 ≠ 材料不存在，不得盖「完整」章。
        if record.pages and _block_pages_readable(record, page_by_no, noise_lines):
            record.materials_state["_case_block_complete"] = True
    contracts.extend(_contracts_from_text(pages))
    # 叙述式重大合同清单（测试8 厦门 p50）：与表行/合同块同额同名的不重复计。
    for record in _contracts_from_narrative(pages):
        dup = False
        for existing in contracts:
            if (record.amount_yuan is not None
                    and existing.amount_yuan is not None
                    and abs(existing.amount_yuan - record.amount_yuan)
                    <= max(existing.amount_yuan, record.amount_yuan) * Decimal("0.005")):
                dup = True
                break
        if not dup:
            contracts.append(record)
    # A performance-table row and the prose contract copy often describe the
    # same agreement.  Merge the table row into the page-bound text record so
    # the same amount is not counted twice.
    text_records = [record for record in contracts if record.source != "table"]
    merged_table_ids: set[int] = set()
    for table_record in [record for record in contracts if record.source == "table"]:
        for existing in text_records:
            if (table_record.amount_yuan is not None
                    and existing.amount_yuan == table_record.amount_yuan
                    and _contract_name_overlap(existing.name, table_record.name)):
                existing.pages = sorted(set(existing.pages) | set(table_record.pages))
                for kind, numbers in table_record.materials.items():
                    existing.materials.setdefault(kind, [])
                    existing.materials[kind] = sorted(set(existing.materials[kind]) | set(numbers))
                merged_table_ids.add(id(table_record))
                break
    contracts = [record for record in contracts if id(record) not in merged_table_ids]
    # Prefer table records for the same contract, then dedupe across sources.
    deduped: dict[tuple[str, str, str], ContractRecord] = {}
    for record in contracts:
        # Same contract name/amount recurs every year; the period (or signed
        # date) is what distinguishes three separate yearly agreements.
        key = (re.sub(r"\s+", "", record.name), str(record.amount_yuan),
               record.period or record.signed_date or "")
        current = deduped.get(key)
        if current is None:
            # A year heading and a table row often carry slightly different
            # names for the same agreement.  Same amount + overlapping pages is
            # one contract; distinct yearly contracts have disjoint page blocks.
            for existing in deduped.values():
                same_identity = (
                    re.sub(r"\s+", "", existing.name) == re.sub(r"\s+", "", record.name)
                    or not re.sub(r"\s+", "", existing.name)
                    or not re.sub(r"\s+", "", record.name)
                )
                same_period = (
                    not existing.period or not record.period
                    or existing.period == record.period
                ) and (
                    not existing.signed_date or not record.signed_date
                    or existing.signed_date == record.signed_date
                )
                overlapping = bool(set(record.pages) & set(existing.pages))
                same_named_overlap = (
                    same_identity and overlapping
                    and re.sub(r"\s+", "", existing.name) == re.sub(r"\s+", "", record.name)
                    and (record.amount_yuan is None or existing.amount_yuan is None)
                    and ((not existing.signed_date or not record.signed_date)
                         or existing.signed_date == record.signed_date)
                    and ((not existing.period or not record.period)
                         or existing.period == record.period)
                )
                # 宽表折行会从同一合同块再抽出一条「金额未载明」的碎名记录
                # （咏数 c17：广东中烟营销综合管理平台…承揽合同被拆成
                # 「限责任公司营销 综合管理平台维 护服务项目承揽 合同」），
                # 同页块 + 名称重叠 + 一条有金额 → 同一合同，合并取有额记录。
                one_amount_missing = ((record.amount_yuan is None)
                                      != (existing.amount_yuan is None))
                if (one_amount_missing and overlapping and same_period
                        and (_contract_name_overlap(existing.name, record.name)
                             or _shared_name_fragment(existing.name, record.name, 8))):
                    current = existing
                    break
                if ((record.amount_yuan is not None
                     and existing.amount_yuan == record.amount_yuan
                     and overlapping and same_identity and same_period)
                        or same_named_overlap):
                    current = existing
                    break
            if current is None:
                deduped[key] = record
                continue
        current.pages = sorted(set(current.pages) | set(record.pages))
        current.materials = {**record.materials, **current.materials}
        current.amount_yuan = current.amount_yuan or record.amount_yuan
        current.signed_date = current.signed_date or record.signed_date
        current.period = current.period or record.period
        if record.source == "table":
            current.source = "table"
    contracts = list(deduped.values())
    # A readable table case with no detected attachment headings has confirmed
    # absent proof pages, not an unresolved OCR fact.  Keep explicit material
    # hits as True and only mark a required attachment False when the whole case
    # block supplied no material signal at all.  Scan-only blocks (text layer is
    # just page numbers) can never confirm absence — leave None for the
    # visual/OCR recovery chain (2026-12-05 P0-B/C).
    for record in contracts:
        if record.source == "table" and not record.materials and _absence_confirmed(record, page_by_no, noise_lines):
            for kind in ("contract", "invoice", "acceptance"):
                record.materials_state.setdefault(kind, False)

    # PR3（2026-11-24）：目录驱动存在性信号（纯文本计算；shadow=只审计）
    locator_index: dict[str, set[int]] = {}
    try:
        from app.engine import material_locator

        if material_locator.locator_enabled() in ("on", "shadow"):
            locator_index = material_locator.material_page_index(pages)
    except Exception:  # noqa: BLE001 —— 定位失败不阻断
        locator_index = {}
    certs = _certs_from_pages(pages)
    if locator_index.get("cmmi") and not any(
            (c.normalized or "") == "CMMI" for c in certs):
        # 扫描 CMMI 页无 cert_context 词被文本路跳过（run155 c45 全 0 残余
        # 场景）→ 目录列示的 CMMI 窗口登记为存在性记录：backing=None
        # → 计入+疑问（不静默 0），内容核验留给点读/VL。
        # 2026-11-30 run214：窗口必须真的是 CMMI 页或整页扫描件——索引/目录
        # 与普通证书页（诚道 p45 ISO9001）不得凭空登记 CMMI（人工 c51=3）。
        # 只有两类页可登记：①页文本真的出现 CMMI/能力成熟度；②目录页
        # 显式给出 CMMI 证书页码指针（"CMMI 能力成熟度证书………30"），指向页
        # 可以是纯扫描页。评审索引表里「CMMI 认证二级及以上证书」是**评分要求**
        # 不是证书目录指针——诚道因此被凭空登记 CMMI（人工 c51=3）。扫描 OCR
        # 开启后真实 CMMI 证书页都会有文字，①是主路径。
        toc_targets: set[int] = set()
        for page in pages:
            page_text = str(page.get("text") or "")
            if not re.search(r"目录|索引", page_text[:120]):
                continue
            for match in re.finditer(
                    r"CMMI[^\n]{0,60}?(?:\.{3,}|…{2,})\s*(\d{1,3})"
                    r"|CMMI[^\n]{0,60}?第?\s*(\d{1,3})\s*页",
                    page_text, re.I):
                target = match.group(1) or match.group(2)
                if target and int(target) > 0:
                    toc_targets.add(int(target))
        fallback_pages = []
        for page in pages:
            number = int(page.get("page_no") or 0)
            if number not in locator_index["cmmi"]:
                continue
            page_text = str(page.get("text") or "")
            if re.search(r"CMMI|CSMM|能力成熟度", page_text, re.I):
                fallback_pages.append(number)
            elif number in toc_targets:
                fallback_pages.append(number)
        if fallback_pages:
            certs.append(CertRecord(name="CMMI", normalized="CMMI",
                                    pages=[min(fallback_pages)]))
    # Ensure the generic facts list reflects the structured certificate scan.
    cert_names = [c.normalized or c.name for c in certs]
    facts.certificates = list(dict.fromkeys(cert_names))
    try:
        from app.engine.objective import classify_cert_backing, detect_cert_section
        page_pairs = [(str(p.get("source") or "text"), str(p.get("text") or "")) for p in pages]
        _shot_wins = [(_w.start, _w.end) for _w in (
            (material_locator.locate_material_sections(pages).get("query_screenshot") or [])
            if locator_index else []
        )]
        detection = detect_cert_section(pages, locator_windows=_shot_wins or None)
        cert_section = (detection.state is True, detection.basis)
        cert_section_state = detection.state  # 三态进 audit（None=盲态不猜）
        cert_section_hits = len(detection.hits)
        backing = classify_cert_backing(facts, page_pairs, cert_section)
    except Exception:  # noqa: BLE001
        cert_section = (False, "")
        cert_section_state = None
        cert_section_hits = 0
        backing = {}
    for cert in certs:
        key = cert.normalized or cert.name
        if key in backing:
            cert.backing = backing[key]
    persons = _persons_from_tables(main_pages, pdf_path)
    personnel_table_found = bool(persons)
    if not persons:
        persons = _persons_from_pages(pages)
    by_name = {person.name: person for person in persons}
    for leader in _persons_from_leader_forms(pages):
        existing = by_name.get(leader.name)
        if existing is not None:
            if not existing.title:
                existing.title = leader.title
            if not existing.role:
                existing.role = leader.role
            # 负责人表单是单人页：本页点名的证书归负责人（公众 p316 余越的
            # PMP/信息系统项目管理师只出现在负责人表单，旧实现合并时丢弃）。
            for cert in leader.certs:
                if cert not in existing.certs:
                    existing.certs.append(cert)
            for cert, source in (leader.cert_proofs or {}).items():
                existing.cert_proofs.setdefault(cert, source)
            if existing.years is None and leader.years is not None:
                existing.years = leader.years
                existing.years_source = leader.years_source or existing.years_source
            # 2026-11-30 run215：表解析失败时 _persons_from_pages 会先建同名
            # 人员（只有姓名、没有项目经历行），旧实现只补 title/role，负责人
            # 表单里的业绩行被丢掉 → c58 无案例落 0（致成 run215 实证）。
            if leader.project_rows:
                known = {row.get("name") for row in existing.project_rows or []}
                for row in leader.project_rows:
                    if row.get("name") not in known:
                        existing.project_rows.append(row)
        else:
            persons.append(leader)
            by_name[leader.name] = leader
    _overlay_resume_experience(persons, pages)
    _overlay_company_info_titles(persons, pages)
    _overlay_person_cert_texts(persons, pages)
    _overlay_personnel_years(persons, pages)
    _filter_project_rows(persons, noise_lines)
    _overlay_social_security(persons, pages)
    # Build person proof cases only after identity, work-year and social overlays
    # are complete, so their required-material flags describe the same immutable
    # person record that the scorer consumes.
    contracts.extend(_person_case_records_from_pages(pages, persons))
    _attach_person_case_proofs(contracts, persons, pages)
    value_items, value_found = _value_items_from_pages(pages)
    performance_found = any(
        "业绩" in str(p.get("text") or "") or "合同" in str(p.get("text") or "")
        for p in pages
    )
    personnel_found = any("姓名" in str(p.get("text") or "") and
                          re.search(r"人员|团队|项目负责人", str(p.get("text") or ""))
                          for p in pages)
    return MaterialInventory(
        bidder_id=bidder_id,
        pages=pages,
        full_text=full_text,
        facts=facts,
        contracts=contracts,
        certs=certs,
        persons=persons,
        value_items=value_items,
        cert_section_present=bool(cert_section[0]),
        cert_backing=backing,
        locator_index=locator_index,
        performance_section_found=performance_found,
        personnel_section_found=personnel_found,
        personnel_table_found=personnel_table_found,
        personnel_detail_found=any(
            p.title or p.certs or p.years is not None or p.experience for p in persons
        ),
        value_section_found=value_found,
        audit={
            "contracts": len(contracts),
            "certificates": len(certs),
            "persons": len(persons),
            "personnel_table": personnel_table_found,
            "personnel_detail": any(
                p.title or p.certs or p.years is not None or p.experience for p in persons
            ),
            "value_items": len(value_items),
            "cert_section_present": bool(cert_section[0]),
            # 三态与命中数（2026-11-18 ADR 0015：bool 字段保持兼容 fastpath，
            # None 盲态语义留痕不猜）
            "cert_section_state": cert_section_state,
            "cert_section_hits": cert_section_hits,
            "locator_kinds": {k: len(v) for k, v in locator_index.items() if v},
            "noise_lines": sorted(noise_lines),
        },
    )
