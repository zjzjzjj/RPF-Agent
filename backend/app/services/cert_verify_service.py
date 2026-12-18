"""证书核验服务（查验线）。

与评分链完全独立：本模块只读 document_pages、只写 certificate_verifications
与审计日志；不 import engine 的计分路径、不被评分链 import。P0=清单构建 +
人工回填；P1=机构查询 Provider + verify_certificates job（见 app/cert_verify/）。

三态语义沿用仓库口径：verified_valid / verified_invalid / unknown（查不到≠
不符合，「机器看不见≠不符合」）；not_supported 仅表示认E云/机构页不覆盖该
证书族，人工回填永远可覆盖。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select

from app import config
from app.db.models import Bidder, CertificateVerification, Document, DocumentPage, utcnow
from app.db.session import session_scope
from app.engine.material_inventory import (
    _certs_from_pages,  # noqa: PLC2701 —— 刻意不改 engine/（评分链 diff=0），按原名引用
    certificate_numbers,
    maturity_certificate_details,
)
from app.engine.objective import normalize_cert
from app.errors import NotFound, ValidationFailed
from app.jobs.handlers import register as job_register
from app.services import audit_service

logger = logging.getLogger(__name__)

# family 路由（认E云/机构页覆盖口径；cmmi 属工信部体系不在 CNCA 平台）
_FAMILY_PREFIX = (
    ("CMMI", "cmmi"),
    ("CSMM", "cmmi"),
    ("CMA", "cma"),
    ("CCC", "ccc"),
    ("CNAS", "cnas"),
)

SCREENSHOT_EXTS = (".png", ".jpg", ".jpeg")
SCREENSHOT_MAX_BYTES = 5 * 1024 * 1024


def route_family(normalized: str) -> str:
    """归一键 → 证书族。iso 包含 ISO*/GB*（管理体系）；其余按前缀表。"""
    key = str(normalized or "").upper()
    if not key:
        return "other"
    for prefix, family in _FAMILY_PREFIX:
        if key.startswith(prefix):
            return family
    if key.startswith("ISO") or key.startswith("GB"):
        return "iso"
    return "other"


# ---------------------------------------------------------------------------
# 清单构建（P0）
# ---------------------------------------------------------------------------
def _load_bidder_pages(bidder_id: int) -> list[dict]:
    """轻量读取投标人全部已解析页面（纯 DB，不打开 PDF、不调 LLM）。"""
    with session_scope() as s:
        bidder = s.get(Bidder, bidder_id)
        if bidder is None:
            raise NotFound("投标人不存在")
        docs = s.execute(
            select(Document).where(Document.bidder_id == bidder_id).order_by(Document.id)
        ).scalars().all()
        pages: list[dict] = []
        for doc in docs:
            if doc.parse_status not in ("parsed", "degraded", "ocr_required"):
                continue
            rows = s.execute(
                select(DocumentPage)
                .where(DocumentPage.document_id == doc.id)
                .order_by(DocumentPage.page_no)
            ).scalars().all()
            for p in rows:
                pages.append({
                    "document_id": doc.id,
                    "page_no": p.page_no,
                    "text": p.text or "",
                    "source": p.source or "text",
                })
        return pages


_URL_NO_RE = re.compile(r"certNum\s*ber=\s*([0-9A-Za-z]+)")


def _variant_key(no: str) -> str:
    """编号变体归一：只用于比对（I↔1、O↔0 是 OCR 常见错位）。"""
    return re.sub(r"[^0-9A-Za-z]", "", str(no or "").upper()).replace("I", "1").replace("O", "0")


def _bind_cert_number(record_pages: list[int], page_numbers: dict[int, set[str]],
                      url_numbers: set[str] | None = None) -> str:
    """编号绑定：证书命中页内恰有 1 个编号 → 绑定；0 个或 ≥2 个 → 不猜（空串待补录）。

    若投标人自己贴的认E云查询 URL（certNumber=…）里有同变体编号 → **以 URL 为准**：
    URL 是投标人真查成功过的（配截图为证），证书页文本常有 I/1、O/0 OCR 错位
    （2026-12-14 致成实证：文本 03501231S20097R0M vs URL 0350123IS20097R0M）。
    """
    numbers: set[str] = set()
    for pg in record_pages:
        numbers |= page_numbers.get(int(pg), set())
    if len(numbers) != 1:
        return ""
    bound = numbers.pop()
    for u in url_numbers or set():
        if u != bound and _variant_key(u) == _variant_key(bound):
            return u
    return bound


@dataclass
class _CertRow:
    cert_name: str
    cert_normalized: str
    family: str
    cert_number: str
    valid_until: str | None
    source_pages: dict


# 发证机构抽取（路由防假阴性用）：带标签形态 + 知名机构关键词兜底。
_ISSUER_LABELED_RE = re.compile(
    r"(?:发证机构|认证机构|颁证机构|签发机构)\s*[|｜：:]?\s*"
    r"([一-龥A-Za-z（）()]{2,24}(?:认证中心|认证有限公司|认证集团|认证院|检测认证)"
    r"(?:有限公司|股份有限公司)?)")
_ISSUER_KEYWORDS = (
    (re.compile(r"联合智业|UICC"), "北京联合智业认证有限公司"),
    (re.compile(r"天一正"), "北京天一正认证中心有限公司"),
    (re.compile(r"萬泰|万泰|WIT(?![A-Za-z])"), "杭州万泰认证有限公司"),
    (re.compile(r"兴原"), "兴原认证中心有限公司"),
    (re.compile(r"华亿"), "华亿认证中心有限公司"),
    (re.compile(r"中国质量认证中心|CQC(?![A-Za-z])"), "中国质量认证中心有限公司"),
    (re.compile(r"中标华信"), "中标华信（北京）认证中心有限公司"),
    (re.compile(r"华信创|hxccc", re.I), "华信创（北京）认证中心有限公司"),
)


def extract_issuer(text: str) -> str:
    """从页文本抽发证机构：「发证机构/认证机构」标签形态优先，关键词兜底。"""
    raw = str(text or "")
    m = _ISSUER_LABELED_RE.search(raw)
    if m:
        return m.group(1)
    for pattern, name in _ISSUER_KEYWORDS:
        if pattern.search(raw):
            return name
    return ""


def _norm_no(no: str) -> str:
    """编号归一：OCR 常把 0 写成 O（19924IS00206R0M → ROM）。"""
    return re.sub(r"[^0-9A-Z]", "", str(no or "").upper()).replace("O", "0")


def _issuer_for(record_pages: list[int], page_text: dict[int, str],
                cert_number: str = "") -> str:
    """抽发证机构，按可信度三级：

    1. **编号配对**（最准）：认E云截图页里「证书编号：X」与「发证机构：Y」
       同页成对出现——按归一编号（O/0 互换）找到该页再抽机构；
    2. 行级页（证书副本页）标签/关键词；
    3. 全册兜底——但**命中多个不同机构时置空不猜**（一册常有多家发证，
       2026-12-15 诚道实证：45页天一正泄漏给47/49页中标华信的证书→假阴性）。
    """
    texts = [(no, page_text.get(int(no), "")) for no in record_pages
             if no is not None]

    # 1) 编号配对
    if cert_number:
        target = _norm_no(cert_number)
        if target:
            for _no, text in sorted(page_text.items()):
                if target in _norm_no(text):
                    issuer = extract_issuer(text)
                    if issuer:
                        return issuer

    # 2) 行级页
    for _no, text in texts:
        issuer = extract_issuer(text)
        if issuer:
            return issuer

    # 3) 全册兜底：多于一个不同机构 → ambiguous 不猜
    found: list[str] = []
    for text in page_text.values():
        issuer = extract_issuer(text)
        if issuer and issuer not in found:
            found.append(issuer)
    if len(found) == 1:
        return found[0]
    return ""


def _extract_rows(pages: list[dict]) -> list[_CertRow]:
    """从页文本抽取证书行：证书页扫描 + CMMI 成熟度明细 + 平台查询页编号。"""
    page_text: dict[int, str] = {int(p["page_no"]): str(p.get("text") or "") for p in pages}
    page_numbers: dict[int, set[str]] = {
        no: certificate_numbers(text) for no, text in page_text.items()
    }
    # 投标人自贴的认E云查询 URL 里的编号（真查成功过，OCR 错位修正的权威源）
    url_numbers: set[str] = set()
    for text in page_text.values():
        url_numbers.update(_URL_NO_RE.findall(text))
    rows: list[_CertRow] = []
    seen: set[tuple[str, str]] = set()

    def add(name: str, normalized: str, number: str, valid_until: str | None,
            source: dict, rec_pages: list[int] | None = None) -> None:
        key = (normalized or name, number)
        if key in seen:
            return
        seen.add(key)
        if not number and rec_pages is not None:
            # 无编号如实标因（2026-12-17 实证三类）：
            #   scan_unread=证书扫描件在但编号行 OCR 漏识；cert_copy_missing=标书
            #   未附证书（仅正文提及）；pending=待人工补录。
            texts = " ".join(page_text.get(int(pg), "") for pg in rec_pages
                             if pg is not None)
            if re.search(r"兹\s*证\s*明|认证证书|\(正本\)|证书编号|注册号", texts):
                source["number_gap"] = "scan_unread"
            elif texts.strip():
                source["number_gap"] = "cert_copy_missing"
            else:
                source["number_gap"] = "pending"
        rows.append(_CertRow(
            cert_name=name,
            cert_normalized=normalized or re.sub(r"\s+", "", name)[:128],
            family=route_family(normalized or name),
            cert_number=number,
            valid_until=valid_until,
            source_pages=source,
        ))

    for rec in _certs_from_pages(pages):
        doc_id = rec.document_id
        if doc_id is None and rec.pages:
            for p in pages:
                if int(p.get("page_no") or 0) == rec.pages[0]:
                    doc_id = p.get("document_id")
                    break
        # 2026-12-16 先进数通/龙即实证：目录/情况表先命中证书名（无编号），
        # 真编号在后面扫描页（p111「注册号：016ZB…」）——首见页抽不到编号时
        # 回退到全册同族名页找编号（同文档、含归一族名的页）。
        number = _bind_cert_number(rec.pages, page_numbers, url_numbers)
        family = rec.normalized or normalize_cert(rec.name)
        fam_pages = list(rec.pages)
        if family:
            fam_pages += [
                no for no, text in page_text.items()
                if family and (family in normalize_cert(text[:1200])
                               or family in text.upper().replace(" ", ""))
                and no not in fam_pages
            ]
        if not number:
            number = _bind_cert_number(fam_pages, page_numbers, url_numbers)
        add(rec.name, rec.normalized, number, rec.valid_until,
            {"document_id": doc_id, "pages": list(rec.pages), "level": rec.level,
             "valid_from": rec.valid_from, "cert_number_bound": bool(number),
             "issuer": _issuer_for(rec.pages, page_text, number),
             "read_pages": [x for x in fam_pages if x is not None]},
            rec_pages=fam_pages)

    for mat in maturity_certificate_details(pages):
        name = str(mat.get("name") or "CMMI")
        normalized = normalize_cert(name) or "CMMI"
        appraisal_id = mat.get("appraisal_id")
        # 英文 CMMI 证书补抓评估编号（"CMMI Benchmark appraisal (#64903)"，
        # 2026-12-17 先进数通 p112 实证——中文正则只认评估ID/评估编号）
        if not appraisal_id:
            mat_no = mat.get("page_no")
            mat_text = page_text.get(int(mat_no), "") if mat_no is not None else ""
            m = re.search(r"appraisal\s*\(?\s*#?\s*(\d{4,7})\)", mat_text, re.I) or \
                re.search(r"评估(?:ID|编号|号)[：:\s]*([A-Za-z0-9\-]{4,})", mat_text)
            if m:
                appraisal_id = m.group(1)
        add(name, normalized, str(appraisal_id) if appraisal_id else "",
            mat.get("valid_until"),
            {"document_id": mat.get("document_id"), "pages": [mat.get("page_no")],
             "level": mat.get("cert_level"), "valid_from": mat.get("valid_from"),
             "appraisal_id": appraisal_id,
             "appraisal_is_lookup": bool(mat.get("appraisal_is_lookup")),
             "cert_number_bound": bool(appraisal_id),
             "issuer": _issuer_for([mat.get("page_no")], page_text,
                                   str(appraisal_id) if appraisal_id else "")},
            rec_pages=[mat.get("page_no")])

    # 同族去重：有编号行存在时丢掉空编号行（避免 CMMI 双行/目录行残留，
    # 2026-12-17 先进数通 CMMI 空行+64903 双行实证）
    numbered = {r.cert_normalized for r in rows if r.cert_number}
    rows = [r for r in rows if r.cert_number or r.cert_normalized not in numbered]
    return rows


def build_cert_list(bidder_id: int) -> list[CertificateVerification]:
    """重建投标人证书清单（幂等 upsert，刷新不碰核验段、不删行只置 stale）。

    预算 <2s/家：纯正则扫描 + SQLite 读写，无 PDF 打开、无 LLM、无网络。
    """
    pages = _load_bidder_pages(bidder_id)
    rows = _extract_rows(pages)
    project_id: str | None = None
    with session_scope() as s:
        bidder = s.get(Bidder, bidder_id)
        if bidder is None:
            raise NotFound("投标人不存在")
        project_id = bidder.project_id
        seen_keys: set[tuple[str, str]] = set()
        for row in rows:
            key = (row.cert_normalized, row.cert_number)
            seen_keys.add(key)
            existing = s.execute(
                select(CertificateVerification).where(
                    CertificateVerification.bidder_id == bidder_id,
                    CertificateVerification.cert_normalized == row.cert_normalized,
                    CertificateVerification.cert_number == row.cert_number,
                )
            ).scalar_one_or_none()
            if existing is None:
                s.add(CertificateVerification(
                    project_id=project_id,
                    bidder_id=bidder_id,
                    cert_name=row.cert_name,
                    cert_normalized=row.cert_normalized,
                    family=row.family,
                    cert_number=row.cert_number,
                    valid_until=row.valid_until,
                    source_pages_json=row.source_pages,
                    stale=False,
                    status="not_supported" if row.family == "cmmi" else "pending",
                ))
            else:
                # 抽取段刷新；核验段原样保留
                existing.cert_name = row.cert_name
                existing.family = row.family
                existing.valid_until = row.valid_until
                existing.source_pages_json = row.source_pages
                existing.stale = False
        # 清单里消失的旧行：置 stale 不删（历史核验可追溯）
        olds = s.execute(
            select(CertificateVerification).where(
                CertificateVerification.bidder_id == bidder_id,
                CertificateVerification.stale.is_(False),
            )
        ).scalars().all()
        for old in olds:
            if (old.cert_normalized, old.cert_number) not in seen_keys:
                old.stale = True
        rows_out = s.execute(
            select(CertificateVerification)
            .where(CertificateVerification.bidder_id == bidder_id)
            .order_by(CertificateVerification.id)
        ).scalars().all()
        out = []
        for r in rows_out:
            s.expunge(r)
            out.append(r)
    return out


def refresh_cert_list_for_document(document_id: int) -> None:
    """解析完成钩子入口：按文档反查投标人后重建清单（仅供 ingest_service 调用，
    调用方负责 try/except——失败绝不影响解析）。"""
    with session_scope() as s:
        doc = s.get(Document, document_id)
        if doc is None or doc.bidder_id is None:
            return
        bidder_id = doc.bidder_id
    build_cert_list(bidder_id)


# ---------------------------------------------------------------------------
# 查询（API 层）
# ---------------------------------------------------------------------------
def list_for_bidder(bidder_id: int) -> list[CertificateVerification]:
    with session_scope() as s:
        bidder = s.get(Bidder, bidder_id)
        if bidder is None:
            raise NotFound("投标人不存在")
        rows = s.execute(
            select(CertificateVerification)
            .where(CertificateVerification.bidder_id == bidder_id)
            .order_by(CertificateVerification.id)
        ).scalars().all()
        out = []
        for r in rows:
            s.expunge(r)
            out.append(r)
        return out


def summary_for_project(project_id: str) -> list[dict]:
    with session_scope() as s:
        bidders = s.execute(
            select(Bidder).where(Bidder.project_id == project_id).order_by(Bidder.id)
        ).scalars().all()
        out = []
        for b in bidders:
            rows = s.execute(
                select(CertificateVerification)
                .where(CertificateVerification.bidder_id == b.id)
            ).scalars().all()
            stats = {"total": 0, "pending": 0, "valid": 0, "invalid": 0,
                     "unknown": 0, "not_supported": 0, "stale": 0}
            for r in rows:
                if r.stale:
                    stats["stale"] += 1
                stats["total"] += 1
                if r.status == "verified_valid":
                    stats["valid"] += 1
                elif r.status == "verified_invalid":
                    stats["invalid"] += 1
                elif r.status == "unknown":
                    stats["unknown"] += 1
                elif r.status == "not_supported":
                    stats["not_supported"] += 1
                else:
                    stats["pending"] += 1
            out.append({"bidder_id": b.id, "name": b.name, **stats})
        return out


def get_verification(vid: int) -> CertificateVerification:
    with session_scope() as s:
        row = s.get(CertificateVerification, vid)
        if row is None:
            raise NotFound("核验记录不存在")
        s.expunge(row)
        return row


# ---------------------------------------------------------------------------
# 人工回填（P0 核验语义）
# ---------------------------------------------------------------------------
def _holder_matches(platform_holder: str | None, bidder_name: str) -> bool:
    """持证单位归一比对：去空白/标点/常见组织后缀后仍不互含 → 不符。"""
    def norm(value: str) -> str:
        t = re.sub(r"[\s（）()。，、．.·•\-—_]+", "", str(value or ""))
        for suffix in ("股份有限公司", "有限责任公司", "有限公司", "集团", "公司"):
            t = t.replace(suffix, "")
        return t

    a, b = norm(platform_holder), norm(bidder_name)
    if not a or not b:
        return True  # 没填就无法比对，不算不符（不猜）
    return a in b or b in a


def _compute_mismatch(platform_status: str | None, holder_name: str | None,
                      platform_valid_until: str | None, bidder_name: str) -> str | None:
    """服务端强制判定（优先级取首个命中），只产生 invalid，其余返回 None。"""
    status_text = str(platform_status or "")
    if re.search(r"查无|不存在|无记录|未查到", status_text):
        return "number_not_found"
    if re.search(r"暂停|撤销|注销|过期|失效|暂停使用", status_text):
        return "status_abnormal"
    if holder_name is not None and not _holder_matches(holder_name, bidder_name):
        return "holder_mismatch"
    if platform_valid_until:
        try:
            if date.fromisoformat(str(platform_valid_until)[:10]) < date.today():
                return "expired"
        except ValueError:
            pass
    return None


def manual_verify(
    vid: int,
    *,
    status: str,
    note: str,
    operator: str,
    platform_status: str | None = None,
    holder_name: str | None = None,
    platform_valid_until: str | None = None,
    screenshot: tuple[str, bytes] | None = None,
) -> dict:
    """人工回填。服务端 mismatch 强制优先于人工选择（冲突时 corrected=True）。"""
    if status not in ("verified_valid", "verified_invalid", "unknown"):
        raise ValidationFailed("status 必须是 verified_valid / verified_invalid / unknown")
    if not (note or "").strip():
        raise ValidationFailed("理由必填")

    with session_scope() as s:
        row = s.get(CertificateVerification, vid)
        if row is None:
            raise NotFound("核验记录不存在")
        bidder = s.get(Bidder, row.bidder_id)
        bidder_name = bidder.name if bidder else ""

        forced = _compute_mismatch(platform_status, holder_name,
                                   platform_valid_until, bidder_name)
        corrected = False
        if forced is not None:
            if status != "verified_invalid":
                corrected = True
            status = "verified_invalid"

        # 有效/无效结论必须留查询截图（对应招标文件「无查询截图不予计分」的证据要求）
        if status in ("verified_valid", "verified_invalid") and screenshot is None:
            raise ValidationFailed(f"{status} 必须附查询截图")

        screenshot_path: str | None = None
        if screenshot is not None:
            orig_name, content = screenshot
            ext = Path(orig_name or "").suffix.lower()
            if ext not in SCREENSHOT_EXTS:
                raise ValidationFailed("截图仅支持 png/jpg/jpeg")
            if len(content) > SCREENSHOT_MAX_BYTES:
                raise ValidationFailed("截图不能超过 5MB")
            if not content:
                raise ValidationFailed("截图内容为空")
            target_dir = config.upload_dir() / "cert_verify" / str(vid)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / f"screenshot{ext}"
            target.write_bytes(content)
            screenshot_path = str(target.relative_to(config.upload_dir()))

        row.provider = "manual"
        row.status = status
        row.mismatch_kind = forced
        row.platform_status = (platform_status or None)
        row.holder_name = (holder_name or None)
        row.platform_valid_until = (platform_valid_until or None)
        row.screenshot_path = screenshot_path
        row.note = note.strip()
        row.operator = operator
        row.queried_at = utcnow()
        history = []
        if isinstance(row.provider_result_json, dict):
            history = list(row.provider_result_json.get("history") or [])
        history.append({
            "provider": "manual", "status": status, "mismatch_kind": forced,
            "platform_status": platform_status, "holder_name": holder_name,
            "platform_valid_until": platform_valid_until,
            "note": note.strip(), "operator": operator, "corrected": corrected,
        })
        row.provider_result_json = {"history": history}
        project_id = row.project_id

    audit_service.log(project_id, operator, "cert.verify_manual",
                      "cert_verification", str(vid),
                      {"status": status, "mismatch_kind": forced,
                       "platform_status": platform_status, "corrected": corrected})
    return {"id": vid, "status": status, "mismatch_kind": forced,
            "corrected": corrected}


def replace_screenshot(vid: int) -> Path:
    """返回截图绝对路径（API 层做 FileResponse）。"""
    row = get_verification(vid)
    if not row.screenshot_path:
        raise NotFound("该记录无截图")
    path = config.upload_dir() / row.screenshot_path
    if not path.exists():
        raise NotFound("截图文件缺失")
    return path


def enabled() -> bool:
    return config.cert_verify_enabled()


def remove_all_for_bidder(bidder_id: int) -> None:
    """项目/投标人删除钩子用（防止残留悬挂行）；不抛错。"""
    try:
        with session_scope() as s:
            s.execute(delete(CertificateVerification)
                      .where(CertificateVerification.bidder_id == bidder_id))
    except Exception:  # noqa: BLE001 —— 清理失败不阻断删除流程
        logger.warning("cert_verify cleanup failed for bidder %s", bidder_id)


# ---------------------------------------------------------------------------
# P1 自动查验 job（机构查询 Provider；与评分并行，永不阻塞评分）
# ---------------------------------------------------------------------------
def _resolve_provider(row: "CertificateVerification",
                      holder_name: str = "") -> Any:
    """按 family + 发证机构 + 编号/企业名挑可用 Provider；不支持返回 None（转人工）。

    发证机构明确是他家签发的证书不路由（防假阴性）——路由语义在各 Provider 的
    supported() 里按 req.issuer 判定。
    """
    if row.family not in ("iso", "cma", "ccc", "cnas"):
        return None  # cmmi/other 认E云与机构页不覆盖，防假阴性
    if not row.cert_number and not (holder_name or row.holder_name):
        return None  # 无编号也无企业名 → 无法查询，转人工
    from app.cert_verify import providers as provider_reg

    req = _request_for(row, holder_name)
    for p in provider_reg.all_providers():
        try:
            if p.supported(req):
                return p
        except Exception:  # noqa: BLE001 —— Provider 内部错误不影响路由
            continue
    return None


def _request_for(row: "CertificateVerification", holder_name: str = "") -> Any:
    from app.cert_verify.providers.base import CertVerifyRequest

    source = row.source_pages_json or {}
    return CertVerifyRequest(
        cert_name=row.cert_name,
        cert_number=row.cert_number,
        holder_name=row.holder_name or holder_name or "",
        normalized=row.cert_normalized,
        family=row.family,
        issuer=str(source.get("issuer") or ""),
    )


def auto_verify_row(row_id: int) -> dict | None:
    """自动核验单条记录（job 逐本调用）。查不到/失败→unknown 或保持 pending，
    一律留 provider_result 审计。返回变更 dict 或 None（未触碰）。"""
    from app.cert_verify.providers.base import CertVerifyResult

    with session_scope() as s:
        row = s.get(CertificateVerification, row_id)
        if row is None:
            return None
        bidder = s.get(Bidder, row.bidder_id)
        holder_name = bidder.name if bidder else ""
        provider = _resolve_provider(row, holder_name)
        if provider is None:
            # 当前 issuer 知识下无 Provider 愿查：若挂着 issuer 变更前误路由产生的
            # 旧 auto「查不到」结论 → 作废回 pending（转人工），界面不残留错误结论
            # （2026-12-14 致成实证：第一轮无 issuer 被拿去联合智业查→unknown，
            #  现已识别为兴原/华信创发证，旧 uicc 结论是错平台产物）。
            if str(row.provider or "").startswith("auto:") and row.status == "unknown":
                history = []
                if isinstance(row.provider_result_json, dict):
                    history = list(row.provider_result_json.get("history") or [])
                history.append({"provider": row.provider, "status": "superseded",
                                "error_kind": "issuer_rerouted"})
                row.provider_result_json = {"history": history}
                row.status = "pending"
                row.provider = None
                row.mismatch_kind = None
                row.platform_status = None
                row.platform_valid_until = None
                row.queried_at = None
                return {"id": row.id, "provider": None, "status": "pending",
                        "error_kind": "issuer_rerouted"}
            return None  # 转人工栏，状态保持 pending
        req = _request_for(row, holder_name)

    result: CertVerifyResult | None = None
    try:
        result = provider.verify(req)
    except Exception as exc:  # noqa: BLE001 —— Provider 绝不打断 job
        result = CertVerifyResult(status="unknown", error_kind="provider_error",
                                  raw=str(exc)[:500])

    with session_scope() as s:
        row = s.get(CertificateVerification, row_id)
        if row is None:
            return None
        provider_tag = f"auto:{provider.slug}"
        # 人工回填优先：已有人工核验结果的行不让自动查询覆盖
        if row.provider == "manual" and row.status not in ("pending",):
            return None
        # 出网前置被拦（白名单未配/熔断）= 查询未执行：保持 pending 转人工栏，
        # 不落 unknown——「没查」不等于「查过没查到」，状态机不允许混同。
        if result.error_kind in ("host_not_allowed", "circuit_open"):
            history = []
            if isinstance(row.provider_result_json, dict):
                history = list(row.provider_result_json.get("history") or [])
            history.append({"provider": provider_tag, "status": "not_attempted",
                            "error_kind": result.error_kind})
            row.provider_result_json = {"history": history}
            return {"id": row.id, "provider": provider_tag, "status": "pending",
                    "error_kind": result.error_kind}
        row.provider = provider_tag
        row.status = result.status
        row.mismatch_kind = result.mismatch_kind
        row.platform_status = result.platform_status
        row.holder_name = result.holder_name or row.holder_name
        row.platform_valid_until = result.platform_valid_until
        row.queried_at = utcnow()
        # 企业名查询反哺编号（扫描件抽不到编号时由机构库补回）：
        # 唯一键 (bidder_id, normalized, cert_number) 撞键则不改（保守）。
        matched_no = str((result.matched_fields or {}).get("cert_number") or "")
        if matched_no and not row.cert_number:
            conflict = s.execute(
                select(CertificateVerification).where(
                    CertificateVerification.bidder_id == row.bidder_id,
                    CertificateVerification.cert_normalized == row.cert_normalized,
                    CertificateVerification.cert_number == matched_no,
                    CertificateVerification.id != row.id,
                )
            ).scalar_one_or_none()
            if conflict is None:
                row.cert_number = matched_no
        history = []
        if isinstance(row.provider_result_json, dict):
            history = list(row.provider_result_json.get("history") or [])
        history.append({
            "provider": provider_tag, "status": result.status,
            "error_kind": result.error_kind, "mismatch_kind": result.mismatch_kind,
            "platform_status": result.platform_status, "raw_tail": result.raw[-2000:],
            "matched_fields": dict(result.matched_fields),
        })
        row.provider_result_json = {"history": history}
        return {"id": row.id, "provider": provider_tag, "status": result.status,
                "error_kind": result.error_kind}


# ---------------------------------------------------------------------------
# 视觉补读（scan_unread 行；2026-12-18 用户拍板「加视觉」）
# ---------------------------------------------------------------------------
def visual_read_numbers(bidder_id: int) -> dict:
    """对 number_gap=scan_unread 且无编号的行做视觉补读（渲染页图→VL→回填）。

    只补编号不改判定；读不出保持 scan_unread 转人工，不猜。
    """
    if not config.cert_visual_read_enabled():
        return {"read": 0, "filled": 0, "missed": 0, "disabled": True}

    with session_scope() as s:
        rows = s.execute(
            select(CertificateVerification).where(
                CertificateVerification.bidder_id == bidder_id,
                CertificateVerification.stale.is_(False),
            ).order_by(CertificateVerification.id)
        ).scalars().all()
        targets = []
        for row in rows:
            if row.cert_number:
                continue
            source = row.source_pages_json or {}
            if source.get("number_gap") != "scan_unread" or not source.get("document_id"):
                continue
            # 补读用 read_pages（同族真证书页）——首见页常是情况表无编号
            # （2026-12-18 先进数通 p106/p109 实证：读错页必空手）
            src_pages = source.get("read_pages") or source.get("pages") or []
            targets.append((row.id, int(source["document_id"]),
                            [int(x) for x in src_pages if x is not None]))
        bidder = s.get(Bidder, bidder_id)

    from app.cert_verify.visual_read import read_number_from_doc

    out = {"read": 0, "filled": 0, "missed": 0}
    for row_id, document_id, pages in targets[:20]:
        out["read"] += 1
        with session_scope() as s:
            doc = s.get(Document, document_id)
            if doc is None or not doc.stored_path:
                out["missed"] += 1
                continue
            stored_path, sha256 = doc.stored_path, doc.sha256 or ""
            data_class = doc.data_class or "synthetic"
        number = read_number_from_doc(stored_path, sha256, pages[:4], data_class)
        if not number:
            out["missed"] += 1
            continue
        with session_scope() as s:
            row = s.get(CertificateVerification, row_id)
            if row is None or row.cert_number:
                continue
            # 撞键不限同族：同一编号挂到同投标人的两行=VL 读串页，不重复回填
            conflict = s.execute(
                select(CertificateVerification).where(
                    CertificateVerification.bidder_id == row.bidder_id,
                    CertificateVerification.cert_number == number,
                    CertificateVerification.id != row.id,
                )
            ).scalar_one_or_none()
            if conflict is None:
                row.cert_number = number
                history = []
                if isinstance(row.provider_result_json, dict):
                    history = list(row.provider_result_json.get("history") or [])
                history.append({"provider": "visual_read", "status": "number_read",
                                "cert_number": number})
                row.provider_result_json = {"history": history}
                out["filled"] += 1
            else:
                out["missed"] += 1
    if bidder is not None:
        audit_service.log(bidder.project_id, "auto", "cert.visual_read",
                          "bidder", str(bidder_id), out)
    return out


@job_register("cert_visual_read")
def cert_visual_read_job(ctx: Any, payload: dict) -> dict:
    """视觉补读 job：逐行 advance、可取消。payload: {"bidder_id": int}"""
    bidder_id = int(payload["bidder_id"])
    with session_scope() as s:
        bidder = s.get(Bidder, bidder_id)
        if bidder is None:
            raise ValueError(f"投标人不存在：{bidder_id}")
        n = len(s.execute(
            select(CertificateVerification).where(
                CertificateVerification.bidder_id == bidder_id,
                CertificateVerification.stale.is_(False),
                CertificateVerification.cert_number == "",
            )
        ).scalars().all())
    ctx.start(total=max(int(n or 1), 1), message="视觉补读证书编号")
    result = visual_read_numbers(bidder_id)
    ctx.advance(n=max(int(n or 1), 1), message="完成")
    return result


@job_register("verify_certificates")
def verify_certificates_job(ctx: Any, payload: dict) -> dict:
    """批量自动核验：逐本 advance、可取消、单本失败不打断（隔离降级）。

    payload: {"bidder_id": int} 或 {"project_id": str}（全项目逐家）
    """
    bidder_id = payload.get("bidder_id")
    project_id = payload.get("project_id")
    if bidder_id is None and project_id is None:
        raise ValueError("verify_certificates 需要 bidder_id 或 project_id")

    with session_scope() as s:
        # pending（从未查）+ unknown（查过没结论，新 Provider/缓存可再试）都重查；
        # 人工回填的行由 auto_verify_row 的 manual 守卫拦截，不会被覆盖。
        q = select(CertificateVerification).where(
            CertificateVerification.status.in_(("pending", "unknown")),
            CertificateVerification.stale.is_(False),
        )
        if bidder_id is not None:
            q = q.where(CertificateVerification.bidder_id == int(bidder_id))
        if project_id is not None:
            q = q.where(CertificateVerification.project_id == str(project_id))
        row_ids = [r.id for r in s.execute(q.order_by(CertificateVerification.id)).scalars()]

    ctx.start(total=max(len(row_ids), 1), message=f"自动核验 {len(row_ids)} 本证书")
    done = {"verified": 0, "skipped": 0, "unknown": 0}
    for rid in row_ids:
        ctx.advance(message=f"核验 #{rid}")
        change = auto_verify_row(rid)
        if change is None:
            done["skipped"] += 1
        elif change["status"] in ("verified_valid", "verified_invalid"):
            done["verified"] += 1
        elif change["status"] == "pending":
            done["skipped"] += 1  # 出网闸未放行，保持待核验转人工
        else:
            done["unknown"] += 1
    return {"total": len(row_ids), **done}
