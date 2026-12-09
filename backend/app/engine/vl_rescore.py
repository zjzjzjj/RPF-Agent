# -*- coding: utf-8 -*-
"""VL 事实 → score_count 重算适配器（2026-11-25 翻案通道收口）。

run160 实证：build_objective_plan 对 person_scope 业绩格（objective_fastpath
L145-149 显式 return None）与 count 型证书格（L171 兜底 None）无确定性算分
路径，VL 报的事实无人消费（no_deterministic_rescore）→ 误杀扩大。本模块从
merge_vl_facts 的派生 inventory 构造 score_count 输入重算——**只在
_maybe_vl_rescue 翻案通道生效**，主路径（build_objective_plan/score_objective/
fastpath_cell 定分语义、score_count 冻结分支）零改动。

红线：
- 判定只依据细则原文（required_artifacts 缺省时按 _verified_count 同口径合成）；
- 业主证明按条款明示的补证条件与人员、合同分别绑定；
- cert_section_present 三态直传（audit["cert_section_state"]，绝不传压扁 bool）；
- 确认缺判 0 不放宽（zero_reason 照 score_count 原语义透传）；
- 无法构造/重算失败 → 返 None，调用方维持 no_deterministic_rescore 放弃语义。
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from app import config
from app.engine.material_inventory import MaterialInventory
from app.engine.objective import (
    documented_project_type_state, normalize_cert, parse_required_artifacts, score_count,
)
from app.engine.objective_fastpath import FastPathResult, _cap, _rule_text

_PERSON_STATE_MAP = (("work_proof", "work_proof"),
                     ("experience_proof", "experience_proof"),
                     ("social_security", "social_security"),
                     ("cert_proof", "cert_proof"))


def _tri_max(a: bool | None, b: bool | None) -> bool | None:
    """三态取强（只升不降）：True > None > False。"""
    if a is True or b is True:
        return True
    if a is None or b is None:
        return None
    return False


def _infer_field(criterion: dict) -> str:
    params = dict(criterion.get("params") or {})
    field = str(params.get("field") or "")
    if field:
        return field
    try:
        from app.engine.objective import _infer_count_field

        return str(_infer_count_field(criterion) or "")
    except Exception:  # noqa: BLE001
        return ""


def _synthesize_requirements(scoring: dict) -> None:
    """required_artifacts 缺省时从规则文本合成（照 _verified_count 同口径）——
    截图硬闸/人员材料闸都读它，缺了会静默失效。"""
    required_evidence = str(scoring.get("required_evidence") or "").strip()
    if required_evidence:
        raw = str(scoring.get("required_artifacts_raw") or "").strip()
        scoring["required_artifacts_raw"] = "\n".join(dict.fromkeys(filter(None, (raw, required_evidence))))
        if not scoring.get("required_artifacts"):
            scoring["required_artifacts"] = required_evidence
    if str(scoring.get("required_artifacts") or ""):
        return
    rule_text = (str(scoring.get("description") or "")
                 + "\n" + str(scoring.get("source_quote") or ""))
    material_names = parse_required_artifacts(rule_text)
    if "【证明材料】" in rule_text or re.search(
            r"提供.{0,30}(?:合同|发票|验收|业主证明|社保)", rule_text):
        requirements = rule_text
    elif material_names:
        requirements = "、".join(material_names)
    else:
        return
    scoring["required_artifacts"] = requirements
    scoring["required_artifacts_raw"] = requirements


def _wrap(criterion: dict, result, extra_note: str = "") -> FastPathResult:
    score = _cap(Decimal(str(result.score or 0)), criterion)
    zero_reason = getattr(result, "zero_reason", None)
    unresolved = getattr(result, "unresolved", None)
    verified = getattr(result, "score_verified_only", None)
    unverified = bool(getattr(result, "unverified_counted", 0))
    detail = str(result.detail or "")
    if extra_note:
        detail += extra_note
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict=("pass" if score > 0 else
                 ("concern" if zero_reason not in (None, "confirmed_absent") else "fail")),
        facts={"detail": detail, "unverified_score_included": unverified and (verified is None or verified < score),
               "score_verified_only": str(verified) if verified is not None else None if unverified else str(score)},
        pages=[],
        zero_reason=zero_reason,
        confidence="medium",
        complete=not unresolved and not unverified,
    )


def rescore_from_merged_facts(
    criterion: dict, inventory: MaterialInventory,
) -> FastPathResult | None:
    """build_objective_plan 不适用的格（证书计数/人员业绩）从合并后 inventory
    构造 score_count 输入重算。返回 None = 无法构造/重算失败（安全态）。"""
    params = dict(criterion.get("params") or {})
    result = None
    if params.get("person_scope"):
        text = _rule_text(criterion) + str(criterion.get("name") or "")
        # 2026-11-30：c58「每提供一个案例得X分」类描述不含"业绩/类似项目"字面，
        # 旧门槛把这些人员业绩格挡在重算门外 → 放宽到案例/经验措辞。
        if any(k in text for k in ("业绩", "合同金额", "类似项目", "案例",
                                   "实施/服务经验", "项目经验", "类似系统")):
            result = _rescore_person_cases(criterion, inventory, params)
        else:
            return None  # 人员级证书格等：维持放弃（不硬算）
    elif _infer_field(criterion) in ("certificates", "cmmi"):
        result = _rescore_cert(criterion, inventory, params)
    else:
        return None
    return _suppress_confirmed_absence(result, inventory)


def _suppress_confirmed_absence(result, inventory: MaterialInventory):
    """A-2（2026-12-09，run1 诚道 c12 实证）：机器可见性不完备时不得判「确认缺失」。

    score_count 对 0 分一律标 confirmed_absent（objective.py:1394/1497/1528），
    而它只看得见文字页；扫描/补读页看不见 ≠ 材料不存在。确认缺会触发
    at_confirmed_zero 提前 break、跳过全部视觉核验——诚道 PDF p46
    「全国认证认可信息公共服务平台」ISO9001 查询截图（已内存渲染核验、有公章，
    文字层仅「第45页」）从未被看见即因此落 0（人工 3 分）。与
    material_inventory._block_pages_readable 同一原则。降级为未确认，
    交恢复链继续读。
    """
    if result is None or getattr(result, "zero_reason", None) != "confirmed_absent":
        return result
    if not _has_unverified_scan_pages(inventory):
        return result
    result.zero_reason = None
    result.verdict = "concern"
    result.complete = False
    return result


# ---------------------------------------------------------------------------
# 证书格（c44/c45：field=certificates / cmmi）

def _page_text_visible(text: str) -> bool:
    """去掉页码/页眉页脚后是否还有实质内容。

    扫描页的文字层常只剩「第45页」这类页码（run1 诚道 c12 的 p46 查询截图
    即如此），机器看不见页内图像里的材料；而 57 字的规则原文（测试6 夹具
    p92）是真内容，算看得见。阈值取实质字符而非字节数，避免把短而真的
    文本误判成没读到。
    """
    cleaned = re.sub(r"第?\s*\d+\s*页?", "", str(text or ""))
    cleaned = re.sub(r"\s+", "", cleaned)
    return len(cleaned) >= 5


def _has_unverified_scan_pages(inventory: MaterialInventory) -> bool:
    """是否存在机器没看见的页——有的话不得判「确认缺失」。

    与 material_inventory._block_pages_readable 同一原则：判「确认缺失」的
    可见性要求高于普通读取。三类算看不见：
    ① 明确未读/待视觉标记（unreadable / requires_vision / scan_unverified）；
    ② 补读回写页（supplemented）——OCR 文本可能漏识材料标题（run245 西川
       c16 62 页 supplemented 后仍把扫描三件套误判确认缺，人工计满）；
    ③ 文字层只剩页码/页眉且未 OCR 的图片型页（run1 诚道 c12 的 p46 查询
       截图即如此，文字层仅「第45页」）。

    两种情形**算看得见**，不得拒绝确认缺：
    - source=ocr 且已出字（测试6 浩鲸 c44 夹具 p66/76/91 是 OCR 读出的证书页）；
    - inventory.pages 为空（视觉事实直接驱动结论的路径，如 vl_fallback 的
      测试桩与 VL 已逐页观察后报「未提供」的场景）。
    """
    for page in (getattr(inventory, "pages", None) or []):
        if not isinstance(page, dict):
            continue
        if (page.get("unreadable") or page.get("requires_vision")
                or page.get("scan_unverified") or page.get("supplemented")):
            return True
        if str(page.get("source") or "text") == "ocr":
            continue  # OCR 已出字 = 机器看得见
        if not _page_text_visible(page.get("text")):
            return True
    return False


def _rescore_cert(criterion: dict, inventory: MaterialInventory,
                  params: dict) -> FastPathResult | None:
    from app.engine.material_inventory import (
        _is_platform_detail_page, platform_query_families,
        requires_platform_certificate_query,
    )

    facts = inventory.to_bid_facts()
    # cert_backing：记录级（VL 图上见到复印件=翻案 True）+ 文本期逐本定位，
    # 归一键三态只升不降
    backing: dict[str, bool | None] = {}
    for c in inventory.certs:
        key = c.normalized or normalize_cert(c.name)
        if key:
            backing[key] = _tri_max(backing[key], c.backing) if key in backing else c.backing
    for k, st in (inventory.cert_backing or {}).items():
        nk = normalize_cert(str(k))
        if nk:
            backing[nk] = _tri_max(backing[nk], st) if nk in backing else st
    # cert_section_present 三态直传：build_inventory 的 bool 是压扁值（None→False），
    # 用 audit 原三态 + VL has_query_screenshot 升级——截图三态语义原样
    # （False 清零/None 照计+疑/VL true 升级），不私自裁决争议格
    section_state: bool | None = (
        True if inventory.cert_section_present is True
        else inventory.audit.get("cert_section_state"))
    scoring = {
        **criterion,
        "cert_backing": backing,
        "cert_section_present": section_state,
        "verified_facts": {"vl_rescore": True},
    }
    missing_queries = False
    query_content_found = False
    if params.get("field") == "certificates" and requires_platform_certificate_query(criterion):
        rule = _rule_text(criterion)
        # A deterministic detail-page hit already established the query-page
        # family. OCR often drops the seal wording on image-only pages, so do
        # not discard that otherwise exact platform binding.
        needs_seal = bool(re.search(r"公章|盖章|签章", rule)) and section_state is not True
        queried = set(inventory.platform_query_certificates)
        query_pages_present = False
        pages_by_no = {int(p.get("page_no") or 0): str(p.get("text") or "")
                       for p in inventory.pages or []}
        for page in inventory.pages:
            page_text = str(page.get("text") or "")
            if re.search(r"详细评审索引表|评审索引|索引目录|投标文件目录", page_text[:400]):
                continue
            if _is_platform_detail_page(page_text):
                query_content_found = True
            if re.search(r"查询截图|查询结果|认证结果|证书查询", page_text) and not re.search(
                    r"须提供|不得分|未按要求|评分|评审|【证明材料】", page_text):
                # 截图常为纯图片页（OCR 无文字）：证书节内存在查询截图页且
                # 邻页出现 ISO 体系字样，即认定已提供查询截图（致成 p42 实证）。
                # 纯要求文本（"须提供…查询结果截图…不得分"）不是截图页。
                number = int(page.get("page_no") or 0)
                window = "".join(pages_by_no.get(n, "")
                                 for n in range(number - 2, number + 3))
                if re.search(r"ISO|质量管理体系|信息安全管理|信息技术服务|认证证书", window):
                    query_pages_present = True
            queried.update(platform_query_families(page_text, require_seal=needs_seal))
        query_content_found = query_content_found or bool(queried)

        def _is_cmmi(cert) -> bool:
            return normalize_cert(str(cert)) == "CMMI"

        iso_certs = [c for c in facts.certificates if not _is_cmmi(c)]
        cmmi_certs = [c for c in facts.certificates if _is_cmmi(c)]
        # 细则原文（测试1 c12）：CMMI 只需有效期内的证书复印件（1 分）；ISO
        # 体系认证「还需提供全国认证认可信息公共服务平台 cx.cnca.cn 查询结果
        # 截图并加盖公章，未按要求提供不得分」。人工评审情况说明实证（先进数通
        # c51「仅提供认证证书，未提供网站查询截图」→ ISO 项判 0，格值 1=CMMI）。
        # 2026-12-05 撤回 074d7db 的放宽——其「诚道仍得 3 分」系误引（诚道 c51=3
        # 并无该缺陷注记，注记属先进数通）。
        def _iso_query_ok(name: str) -> bool:
            # 2026-12-05 用户口径：查询截图页只要文档内有（query_content_found），
            # 或该证书族已被平台明细页绑定，即视为材料存在；不再要求逐本精确绑定。
            return name in queried or query_pages_present or query_content_found

        # backing None（扫描/未绑定）也计入（材料存在即计分）；False 才排除。
        kept_iso = [c for c in iso_certs
                    if backing.get(normalize_cert(str(c))) is not False
                    and _iso_query_ok(normalize_cert(str(c)))]
        kept_cmmi = [c for c in cmmi_certs if backing.get(normalize_cert(str(c))) is not False]
        missing_queries = (not query_pages_present and not query_content_found
                           and any(normalize_cert(str(cert)) not in queried
                                   for cert in iso_certs
                                   if backing.get(normalize_cert(str(cert))) is not False))
        facts.certificates = kept_iso + kept_cmmi
        scoring["cert_section_present"] = bool(queried) or query_pages_present
    if params.get("field") == "cmmi" and (params.get("cert_min_level") or params.get("cert_require_current")):
        from app.engine.material_inventory import maturity_certificate_details

        visual_records = [{
            "name": cert.name, "backing": cert.backing, "cert_level": cert.level,
            "valid_from": cert.valid_from, "valid_until": cert.valid_until,
            "appraisal_id": cert.appraisal_id,
            "appraisal_is_lookup": cert.appraisal_is_lookup,
            "document_id": cert.document_id,
            "page_no": page_no,
        } for cert in inventory.certs if normalize_cert(cert.name) == "CMMI"
            for page_no in cert.pages or [None]]
        scoring["certificate_details"] = maturity_certificate_details(inventory.pages, visual_records)
    _synthesize_requirements(scoring)
    try:
        result = score_count(scoring, params, facts)
    except Exception:  # noqa: BLE001 —— managed 档位混杂等：降级非 managed 重试
        try:
            scoring.pop("verified_facts", None)
            result = score_count(scoring, params, facts)
        except Exception:  # noqa: BLE001
            return None
    wrapped = _wrap(criterion, result)
    if scoring.get("certificate_details"):
        wrapped.facts["certificate_details"] = scoring["certificate_details"]
    if (missing_queries and not query_content_found and section_state is not None
            and wrapped.score == 0):
        # Full-text search found no real platform detail/query page. Titles,
        # requirement clauses, and locator hints are not proof pages, so this is
        # a final confirmed absence rather than another pending review.
        # （可见性不完备时由 rescore_from_merged_facts 统一降级，见 A-2。）
        wrapped.complete = True
        wrapped.verdict = "fail"
        wrapped.zero_reason = "confirmed_absent"
    elif missing_queries:
        wrapped.complete = False
    if ("截图" in scoring.get("required_artifacts_raw", "") and section_state is None
            and not requires_platform_certificate_query(criterion)):
        wrapped.complete = False
        wrapped.facts.update(unverified_score_included=True, score_verified_only=None)
    return wrapped


# ---------------------------------------------------------------------------
# person_scope 业绩格（c48/c49：项目负责人/驻场工程师业绩）

def _role_of(name: str, inventory: MaterialInventory) -> str | None:
    """人员归属→role：人员表行匹配（role 词经 _normalize_role）；无归属→None
    （交给 score_count 既有"退全部+疑问"/scope 过滤语义）。"""
    norm = "".join(str(name or "").split())
    if not norm:
        return None
    try:
        from app.engine.objective import _normalize_role
    except Exception:  # noqa: BLE001
        return None
    for p in inventory.persons or []:
        pname = "".join(str(p.name or "").split())
        if pname and (norm == pname or norm in pname or pname in norm):
            role = _normalize_role({"role": str(p.role or "")})
            if role:
                return role
    return None


def _case_from_record(rec, inventory: MaterialInventory,
                      factor_text: str, person=None, *, allow_owner: bool = False,
                      min_social_months: int | None = None, proof: dict | None = None) -> dict:
    case: dict[str, Any] = {
        "name": rec.name,
        "sanitized": "ok",           # 构造件默认 ok（AS 路只读值，不走 _sanitize_case）
        "case_source": "vl_rescore",
        "quote": rec.name,
    }
    if rec.amount_yuan is not None:
        case["amount_yuan"] = str(rec.amount_yuan)
    if rec.signed_date:
        case["sign_date"] = rec.signed_date
    if person is not None:
        proof = proof or {}
        case["person_name"] = person.name
        case["role"] = case.get("role") or "member"
        case["name_reflected"] = proof.get("name_reflected")
        case["work_proof"] = proof.get("work_proof")
        if allow_owner and proof.get("owner_proof") is True and (
                rec.materials_state.get("contract") is True or rec.materials.get("contract")):
            case["work_proof"] = True
            case["name_reflected"] = True
        if (case["work_proof"] is True and re.search(r"加盖投标人公章|复印件加盖公章", factor_text)
                and rec.materials_state.get("seal") is not True):
            case["work_proof"] = None
        case["experience_proof"] = proof.get("experience_proof")
        if min_social_months is not None:
            months = person.social_months
            if months is not None:
                case["social_security"] = months >= min_social_months
            elif proof.get("social_security") is True or person.social_security is True:
                case["social_security"] = True
            else:
                case["social_security"] = proof.get("social_security")
        else:
            case["social_security"] = proof.get("social_security", person.social_security)
    elif rec.person_names:
        case["name_reflected"] = True
        case["person_name"] = rec.person_names[0]
        for nm in rec.person_names:
            role = _role_of(nm, inventory)
            if role:
                case["role"] = role
                break
    # 类型闸（2026-12-01 R3 偏向给分）：None（无法确认）→ True 按类似项目
    # 计入 + 裁量注记；False（明确非同类）保持剔除（规则结论）。
    tstate = documented_project_type_state(rec.project_type, rec.name, factor_text)
    if tstate is None:
        case["type_eligible"] = True
        case["discretion_note"] = str(case.get("discretion_note") or "") + \
            "项目类型无法机器确认，按类似运维项目计入；"
    else:
        case["type_eligible"] = bool(tstate)
    # 人员材料三态：VL person_states 起点（overlay 稍后只升不降并入）
    if person is None:
        for vl_key, case_key in _PERSON_STATE_MAP:
            case[case_key] = (rec.person_states or {}).get(vl_key)
    # 项目级三态（_required_flags 点名合同/发票/验收时消费）
    for key in ("contract", "invoice", "acceptance"):
        st = (rec.materials_state or {}).get(key)
        if st is None and (rec.materials or {}).get(key):
            st = True
        case[key] = st
    # 细则「业主证明（或验收材料）」：业主证明/用户证明等同验收链材料。
    if case.get("acceptance") is not True and (rec.materials or {}).get("owner_proof"):
        case["acceptance"] = True
    return case


def _named_case_proofs(rec, inventory: MaterialInventory, allow_owner: bool) -> dict[str, dict]:
    from app.parsing.normalize import normalize_no_ws

    proofs = {name: dict(flags) for name, flags in rec.person_proofs.items()}
    for name in rec.person_names or []:
        target = proofs.setdefault(name, {})
        for source, target_key in _PERSON_STATE_MAP:
            value = (rec.person_states or {}).get(source)
            if value is not None:
                target[target_key] = value
        if rec.person_names:
            target.setdefault("name_reflected", True)
    project = normalize_no_ws(rec.name)
    if not allow_owner or len(project) < 8:
        return proofs
    for page in inventory.pages:
        text = str(page.get("text") or "")
        if not re.search(r"业主证明|用户证明", text[:250]) or not re.search(r"参与|担任|驻场|运维服务人员", text):
            continue
        if re.search(r"须提供|请提供|每[个项人].{0,15}得分", text):
            continue
        normalized = normalize_no_ws(text)
        if project not in normalized:
            continue
        for person in inventory.persons:
            name = normalize_no_ws(person.name).lower()
            if len(name) >= 2 and name in normalized.lower():
                proofs.setdefault(name, {})["owner_proof"] = True
    return proofs


def _reconcile_person_states(cases: list[dict], prior: list[dict]) -> None:
    """overlay 后与 VL 先验合并：VL True 一律翻 True（图上见到扫描件材料）；
    否则 overlay True→True、False→False、其余 None。"""
    for case, pre in zip(cases, prior):
        for _vl_key, case_key in _PERSON_STATE_MAP:
            vl = pre.get(case_key)
            ov = case.get(case_key)
            if vl is True or ov is True:
                case[case_key] = True
            elif ov is False:
                case[case_key] = False
            else:
                case[case_key] = None


def _apply_overlays(cases: list[dict], inventory: MaterialInventory,
                    scope: str) -> None:
    """确定性 overlay 补材料三态（scoring_service 同口径，只升不降）。

    红线：owner_proof/业主证明页不参与 work_proof 判定（输入侧剔除）——
    业主证明≠业绩证明（run160 人工口径：浩鲸/小河 c48"只提供业主证明"=0）。
    """
    try:
        from app.services.scoring_service import (
            _overlay_experience_proof, _overlay_leader_table_proof,
            _overlay_social_security, _overlay_work_proof,
        )
    except Exception:  # noqa: BLE001
        return
    pages = [(int(p.get("page_no") or 0), str(p.get("text") or ""),
              str(p.get("source") or "text")) for p in (inventory.pages or [])]
    if not pages:
        return
    excluded: set[int] = set()
    for rec in inventory.contracts or []:
        for p in (rec.materials or {}).get("owner_proof") or []:
            if p is not None:
                excluded.add(int(p))
    for p in inventory.pages or []:
        head = str(p.get("text") or "")[:120]
        if "业主证明" in head or "用户证明" in head:
            excluded.add(int(p.get("page_no") or 0))
    wp_pages = [t for t in pages if t[0] not in excluded]
    prior = [{k: c.get(k) for _vk, k in _PERSON_STATE_MAP} for c in cases]
    _overlay_work_proof(cases, wp_pages)
    _overlay_social_security(cases, pages)
    if scope == "leader":
        _overlay_experience_proof(cases, pages)
        _overlay_leader_table_proof(cases, pages)
    _reconcile_person_states(cases, prior)


def _relax_person_states(cases: list[dict]) -> int:
    """人员材料放宽口径（2026-11-25 用户拍板）：业绩证明可见（work_proof=True，
    其本身已要求人名归属）即计分；经验证明/社保有线索即计入+标疑问——
    None 补 True（线索=归属+业绩证明），**False（可读确认缺）保持阻计**（红线：
    确认缺判 0 不放宽）。返回放宽条数。"""
    relaxed = 0
    for case in cases:
        if case.get("work_proof") is not True:
            continue
        for key in ("experience_proof", "social_security", "name_reflected"):
            if case.get(key) is None:
                case[key] = True
                relaxed += 1
    return relaxed



_RE_CN_EXPERIENCE_YEARS = re.compile(
    r"十[余多]?年|十余年|1[0-9]\s*年(?:以上)?|(?:从事|工作|从业)[^。；]{0,12}?"
    r"([0-9]{1,2})\s*年"
)


def _person_social_state(person, inventory: MaterialInventory) -> bool | None:
    """人员社保三态（2026-12-05 用户口径）：True 近六个月在缴；False 确认缺；
    None 扫描/未绑定（计分并标注）。"""
    months = getattr(person, "social_months", None)
    if months is not None:
        try:
            return int(months) >= 6
        except (TypeError, ValueError):
            pass
    flag = getattr(person, "social_security", None)
    if flag is True:
        return True
    if flag is False:
        return False
    key = "".join(str(getattr(person, "name", "") or "").split())
    if not key:
        return False
    social_re = re.compile(r"社保|社会保险|养老保险|参保|缴费")
    for page in inventory.pages or []:
        text = str(page.get("text") or "")
        compact = "".join(text.split())
        if key in compact and social_re.search(compact):
            return True
    # 文档里有可读的社保材料但没绑定到此人 → 未核验（不是确认缺）
    if any(re.search(r"社保|社会保险|养老保险|参保缴费", str(p.get("text") or ""))
           for p in inventory.pages or []):
        return None
    return False


def _has_five_year_proof(name: str, pages: list[dict], person=None,
                         inventory: MaterialInventory | None = None) -> bool:
    """项目负责人「五年及以上工作经验」的证明材料（2026-11-30，对齐人工；
    2026-12-05 用户口径扩展）。

    认定：①劳动合同载明初次工作时间/起始年 ≥5 年；②「从事专业工作年限
    N 年」N≥5；③「N年以上工作经验证明」页含姓名；④社保缴费 ≥60 个月；
    ⑤情况表/简历载明工龄≥5 年（含中文“十多年/十余年”）且社保非确认缺；
    ⑥无固定期限劳动合同起始年 ≤ 当前−5。
    """
    key = "".join(str(name or "").split())
    if not key:
        return False
    social = _person_social_state(person, inventory) if person is not None and inventory is not None else None
    if person is not None:
        months = getattr(person, "social_months", None)
        if months is not None:
            try:
                if int(months) >= 60:
                    return True
            except (TypeError, ValueError):
                pass
        years = getattr(person, "years", None)
        if years is not None and social is not False:
            try:
                if float(years) >= 5:
                    # 严格口径：团队表/毕业时间推算的年限不是"五年工作经验
                    # 证明"（测试1 先进数通郑峪嘉 xls 30 年 → 人工 0）；只有
                    # 负责人表单/简历/社保/视觉事实才认。
                    source = str(getattr(person, "years_source", "") or "")
                    # social 只有逐人/单位社保材料读出来的 True 才算证明；
                    # _person_social_state 的“同页出现姓名+社保字样”兜底
                    # 会被负责人表单脚注（"需提供社保证明"）整页触发。
                    verified_social = (getattr(person, "social_security", None) is True
                                       or (getattr(person, "social_months", None) or 0) >= 60)
                    if (config.person_evidence_policy() != "strict"
                            or source in ("leader_form", "resume")
                            or verified_social):
                        return True
            except (TypeError, ValueError):
                pass
    now_year = date.today().year

    def _near_name(text: str, pattern: re.Pattern) -> re.Match | None:
        """证据短语须与姓名在同一行/邻近窗口——大表页的“工作年限”表头
        不能被页内任意一个人借用（2026-12-05 测试1 先进/诚道 c19 虚高）。"""
        positions = [m.start() for m in re.finditer(re.escape(key), text)]
        for match in pattern.finditer(text):
            if any(abs(match.start() - pos) <= 120 for pos in positions):
                return match
        return None

    for page in pages or []:
        text = "".join(str(page.get("text") or "").split())
        if key not in text:
            continue
        if "劳动合同" in text and "初次工作时间" in text:
            match = _near_name(text, re.compile(
                r"初次工作时间[^0-9]{0,20}((?:19|20)\d{2})"))
            if match and now_year - int(match.group(1)) >= 5:
                return True
        if "劳动合同" in text or "无固定期限" in text:
            match = _near_name(text, re.compile(r"((?:19|20)\d{2})\s*[年./-]"))
            if match and now_year - int(match.group(1)) >= 5:
                return True
        if "从事专业工作年限" in text or "工作年限" in text:
            match = _near_name(text, re.compile(
                r"(?:从事(?:专业)?工作年限|工作年限)[：:\s]*([0-9]{1,2})\s*年"))
            if match and int(match.group(1)) >= 5:
                return True
        if _near_name(text, re.compile(r"(?:5|五)年(?:及)?以上工作经验")):
            return True
        if social is not False and _near_name(text, _RE_CN_EXPERIENCE_YEARS):
            # 情况表/简历的“十多年/十余年/从事…12年”自述 + 社保非确认缺
            if re.search(r"简历|情况表|工作经历|项目经历|从事", text):
                return True
        # 负责人表单/简历列出「起始年-结束年」项目区间，且起始年距今 ≥5 年：
        # 用友吴丽君 p73（毕业 2009，项目 2018.07-2023.05）人工认定五年经验；
        # 只看区间，不拿出生/毕业年单独充数。
        if re.search(r"项目负责人情况表|简历|人员情况表", text):
            ranges = re.findall(
                r"((?:19|20)\d{2})\s*(?:[年.\-/]\s*\d{1,2}\s*月?)?\s*"
                r"[-—–~至]\s*(至今|(?:19|20)\d{2})", text)
            if ranges and min(int(start) for start, _end in ranges) <= now_year - 5:
                if config.person_evidence_policy() != "strict":
                    return True
                # 严格口径：历史项目区间须延续到近 8 年，才认当前仍具备
                # 五年经验（先进 2007-2013 不认；用友 2018-2023 认）。
                if any(end == "至今" or int(end) >= now_year - 8
                       for _start, end in ranges):
                    return True
    return False


def _project_fragments(project: str) -> list[str]:
    """项目名 → 用于证明页比对的特征片段（≥4 字，去年份与通用词）。"""
    norm = re.sub(r"[\s（）()：:\-—、，,。.“”\"'《》【】]+", "", str(project or ""))
    norm = re.sub(r"^20\d{2}(?:-20\d{2})?年?", "", norm)
    norm = re.sub(r"(?:项目|系统|平台|服务|合同|案例|实施|运维|建设|采购|集成|"
                  r"技术|开发|维护|升级|改造|使用|日常|工程)", "|", norm)
    frags = [frag for frag in norm.split("|") if len(frag) >= 4]
    if frags:
        return frags[:4]
    return [norm[:8]] if len(norm) >= 4 else []


def _member_project_evidence(person_name: str, project: str,
                             inventory: MaterialInventory) -> int | None:
    """团队成员某个项目经历是否有「反映姓名」的业绩证明（细则证明材料 2)）。

    证明页 = 业主证明/用户证明/项目经验证明/案例证明/人员清单/附件三/
    服务人员组成，且姓名与项目特征片段出现在同一页或相邻合同块内
    （诚道 p217 附件三 + p212 合同、龙即 p321 业主证明实证）。
    仅人员表描述、无任何业绩证明的（先进数通）返回 None → 不计分。
    """
    person = "".join(str(person_name or "").split())
    frags = _project_fragments(project)
    if not person or not frags:
        return None
    pages = list(inventory.pages or [])
    by_no = {int(p.get("page_no") or 0): str(p.get("text") or "") for p in pages}
    proof_mark = re.compile(
        r"业主证明|用户证明|使用证明|项目经验证明|案例证明|人员清单|附件[一二三]|"
        r"服务人员组成|项目人员|人员名单|业绩证明|服务证明|项目证明")
    project_re = re.compile("|".join(re.escape(frag) for frag in frags))

    def _compact(value: str) -> str:
        return re.sub(r"[\s（）()：:\-—、，,。.“”\"'《》【】]+", "", str(value or ""))

    for page in pages:
        text = str(page.get("text") or "")
        if person not in text or not proof_mark.search(text):
            continue
        number = int(page.get("page_no") or 0)
        window = _compact("".join(by_no.get(n, "") for n in range(number - 6, number + 7)))
        if project_re.search(window):
            return number
    try:
        from app.engine.material_inventory import _contract_name_overlap
    except Exception:  # noqa: BLE001
        _contract_name_overlap = None
    if _contract_name_overlap is not None:
        for rec in inventory.contracts or []:
            if not _contract_name_overlap(rec.name, project):
                continue
            for raw_no in (rec.pages or [])[:40]:
                try:
                    number = int(raw_no)
                except (TypeError, ValueError):
                    continue
                window = "".join(by_no.get(n, "") for n in range(number - 3, number + 4))
                if person in window:
                    return number
    return None


def _has_unreadable_evidence(inventory: MaterialInventory,
                             cases: list[dict] | None = None) -> bool:
    """格内是否存在机器读不了的候选证据页（严格口径下先送视觉/OCR 核验）。

    只影响“是否值得继续核验”，不直接给分：有不可读页 → 严格闸暂缓出 0，
    交恢复链；恢复链核验不到再按 0 收口。
    """
    candidates: set[int] = set()
    for case in cases or []:
        for key in ("page_hint", "table_page", "proof_page"):
            try:
                if case.get(key):
                    candidates.add(int(case[key]))
            except (TypeError, ValueError):
                continue
        for page in case.get("pages") or []:
            try:
                candidates.add(int(page))
            except (TypeError, ValueError):
                continue
    for page in inventory.pages or []:
        number = int(page.get("page_no") or 0)
        if candidates and number not in candidates:
            continue
        if (page.get("unreadable") or page.get("requires_vision")
                or page.get("scan_unverified") or page.get("supplemented")):
            return True
        text = re.sub(r"[\s\d第页、。．.,，]", "", str(page.get("text") or ""))
        source = str(page.get("source") or "text")
        if len(text) < 20 and source in ("text", "", "ocr", "ocr_img"):
            # 文本层只剩页码/页眉的整页扫描件；OCR 文本同样过短也视为未识别。
            if not candidates or number in candidates:
                return True
        if source in ("ocr", "ocr_img") and len(text) < 20:
            return True
    return False


def _rescore_person_cases(criterion: dict, inventory: MaterialInventory,
                          params: dict) -> FastPathResult | None:
    scope = str(params.get("person_scope") or "")
    factor_text = _rule_text(criterion)
    strict_members = scope == "member" and "驻场" in factor_text
    person_key = lambda value: "".join(str(value or "").split()).lower()
    leader_people = {
        person_key(person.name): person for person in inventory.persons
        if _role_of(person.name, inventory) == "leader"
        or re.search(r"项目负责人|项目经理|项目总监", str(person.role or ""))
    }
    if scope == "leader":
        people = leader_people
    elif scope == "member":
        # 团队人员 = 人员表中除项目负责人外的全部成员。旧实现按角色词
        # （驻场/工程师/…）过滤，把「远程技术服务人员」「二线支撑工程师」
        # 等正常团队角色整类丢掉（诚道/龙即 c59 人工 6 分的主要欠分源）。
        people = {
            person_key(person.name): person for person in inventory.persons
            if person_key(person.name) not in leader_people
        }
    else:
        people = {person_key(person.name): person for person in inventory.persons}
    min_months = re.search(r"(?:六|6)\s*个?\s*月", factor_text)
    # 规则文本驱动的严格闸：只对细则明文要求「五年及以上工作经验」的负责人格、
    # 明文要求「业绩证明反映人员姓名/另附业主证明」的成员格启用，避免把
    # 其它项目的宽口径人员格一并收紧。
    five_year_required = bool(re.search(
        r"(?:五|5)\s*年(?:及)?以上[^。；]{0,10}(?:工作)?经验", factor_text))
    name_proof_required = bool(re.search(
        r"(?:反映|体现)[^。；]{0,12}(?:姓名|人员)"
        r"|(?:人员|姓名)[^。；]{0,12}(?:反映|体现)", factor_text))
    allow_owner = bool(re.search(
        r"(?:无法反映|未反映|不能反映).{0,30}(?:业主|用户)证明"
        r"|(?:否则|或|另)[^。；]{0,20}(?:业主|用户)证明", factor_text))
    cases = []
    dropped_unverified: list[dict] = []
    person_proof_exists = any(
        rec.source == "person_proof" for rec in inventory.contracts
    )
    for rec in inventory.contracts:
        if person_proof_exists and rec.source != "person_proof":
            continue
        for name, proof in _named_case_proofs(rec, inventory, allow_owner).items():
            person = people.get(person_key(name))
            if person is None:
                continue
            case = _case_from_record(
                rec, inventory, factor_text, person, allow_owner=allow_owner,
            min_social_months=5 if min_months else None, proof=proof,
            )
            case["role"] = scope or case.get("role") or "member"
            if any(case.get(key) is not None
                   for key in ("name_reflected", "work_proof", "experience_proof")):
                cases.append(case)
    if config.person_table_rows_enabled():
        # 2026-11-30：人员表「项目经历」行 = 宽口径描述证据，构造行级案例。
        for person in people.values():
            for row in getattr(person, "project_rows", None) or []:
                row_name = str(row.get("name") or "").strip()
                if not row_name:
                    continue
                cases.append({
                    "name": row_name,
                    "person_name": person.name,
                    "role": scope or "member",
                    "quote": str(row.get("quote") or row_name),
                    "quote_source": "table_row",
                    "case_source": "person_table",
                    "description_evidence": True,
                    "sanitized": "ok",
                    "page_hint": row.get("page_no"),
                    "table_page": row.get("page_no"),
                })
    cases.sort(key=lambda row: (row.get("type_eligible") is False,
                                row.get("work_proof") is not True,
                                row.get("social_security") is not True))
    def _project_identity(value) -> str:
        compact = re.sub(r"\s+", "", str(value or "")).lower()
        compact = re.sub(r"^20\d{2}(?:-20\d{2})?年", "", compact)
        compact = re.sub(r"中烟工业有限责任公司", "", compact)
        for generic in ("服务", "项目", "合同", "系统"):
            compact = compact.replace(generic, "")
        return compact

    unique = {}
    proof_flags = ("name_reflected", "work_proof", "experience_proof", "social_security")
    for case in cases:
        key = (case.get("person_name"), _project_identity(case.get("name")))
        current = unique.get(key)
        if current is None:
            unique[key] = case
            continue
        current_score = sum(current.get(flag) is True for flag in proof_flags)
        case_score = sum(case.get(flag) is True for flag in proof_flags)
        if case_score > current_score:
            unique[key] = case
    cases = list(unique.values())
    policy = config.person_evidence_policy()
    person_by_name = {
        "".join(str(person.name or "").split()): person
        for person in inventory.persons or []
    }

    def _case_person(case):
        return person_by_name.get(
            "".join(str(case.get("person_name") or "").split()))

    def _leader_zero():
        from app.engine.objective import CountResult

        return CountResult(
            Decimal(0),
            "项目负责人未提供五年及以上工作经验的证明材料"
            "（劳动合同/工作年限声明/社保），细则计分条件未满足，按 0 分计入",
            False, zero_reason="rule_zero",
        )

    # 2026-11-30 run214（对齐人工评分）：项目负责人「五年及以上工作经验」
    # 须有证明材料（劳动合同/工作年限声明/社保）。无证明 → c58 终态 0。
    # 2026-12-05 用户口径：table_social 下情况表/简历+社保可认定；未核验
    # （None）计分并标注，只有确认缺（False）才不计。
    if (scope == "leader" and five_year_required
            and getattr(inventory, "personnel_table_found", False)
            and policy != "wide"):
        states = {
            key: _has_five_year_proof(person.name, inventory.pages, person, inventory)
            for key, person in person_by_name.items()
        }
        if policy == "strict":
            kept = [
                c for c in cases
                if states.get("".join(str(c.get("person_name") or "").split())) is True
            ]
            if cases and not kept:
                # 确认缺（无社保/社保确认缺、可读页完整）→ 规则 0；
                # 只是未核验（扫描/不可读）→ 暂计 0 并标注，不送视觉
                # （视觉会把负责人表单里的项目年份读成五年证明，先进数通
                # run249 c19 4/0 实证）。
                all_confirmed_absent = bool(inventory.persons) and all(
                    _person_social_state(person, inventory) is False
                    for person in inventory.persons
                )
                if all_confirmed_absent or not _has_unreadable_evidence(inventory, cases):
                    return _wrap(criterion, _leader_zero())
                from app.engine.objective import CountResult

                return _wrap(criterion, CountResult(
                    Decimal(0),
                    "项目负责人五年及以上工作经验证明未核验（扫描/不可读或"
                    "仅有团队表年限），暂计 0 分，待补读或人工核实",
                    False, zero_reason="material_unverified",
                ))
        else:
            kept = [
                c for c in cases
                if states.get("".join(str(c.get("person_name") or "").split())) is not False
            ]
            for c in kept:
                key = "".join(str(c.get("person_name") or "").split())
                if states.get(key) is None or key not in states:
                    note = str(c.get("material_note") or "")
                    c["material_note"] = (note + "；" if note else "") + "五年证明未核验"
            if cases and not kept:
                return _wrap(criterion, _leader_zero())
        cases = kept
    # 2026-11-30 run214（对齐人工评分）：团队成员案例须有反映姓名的业绩证明
    # （合同人员清单/业主证明/项目经验证明）。仅人员表「项目经历」描述、
    # 无业绩证明的案例不计分（先进数通 c59=0 人工实证）。
    # 2026-12-05 用户口径：table_social 下人员情况表项目经历 + 社保即可计入；
    # 社保确认缺且无姓名证明才不计。
    if (scope == "member" and name_proof_required
            and getattr(inventory, "personnel_table_found", False)
            and policy != "wide"):
        kept_cases = []
        for case in cases:
            if case.get("case_source") != "person_table":
                kept_cases.append(case)
                continue
            evidence_page = _member_project_evidence(
                str(case.get("person_name") or ""), str(case.get("name") or ""), inventory)
            if evidence_page is not None:
                case["name_reflected"] = True
                case["work_proof"] = True
                case["proof_page"] = evidence_page
                kept_cases.append(case)
                continue
            if policy == "strict":
                dropped_unverified.append(case)
                continue
            person = _case_person(case)
            social = _person_social_state(person, inventory) if person is not None else None
            if social is False:
                continue
            case["name_reflected"] = True
            case["work_proof"] = True
            case["person_table_social"] = True
            note = "合同未体现姓名，按人员情况表+社保计入"
            if social is None:
                note += "（社保未核验）"
            prev = str(case.get("material_note") or "")
            case["material_note"] = (prev + "；" if prev else "") + note
            kept_cases.append(case)
        cases = kept_cases
        if policy == "strict" and not cases:
            # 确认缺（社保确认缺/姓名证明明确不匹配）→ 规则 0；
            # 只是扫描/不可读未核验 → 暂计 0 标注，不送视觉（视觉对同一批
            # 扫描页会给出 0 或满分两个极端，run249 c20 实证）。
            all_confirmed_absent = bool(inventory.persons) and all(
                _person_social_state(person, inventory) is False
                for person in inventory.persons
            )
            if all_confirmed_absent or person_proof_exists:
                from app.engine.objective import CountResult

                return _wrap(criterion, CountResult(
                    Decimal(0),
                    "项目团队成员未提供能够反映人员姓名的类似项目业绩证明"
                    "（合同人员清单/业主证明/项目经验证明），细则计分条件未满足，按 0 分计入",
                    False, zero_reason="rule_zero",
                ))
            from app.engine.objective import CountResult

            return _wrap(criterion, CountResult(
                Decimal(0),
                "项目团队成员姓名证明材料未核验（合同/人员清单/业主证明为"
                "扫描或不可读页），暂计 0 分，待补读或人工核实",
                False, zero_reason="material_unverified",
            ))
        if not cases:
            all_confirmed_absent = bool(inventory.persons) and all(
                _person_social_state(person, inventory) is False
                for person in inventory.persons
            )
            # 业绩证明存在却反映不了本人员姓名 = 确认不匹配，仍按细则 0
            if all_confirmed_absent or person_proof_exists:
                from app.engine.objective import CountResult

                zero = CountResult(
                    Decimal(0),
                    "项目团队成员未提供能够反映人员姓名的类似项目业绩证明"
                    "（合同人员清单/业主证明/项目经验证明），细则计分条件未满足，按 0 分计入",
                    False, zero_reason="rule_zero",
                )
                return _wrap(criterion, zero)
            # 社保未核验/人员未知 → 交回恢复链，不锁 0
            return None
    per_case = _decimal_or_none(params.get("per_item"))
    person_max = re.search(r"每(?:人|名[^。；，]{0,10}?)[^。；，]{0,12}?最高(?:得|计)?\s*(\d+(?:\.\d+)?)\s*分",
                           factor_text)
    if person_max and per_case and per_case > 0 and not params.get("tiers"):
        maximum_cases = max(1, int(Decimal(person_max[1]) / per_case))
        candidates_by_person = {}
        for case in cases:
            candidates_by_person.setdefault(case.get("person_name"), []).append(case)
        cases = [case for rows in candidates_by_person.values() for case in rows[:maximum_cases]]
    cases = [c for c in cases if c.get("name")]
    if not cases:
        if (scope == "member" and name_proof_required
                and policy != "wide"
                and getattr(inventory, "personnel_table_found", False)):
            # 人员表已读出但无任何可计案例：strict 或全员社保确认缺 → 规则 0；
            # table_social 下社保未核验/人员未知 → 交恢复链，不锁 0。
            all_confirmed_absent = bool(inventory.persons) and all(
                _person_social_state(person, inventory) is False
                for person in inventory.persons
            )
            if policy == "strict" or all_confirmed_absent or person_proof_exists:
                from app.engine.objective import CountResult

                return _wrap(criterion, CountResult(
                    Decimal(0),
                    "项目团队人员情况表中未见类似项目经历（或未提供能够反映人员"
                    "姓名的业绩证明），细则计分条件未满足，按 0 分计入",
                    False, zero_reason="rule_zero",
                ))
        # 2026-11-30：cases 空不再确定性锁 confirmed_absent 0——人员页齐读也
        # 可能有未识别的经历描述；交回恢复链/VL/终态（技术缺页≠确认没有）。
        return None
    _apply_overlays(cases, inventory, scope)
    relaxed = 0
    if scope == "leader" and re.search(r"(?:六|6)\s*个?\s*月", factor_text):
        short_paid_leaders = {"".join(person.name.split()) for person in inventory.persons
                              if person.social_months_from_register and person.social_months is not None
                              and person.social_months < 5}
        for case in cases:
            name = "".join(str(case.get("person_name") or "").split())
            if name in short_paid_leaders:
                case["social_security"] = False
    # 金额档预滤（managed 金额档要求每案例有已核验金额，否则 raise）
    tiers = params.get("tiers") or []
    amount_tier = bool(tiers) and any(
        isinstance(t, dict) and t.get("min_amount_yuan") is not None for t in tiers)
    note = ""
    if policy == "strict" and dropped_unverified:
        note += (f"（{len(dropped_unverified)} 个案例姓名证明材料未核验，"
                 "未计入暂定分，待补读或人工核实）")
    if relaxed:
        note += (f"（{relaxed} 项经验证明/社保证明按放宽口径以线索计入并标疑问"
                 "（业绩证明可见+归属成立），需人工复核）")
    if amount_tier or _decimal_or_none(params.get("min_amount_yuan")):
        kept = [c for c in cases if c.get("amount_yuan") not in (None, "")]
        if len(kept) != len(cases):
            note = f"（{len(cases) - len(kept)} 个案例无可核验金额，按金额门槛剔除）"
        cases = kept
        if not cases:
            return None
    scoring = {
        **criterion,
        "verified_cases": cases,
        "verified_facts": {"vl_rescore": True},
    }
    _synthesize_requirements(scoring)
    try:
        result = score_count(scoring, params, inventory.to_bid_facts())
    except Exception:  # noqa: BLE001 —— managed 档位混杂/类型 raise：降级重试
        try:
            scoring.pop("verified_facts", None)
            result = score_count(scoring, params, inventory.to_bid_facts())
        except Exception:  # noqa: BLE001
            return None
    return _wrap(criterion, result, extra_note=note)


def _decimal_or_none(value) -> Decimal | None:
    try:
        if value in (None, ""):
            return None
        return Decimal(str(value))
    except Exception:  # noqa: BLE001
        return None
