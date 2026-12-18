"""规则包服务：草稿 → 确认 → 冻结 → 新版本 的状态机。

不变式（confirm/freeze 前置，全部确定性校验）：
- 无 error 级校验发现；
- 每条评分项 status = verified（needs_input/ambiguous/gap 必须先经人工处置）。
冻结后所有写入一律 409；修订 = 复制为新草稿版本（parent_version_id 指向旧版）。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    Criterion,
    CriterionCheck,
    CriterionLevel,
    DocNode,
    Document,
    EvidenceCitation,
    PackageValidation,
    PriceFormula,
    ReviewRecord,
    RulePackage,
    utcnow,
)
from app.db.session import session_scope
from app.deps import get_actor  # noqa: F401  （API 层使用）
from app.errors import Conflict, FrozenPackageError, NotFound, ValidationFailed
from app.evidence.verifier import verify_citation
from app import config
from app.rules import compiler
from app.rules.freeze import build_snapshot, content_hash


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------
def get_package(package_id: int) -> RulePackage:
    with session_scope() as s:
        pkg = s.get(RulePackage, package_id)
        if pkg is None:
            raise NotFound("规则包不存在")
        s.expunge(pkg)
        return pkg


def current_package(project_id: str) -> RulePackage | None:
    """项目当前生效的规则包（排除 superseded 旧版与 merge 辅助临时包）。"""
    with session_scope() as s:
        pkg = s.execute(
            select(RulePackage).where(
                RulePackage.project_id == project_id,
                RulePackage.status != "superseded",
                RulePackage.merge_target_id.is_(None),
            ).order_by(RulePackage.version.desc()).limit(1)
        ).scalar_one_or_none()
        if pkg is not None:
            s.expunge(pkg)
        return pkg


def current_template_package(project_id: str) -> RulePackage | None:
    """项目当前可合并的模板来源草稿包（origin='template' 且非 superseded）。"""
    with session_scope() as s:
        pkg = s.execute(
            select(RulePackage).where(
                RulePackage.project_id == project_id,
                RulePackage.origin == "template",
                RulePackage.status.in_(("draft", "confirmed")),
            ).order_by(RulePackage.version.desc()).limit(1)
        ).scalar_one_or_none()
        if pkg is not None:
            s.expunge(pkg)
        return pkg


def latest_frozen_package(project_id: str) -> RulePackage | None:
    """最新**冻结**版本（发起评分的默认输入）。

    不能拿 current_package：修订草稿会覆盖"最新版本"，而草稿不可用于评分。
    """
    with session_scope() as s:
        pkg = s.execute(
            select(RulePackage).where(
                RulePackage.project_id == project_id, RulePackage.status == "frozen"
            ).order_by(RulePackage.version.desc()).limit(1)
        ).scalar_one_or_none()
        if pkg is not None:
            s.expunge(pkg)
        return pkg


def edit_price_formula(
    package_id: int, patch: dict[str, Any], actor: str, reason: str
) -> PriceFormula:
    """人工补全/修正价格公式参数（抽取缺参时 confirm/freeze 会因校验阻断，这里是唯一出口）。"""
    if not reason.strip():
        raise ValidationFailed("修改价格公式必须填写理由（公式直接决定价格分）")
    allowed = {"formula_type", "benchmark_method", "trim_ratio", "k", "deduct_rate",
               "upper_bound", "lower_bound", "rounding", "exclude_invalid", "tax_basis",
               "params_json"}
    with session_scope() as s:
        pkg = _require_draft(package_id)
        # 优先修"仍在计分"的价格项；多价格项时不要再盲取第一行（可能是 retired）
        formula = s.execute(
            select(PriceFormula)
            .join(Criterion, Criterion.id == PriceFormula.criterion_id)
            .where(
                PriceFormula.package_id == package_id,
                Criterion.status != "retired",
            )
            .limit(1)
        ).scalar_one_or_none()
        if formula is None:
            formula = s.execute(
                select(PriceFormula).where(PriceFormula.package_id == package_id).limit(1)
            ).scalar_one_or_none()
        if formula is None:
            formula = PriceFormula(
                package_id=package_id, formula_type="benchmark_ratio", benchmark_method="average"
            )
            s.add(formula)
            s.flush()
        old = {k: str(getattr(formula, k)) for k in allowed}
        for key, value in patch.items():
            if key in allowed:
                setattr(formula, key, value)
        formula.confirmed_by = actor
        s.add(formula)
        s.add(
            ReviewRecord(
                subject_type="formula", subject_id=str(formula.id), action="edit",
                actor=actor, reason=reason,
                old_value_json=old,
                new_value_json={k: str(v) for k, v in patch.items() if k in allowed},
            )
        )
        s.flush()
        s.expunge(formula)
    compiler.run_validations(package_id)
    return formula


def list_criteria(package_id: int) -> list[Criterion]:
    with session_scope() as s:
        rows = s.execute(
            select(Criterion).where(Criterion.package_id == package_id).order_by(Criterion.sort_order)
        ).scalars().all()
        for r in rows:
            s.expunge(r)
        return list(rows)


def get_criterion(criterion_id: int) -> Criterion:
    with session_scope() as s:
        crit = s.get(Criterion, criterion_id)
        if crit is None:
            raise NotFound("评分项不存在")
        s.expunge(crit)
        return crit


def criterion_levels(criterion_id: int) -> list[CriterionLevel]:
    with session_scope() as s:
        rows = s.execute(
            select(CriterionLevel).where(CriterionLevel.criterion_id == criterion_id)
            .order_by(CriterionLevel.id)
        ).scalars().all()
        for r in rows:
            s.expunge(r)
        return list(rows)


def criterion_checks(criterion_id: int) -> list[CriterionCheck]:
    with session_scope() as s:
        rows = s.execute(
            select(CriterionCheck).where(CriterionCheck.criterion_id == criterion_id)
        ).scalars().all()
        for r in rows:
            s.expunge(r)
        return list(rows)


def get_price_formula(package_id: int) -> PriceFormula | None:
    with session_scope() as s:
        row = s.execute(
            select(PriceFormula).where(PriceFormula.package_id == package_id).limit(1)
        ).scalar_one_or_none()
        if row is not None:
            s.expunge(row)
        return row


def get_validations(package_id: int) -> list[PackageValidation]:
    with session_scope() as s:
        rows = s.execute(
            select(PackageValidation).where(PackageValidation.package_id == package_id)
            .order_by(PackageValidation.severity, PackageValidation.id)
        ).scalars().all()
        for r in rows:
            s.expunge(r)
        return list(rows)


def load_criteria_for_snapshot(s: Session, package_id: int) -> list[dict[str, Any]]:  # noqa: ANN001
    """把业务行组装成快照形状（校验器/冻结共用）。

    retired（人工判定"本项目无此项"）不进快照、不参与总分/权重校验（设计稿 §4.1）。
    """
    rows = s.execute(
        select(Criterion)
        .where(Criterion.package_id == package_id, Criterion.status != "retired")
        .order_by(Criterion.sort_order)
    ).scalars().all()
    level_rows = s.execute(
        select(CriterionLevel).order_by(CriterionLevel.id)
    ).scalars().all()
    check_rows = s.execute(select(CriterionCheck)).scalars().all()
    formula_rows = s.execute(
        select(PriceFormula).where(PriceFormula.package_id == package_id)
    ).scalars().all()

    levels_by_crit: dict[int, list[dict]] = {}
    for lv in level_rows:
        levels_by_crit.setdefault(lv.criterion_id, []).append(
            {"label": lv.level_label, "min": lv.score_min, "max": lv.score_max,
             "criteria": lv.description}
        )
    checks_by_crit: dict[int, CriterionCheck] = {c.criterion_id: c for c in check_rows}
    formula_by_crit: dict[int | None, dict] = {}
    for formula_row in formula_rows:
        formula_by_crit[formula_row.criterion_id] = {
            "formula_type": formula_row.formula_type,
            "benchmark_method": formula_row.benchmark_method,
            # 快照是评分的唯一输入：公式的**全部**参数都要带上，
            # 漏一个字段就会让偏离扣分型公式退化成"人人满分"。
            "k": formula_row.k,
            "trim_ratio": formula_row.trim_ratio,
            "deduct_rate": formula_row.deduct_rate,
            "upper_bound": formula_row.upper_bound,
            "lower_bound": formula_row.lower_bound,
            "rounding": formula_row.rounding,
            "exclude_invalid": formula_row.exclude_invalid,
            "tax_basis": formula_row.tax_basis,
            "params_json": formula_row.params_json or {},
        }

    out: list[dict[str, Any]] = []
    for c in rows:
        formula = formula_by_crit.get(c.id)
        if formula is None and c.category == "price":
            formula = formula_by_crit.get(None)
        check = checks_by_crit.get(c.id)
        out.append(
            {
                "id": c.id,  # 合并匹配（S1）用；冻结快照不写该字段
                "code": c.code,
                "category": c.category,
                "name": c.name,
                "description": c.description,
                "max_score": c.max_score,
                "weight": c.weight,
                "score_type": c.score_type,
                "is_veto": c.is_veto,
                "veto_consequence": c.veto_consequence,
                "required_evidence": c.required_evidence,
                "source_node_id": c.source_node_id,
                "source_page": c.source_page,
                "source_quote": c.source_quote,
                "status": c.status,
                "sort_order": c.sort_order,
                # 二轴制：文件"主/客观分"列值（显示口径单一来源，报告/前端消费）
                "score_column": c.score_column,
                "score_column_source": c.score_column_source,
                "origin": c.origin,
                "template_code": c.template_code,
                "template_hash": c.template_hash,
                "library_version": c.library_version,
                "p_source": c.p_source,
                "signoff": c.signoff_json,
                "override": c.override_json,
                "levels": levels_by_crit.get(c.id, []),
                "check_type": check.check_type if check else None,
                "params": check.params_json if check else {},
                "formula": formula,
            }
        )
    return out


# ---------------------------------------------------------------------------
# 草稿编辑（人工卡点 ①）
# ---------------------------------------------------------------------------
def _require_draft(package_id: int) -> RulePackage:
    """只有 draft 可编辑。

    confirmed 状态**不可编辑**：确认是评审准备阶段的责任点，确认后要改必须
    走 new_version（复制为新草稿）——否则"已确认"的语义会被静默破坏，
    且冻结时的校验清单可能与实际内容不符。
    """
    pkg = get_package(package_id)
    if pkg.status == "frozen":
        raise FrozenPackageError()
    if pkg.status == "superseded":
        raise Conflict("该版本已被新版本取代")
    if pkg.status == "confirmed":
        raise Conflict("规则包已确认，不可直接编辑；请先创建新版本（POST /versions）再修改")
    return pkg


def _record_edit(s: Session, crit: Criterion, field: str, old, new, actor: str, reason: str) -> None:  # noqa: ANN001
    edit = dict(crit.edit_json or {})
    edits = edit.get("edits", [])
    edits.append({"field": field, "old": str(old), "new": str(new), "by": actor,
                  "at": utcnow().isoformat(), "reason": reason})
    edit["edits"] = edits
    if "model_value" not in edit and old is not None:
        edit["model_value"] = {field: str(old)}
    crit.edit_json = edit


def edit_criterion(criterion_id: int, patch: dict[str, Any], actor: str, reason: str) -> Criterion:
    """人工修正评分项。保留模型原值，记录谁/何时/为什么。"""
    if not reason.strip():
        raise ValidationFailed("修改评分项必须填写理由")
    allowed = {"name", "description", "max_score", "weight", "category", "score_type",
               "is_veto", "veto_consequence", "required_evidence", "source_quote",
               "score_column"}
    with session_scope() as s:
        crit = s.get(Criterion, criterion_id)
        if crit is None:
            raise NotFound("评分项不存在")
        _require_draft(crit.package_id)
        s.add(
            ReviewRecord(
                subject_type="criterion", subject_id=str(criterion_id), action="edit",
                actor=actor, reason=reason,
                old_value_json={k: str(getattr(crit, k)) for k in patch if k in allowed},
                new_value_json={k: str(v) for k, v in patch.items() if k in allowed},
            )
        )
        quote_changed = False
        for key, value in patch.items():
            if key in allowed:
                old = getattr(crit, key)
                if key == "source_quote" and value != old:
                    quote_changed = True
                if key == "score_column":
                    # 二轴制：人工改列值=人工断言来自文件（留痕由 _record_edit 记）
                    crit.score_column_source = "file" if value else None
                setattr(crit, key, value)
                _record_edit(s, crit, key, old, value, actor, reason)
        # 类型与否决标记保持一致：改成非否决类型即不再是"否决项"，
        # 否则校验器会继续要求否决后果（误标「报价错误修正原则」的根因）。
        if crit.score_type != "veto" and crit.is_veto:
            crit.is_veto = False
            crit.veto_consequence = None
        elif crit.score_type == "veto" and not crit.is_veto:
            crit.is_veto = True
            crit.max_score = None
        crit.status = "verified"  # 人工处置过即视为已确认（理由已留痕）
        s.add(crit)
        s.flush()
        citation_id = None
        if quote_changed:
            # 引文被人工改正：同步到证据引用并重新核验，否则"无证据不评分"名存实亡
            # ——旧引文（模型抽短/抽错）核验不过，改了正文却不改证据，两者会长期不一致。
            cit = s.execute(
                select(EvidenceCitation).where(EvidenceCitation.criterion_id == criterion_id).limit(1)
            ).scalar_one_or_none()
            if cit is not None:
                cit.quote = crit.source_quote or ""
                cit.verified = False
                cit.verify_method = None
                s.add(cit)
                s.flush()
                citation_id = cit.id
        s.expunge(crit)
        package_id = crit.package_id
    if citation_id is not None:
        cit = verify_citation(citation_id)
        if cit is not None:
            with session_scope() as s:
                crit = s.get(Criterion, criterion_id)
                if crit is not None:
                    crit.source_page = cit.page_no
                    crit.source_node_id = compiler.find_node_for_quote(
                        cit.document_id or 0, cit.page_no, cit.quote or ""
                    )
                    s.add(crit)
    compiler.run_validations(package_id)
    return crit


def set_levels(criterion_id: int, levels: list[dict], actor: str, reason: str) -> Criterion:
    """人工设置/修正档位（歧义项的处置入口）。levels: [{label,min,max,criteria}]"""
    if not reason.strip():
        raise ValidationFailed("设置档位必须填写理由")
    with session_scope() as s:
        crit = s.get(Criterion, criterion_id)
        if crit is None:
            raise NotFound("评分项不存在")
        _require_draft(crit.package_id)
        s.add(
            ReviewRecord(
                subject_type="criterion", subject_id=str(criterion_id), action="set_levels",
                actor=actor, reason=reason,
                old_value_json={"levels": [str(l) for l in criterion_levels(criterion_id)]},
                new_value_json={"levels": [str(l) for l in levels]},
            )
        )
        from sqlalchemy import delete

        s.execute(delete(CriterionLevel).where(CriterionLevel.criterion_id == criterion_id))
        for lv in levels:
            s.add(
                CriterionLevel(
                    criterion_id=criterion_id,
                    level_label=lv["label"],
                    score_min=lv["min"],
                    score_max=lv["max"],
                    description=lv.get("criteria", ""),
                    source_quote=lv.get("quote"),
                )
            )
        if crit.status in ("ambiguous", "needs_input", "gap"):
            crit.status = "verified"
        s.add(crit)
        s.flush()
        s.expunge(crit)
        package_id = crit.package_id
    compiler.run_validations(package_id)
    return crit


def set_checks(criterion_id: int, patch: dict[str, Any], actor: str, reason: str) -> Criterion:
    """人工补全/修正客观项检查参数（check 层写入口）。

    背景（2026-12-18 测试10 run23 实证）：编译期模型给半截 params（per_missing 给了、
    per_negative 没给），check_infer 的确定性补全在 engine 已填时整段跳过，
    引擎对缺失系数按 0 执行——负偏离不扣分。此前无 HTTP 写入口可修。

    params 语义 = 键级合并：patch 显式键覆盖既有值，未提及键保留（补全，不整包替换）。
    check_type/field/on_fail 为整体替换（patch 给了才改）。
    """
    if not reason.strip():
        raise ValidationFailed("修改检查参数必须填写理由")
    on_fail = patch.get("on_fail")
    if on_fail is not None and on_fail not in ("pass", "recommend_reject", "need_human"):
        raise ValidationFailed(f"on_fail 取值非法：{on_fail}")
    with session_scope() as s:
        crit = s.get(Criterion, criterion_id)
        if crit is None:
            raise NotFound("评分项不存在")
        _require_draft(crit.package_id)
        check = s.execute(
            select(CriterionCheck).where(CriterionCheck.criterion_id == criterion_id)
        ).scalar_one_or_none()
        old_params = dict(check.params_json or {}) if check is not None else {}
        new_params = {**old_params, **(patch.get("params") or {})}
        old_view = {
            "check_type": check.check_type if check else None,
            "field": check.field if check else None,
            "on_fail": check.on_fail if check else None,
            "params": old_params,
        }
        new_view = {
            "check_type": patch.get("check_type") or (check.check_type if check else "count_at_least"),
            "field": patch.get("field") if patch.get("field") is not None else (check.field if check else None),
            "on_fail": on_fail or (check.on_fail if check else "need_human"),
            "params": new_params,
        }
        s.add(
            ReviewRecord(
                subject_type="criterion", subject_id=str(criterion_id), action="set_checks",
                actor=actor, reason=reason,
                old_value_json={"check": {k: str(v) for k, v in old_view.items()}},
                new_value_json={"check": {k: str(v) for k, v in new_view.items()}},
            )
        )
        if check is None:
            check = CriterionCheck(
                criterion_id=criterion_id,
                check_type=new_view["check_type"],
                field=new_view["field"],
                params_json=new_params,
                on_fail=new_view["on_fail"],
                source_quote=crit.source_quote,
            )
        else:
            if patch.get("check_type"):
                check.check_type = patch["check_type"]
            if patch.get("field") is not None:
                check.field = patch["field"]
            if on_fail:
                check.on_fail = on_fail
            check.params_json = new_params
        s.add(check)
        _record_edit(s, crit, "checks", str(old_view), str(new_view), actor, reason)
        crit.status = "verified"  # 人工处置过即视为已确认（理由已留痕）
        s.add(crit)
        s.flush()
        s.expunge(crit)
        package_id = crit.package_id
    compiler.run_validations(package_id)
    return crit


def accept_all_criteria(package_id: int, actor: str, reason: str) -> dict:
    """批量采纳：把所有非模板、未退役的条目置 verified 并逐条留痕。

    旧实现只处理已 verified 的条目，对 needs_input 完全无效（用户没有批量出口）。
    模板 needs_signoff 仍由 signoff_all_criteria 处理。
    """
    if not reason.strip():
        raise ValidationFailed("批量采纳必须填写理由")
    _require_draft(package_id)
    accepted = 0
    with session_scope() as s:
        crits = s.execute(
            select(Criterion).where(Criterion.package_id == package_id)
        ).scalars().all()
        for crit in crits:
            if crit.status == "retired":
                continue
            if crit.origin == "template" and crit.status == "needs_signoff":
                continue  # 模板兜底必须走签批
            old = crit.status
            crit.status = "verified"
            if old != "verified":
                crit.edit_json = {
                    **(crit.edit_json or {}),
                    "accepted_from_status": old,
                    "accepted_by": actor,
                    "accepted_at": utcnow().isoformat(),
                }
            accepted += 1
            s.add(crit)
            s.add(
                ReviewRecord(
                    subject_type="criterion", subject_id=str(crit.id), action="accept",
                    actor=actor, reason=reason,
                    old_value_json={"status": old},
                    new_value_json={"status": "verified"},
                )
            )
    compiler.run_validations(package_id)
    from app.services import audit_service

    audit_service.log(package_id, actor, "rules.accept_all", "package",
                      str(package_id), {"accepted": accepted, "reason": reason})
    return {"accepted": accepted}


def signoff_all_criteria(package_id: int, actor: str, reason: str) -> dict:
    """批量签批：对全部 origin=='template' 且 status=='needs_signoff' 条目执行签批。"""
    if not reason.strip():
        raise ValidationFailed("批量签批必须填写理由")
    _require_draft(package_id)
    signed = 0
    with session_scope() as s:
        crits = s.execute(
            select(Criterion).where(Criterion.package_id == package_id)
        ).scalars().all()
        for crit in crits:
            if crit.origin != "template" or crit.status != "needs_signoff":
                continue
            crit.status = "verified"
            crit.signoff_json = {
                "by": actor,
                "at": utcnow().isoformat(),
                "reason": reason,
            }
            s.add(crit)
            signed += 1
            s.add(
                ReviewRecord(
                    subject_type="criterion", subject_id=str(crit.id), action="signoff",
                    actor=actor, reason=reason,
                )
            )
    # 签批后必须重跑校验：否则页面继续显示旧的 TEMPLATE_FALLBACK_SIGNOFF 阻断
    compiler.run_validations(package_id)
    from app.services import audit_service

    audit_service.log(package_id, actor, "rules.signoff_all", "package",
                      str(package_id), {"signed_off": signed, "reason": reason})
    return {"signed_off": signed}


def accept_criterion(criterion_id: int, actor: str, reason: str) -> Criterion:
    """逐条确认：把 needs_input/ambiguous 等草稿条目置为 verified（留痕）。

    旧实现要求条目**已经是 verified**，而前端恰好在非 verified 时显示「确认」按钮，
    导致用户点了必然 422（真实项目 15 条 needs_input 无法收敛）。
    """
    if not reason.strip():
        raise ValidationFailed("确认必须填写理由")
    with session_scope() as s:
        crit = s.get(Criterion, criterion_id)
        if crit is None:
            raise NotFound("评分项不存在")
        _require_draft(crit.package_id)
        if crit.status == "retired":
            raise ValidationFailed("已退役的评分项不能确认")
        if crit.origin == "template" and crit.status == "needs_signoff":
            raise ValidationFailed("模板兜底条目请走签批流程（签批理由需单列）")
        old = crit.status
        crit.status = "verified"
        if old != "verified":
            crit.edit_json = {
                **(crit.edit_json or {}),
                "accepted_from_status": old,
                "accepted_by": actor,
                "accepted_at": utcnow().isoformat(),
            }
        s.add(crit)
        s.add(
            ReviewRecord(
                subject_type="criterion", subject_id=str(criterion_id), action="accept",
                actor=actor, reason=reason,
                old_value_json={"status": old},
                new_value_json={"status": "verified"},
            )
        )
        s.flush()
        s.expunge(crit)
        package_id = crit.package_id
    compiler.run_validations(package_id)
    return crit


def add_criterion(package_id: int, body: dict, actor: str, reason: str) -> Criterion:
    """人工新增评分项（编号 x1、x2…）。"""
    if not reason.strip():
        raise ValidationFailed("新增评分项必须填写理由（评审期不得擅自新增标准，须有依据）")
    with session_scope() as s:
        pkg = _require_draft(package_id)
        existing = s.execute(
            select(Criterion.code).where(Criterion.package_id == package_id)
        ).scalars().all()
        n = 1
        while f"x{n}" in existing:
            n += 1
        crit = Criterion(
            package_id=package_id,
            code=f"x{n}",
            category=body["category"],
            name=body["name"],
            description=body.get("description"),
            max_score=body.get("max_score"),
            weight=body.get("weight"),
            score_type=body["score_type"],
            is_veto=bool(body.get("is_veto")),
            veto_consequence=body.get("veto_consequence"),
            source_quote=body.get("source_quote"),
            source_node_id=body.get("source_node_id"),
            origin="manual",  # 人工新增：覆盖率/来源标签必须与招标文件抽取区分
            status="verified",
            sort_order=900 + n,
            # 二轴制：人工断言的"主/客观分"列值（来自评标文件 → file）
            score_column=body.get("score_column") or None,
            score_column_source=("file" if body.get("score_column") else None),
        )
        s.add(crit)
        s.flush()
        s.add(
            ReviewRecord(
                subject_type="criterion", subject_id=str(crit.id), action="add",
                actor=actor, reason=reason,
            )
        )
        s.expunge(crit)
        version = pkg.version
    compiler.run_validations(package_id)
    _touch_package_updated(package_id)
    return crit


def signoff_criterion(criterion_id: int, actor: str, reason: str) -> Criterion:
    """模板兜底条目签批（设计稿 §6.2）。

    仅对 origin='template' 且 status='needs_signoff' 生效；签批后 status → verified，
    origin 仍是 template，冻结包与报告中永远标注"模板兜底（已签批）"。
    """
    if not reason.strip():
        raise ValidationFailed("签批必须填写理由（模板兜底是 P5 来源，启用必须有依据）")
    with session_scope() as s:
        crit = s.get(Criterion, criterion_id)
        if crit is None:
            raise NotFound("评分项不存在")
        _require_draft(crit.package_id)
        if crit.origin != "template":
            raise ValidationFailed("只有模板条目（origin=template）需要签批")
        if crit.status != "needs_signoff":
            raise ValidationFailed(f"评分项状态为 {crit.status}，不能签批")
        crit.signoff_json = {"by": actor, "at": utcnow().isoformat(), "reason": reason}
        crit.status = "verified"
        s.add(crit)
        s.add(
            ReviewRecord(
                subject_type="criterion", subject_id=str(criterion_id), action="signoff",
                actor=actor, reason=reason,
                old_value_json={"status": "needs_signoff"},
                new_value_json={"status": "verified", "signoff": crit.signoff_json},
            )
        )
        s.flush()
        s.expunge(crit)
        package_id = crit.package_id
    compiler.run_validations(package_id)
    return crit


def retire_criterion(criterion_id: int, actor: str, reason: str) -> Criterion:
    """停用评分项（仅草稿）：退出快照、总分与权重校验，保留行与留痕。

    停用是"本项目不启用该条判据"，不是删除——恢复时按原状态回滚。
    """
    if not reason.strip():
        raise ValidationFailed("停用评分项必须填写理由")
    with session_scope() as s:
        crit = s.get(Criterion, criterion_id)
        if crit is None:
            raise NotFound("评分项不存在")
        _require_draft(crit.package_id)
        if crit.status == "retired":
            raise Conflict("该评分项已停用")
        old = crit.status
        edit = dict(crit.edit_json or {}) if isinstance(crit.edit_json, dict) else {}
        edit["retire"] = {
            "from_status": old,
            "by": actor,
            "at": utcnow().isoformat(),
            "reason": reason,
        }
        crit.edit_json = edit
        crit.status = "retired"
        s.add(crit)
        s.add(
            ReviewRecord(
                subject_type="criterion", subject_id=str(criterion_id), action="retire",
                actor=actor, reason=reason,
                old_value_json={"status": old},
                new_value_json={"status": "retired"},
            )
        )
        s.flush()
        s.expunge(crit)
        package_id = crit.package_id
    compiler.run_validations(package_id)
    _touch_package_updated(package_id)
    return crit


def restore_criterion(criterion_id: int, actor: str, reason: str) -> Criterion:
    """恢复被停用的评分项（仅草稿）：按停用前状态回滚。"""
    if not reason.strip():
        raise ValidationFailed("恢复评分项必须填写理由")
    with session_scope() as s:
        crit = s.get(Criterion, criterion_id)
        if crit is None:
            raise NotFound("评分项不存在")
        _require_draft(crit.package_id)
        if crit.status != "retired":
            raise ValidationFailed(f"评分项状态为 {crit.status}，无需恢复")
        edit = dict(crit.edit_json or {}) if isinstance(crit.edit_json, dict) else {}
        prior = (edit.get("retire") or {}).get("from_status")
        if not prior:
            # 兜底：模板条目未签批 → needs_signoff；其余回 verified
            prior = (
                "needs_signoff"
                if crit.origin == "template" and crit.signoff_json is None
                else "verified"
            )
        edit.pop("retire", None)
        crit.edit_json = edit or None
        crit.status = prior
        s.add(crit)
        s.add(
            ReviewRecord(
                subject_type="criterion", subject_id=str(criterion_id), action="restore",
                actor=actor, reason=reason,
                old_value_json={"status": "retired"},
                new_value_json={"status": prior},
            )
        )
        s.flush()
        s.expunge(crit)
        package_id = crit.package_id
    compiler.run_validations(package_id)
    _touch_package_updated(package_id)
    return crit


def coverage_report(package_id: int) -> dict:
    """覆盖率报告（设计稿 §6.3）：文档覆盖 / 模板兜底已签批 / 待签批 / 已退休 / 人工。"""
    with session_scope() as s:
        pkg = s.get(RulePackage, package_id)
        if pkg is None:
            raise NotFound("规则包不存在")
        rows = s.execute(
            select(Criterion).where(Criterion.package_id == package_id).order_by(Criterion.sort_order)
        ).scalars().all()

    def _bucket(c: Criterion) -> str:  # noqa: ANN001
        # retired 必须先判：否则 document/manual 来源的停用条目会被算进
        # document_backed/manual，覆盖率与"已停用"计数全部错位。
        if c.status == "retired":
            return "retired"
        if c.origin == "law":
            # 法律层（P0）：权威原文 + 法条核验，免签批，自成一桶
            return "law"
        if c.origin == "template":
            if c.signoff_json is not None:
                return "template_fallback_signed"
            return "template_fallback_pending"
        if c.origin == "manual":
            return "manual"
        return "document_backed"

    counts = {"document_backed": 0, "template_fallback_signed": 0,
              "template_fallback_pending": 0, "retired": 0, "manual": 0, "law": 0}
    by_category: dict[str, dict] = {}
    essential_uncovered: list[str] = []
    for c in rows:
        cat = by_category.setdefault(c.category, {
            "total": 0, "document_backed": 0, "template_fallback_signed": 0,
            "template_fallback_pending": 0, "retired": 0, "manual": 0, "law": 0})
        bucket = _bucket(c)
        counts[bucket] += 1
        cat["total"] += 1
        cat[bucket] += 1
        if bucket == "template_fallback_pending" and (
            c.is_veto or c.category in ("qualification", "compliance", "price")
        ):
            essential_uncovered.append(c.template_code or c.code)

    price_rows = [c for c in rows if c.category == "price"]
    price_covered = bool(price_rows) and all(
        c.origin != "template" or c.signoff_json is not None for c in price_rows
    )
    veto_rows = [c for c in rows if c.is_veto]
    veto_covered = sum(
        1 for c in veto_rows if c.origin != "template" or c.signoff_json is not None
    )
    return {
        "total": len(rows),
        **counts,
        "by_category": by_category,
        "essential_uncovered": essential_uncovered,
        "price_covered": price_covered,
        "veto_covered_ratio": round(veto_covered / len(veto_rows), 4) if veto_rows else 1.0,
    }


def _touch_package_updated(package_id: int) -> None:
    with session_scope() as s:
        pkg = s.get(RulePackage, package_id)
        if pkg is not None:
            pkg.updated_at = utcnow()


# ---------------------------------------------------------------------------
# 确认与冻结（人工卡点 ②；全自动模式下自动收敛阻断项）
# ---------------------------------------------------------------------------
def _auto_settle_blocking(package_id: int, actor: str) -> None:
    """全自动模式：把阻断 confirm/freeze 的非 verified 条目自动收敛并留痕。

    - needs_signoff（模板兜底）→ 补 signoff_json（等价人工签批的自动形态）；
    - 其余（needs_input/ambiguous/conflict…）→ 置 verified + edit_json 记录原状态。
    逐条写 ReviewRecord（actor="auto"），事后审计可完整还原"哪些项被自动采纳"。
    """
    with session_scope() as s:
        crits = s.execute(
            select(Criterion).where(Criterion.package_id == package_id)
        ).scalars().all()
        # 未识别的价格公式不自动收敛（2026-10-28）：解析器无法识别的形态
        # 落 PRICE_FORMULA_UNRECOGNIZED（error），auto 模式不得静默采纳，
        # 必须人工确认公式后才能冻结。
        from app.db.models import PriceFormula
        unres_formula_ids: set[int] = set()
        for pf in s.execute(select(PriceFormula)).scalars().all():
            if pf.criterion_id is not None and not str(pf.formula_type or "").strip():
                unres_formula_ids.add(pf.criterion_id)
        for c in crits:
            if c.status in ("verified", "retired"):
                continue
            if c.score_type == "formula" and c.id in unres_formula_ids:
                continue  # 价格公式未识别 → 保留原状态，不自动采纳
            old = c.status
            c.status = "verified"
            if c.origin == "template" and old == "needs_signoff":
                c.signoff_json = {
                    "by": actor,
                    "reason": "全自动模式：模板兜底条目自动签批",
                    "at": utcnow().isoformat(),
                }
            c.edit_json = {
                "auto_mode": True,
                "from_status": old,
                "reason": "全自动模式：阻断确认/冻结的条目自动采纳并留痕",
            }
            s.add(c)
            s.add(
                ReviewRecord(
                    subject_type="criterion", subject_id=str(c.id), action="edit",
                    actor=actor,
                    reason=f"全自动模式自动采纳（原状态 {old}）",
                    old_value_json={"status": old},
                    new_value_json={"status": "verified"},
                )
            )


def _repair_explicit_count_allocations(s: Session, package: RulePackage,
                                       active: list[Criterion], actor: str) -> int:
    """从原评分表恢复可逐字定位的子项分值，仅处理可编辑的规则包。"""
    from app.rules.check_infer import extract_tender_submission_date
    from app.rules.model import ExtractedCriterion
    from app.rules.reconcile import reconcile_explicit_count_allocations
    from app.rules.scoring_skeleton import extract_score_skeleton

    source = s.get(Document, package.source_document_id) if package.source_document_id else None
    if source is None or not str(source.stored_path).lower().endswith(".pdf"):
        return 0
    eligible = [
        c for c in active if c.origin == "document" and not c.is_veto
        and c.category in ("commercial", "technical") and c.score_type in ("match", "count", "subjective")
        and c.source_page and c.source_quote and len(c.name) <= 200
    ]
    if len(eligible) < 2:
        return 0
    tender_pages = compiler._load_tender_pages(source.id)
    skeleton = extract_score_skeleton(source.stored_path, tender_pages)
    if skeleton is None:
        return 0

    checks_by_id: dict[int, list[CriterionCheck]] = {}
    for check in s.scalars(select(CriterionCheck).where(
            CriterionCheck.criterion_id.in_([c.id for c in eligible]))):
        checks_by_id.setdefault(check.criterion_id, []).append(check)
    extracted = [
        ExtractedCriterion(
            code=c.code, name=c.name, category=c.category, score_type=c.score_type,
            max_score=c.max_score, description=c.description, required_evidence=c.required_evidence,
            quote=c.source_quote, page_hint=c.source_page,
            params=(checks_by_id[c.id][0].params_json or {}) if checks_by_id.get(c.id) else {},
        )
        for c in eligible
    ]
    repaired = 0
    reason = "按招标评分表原文校正独立子项的满分和计数规则"
    fields = ("max_score", "score_type", "description", "required_evidence")
    submission_date = extract_tender_submission_date(tender_pages)
    for group in reconcile_explicit_count_allocations(extracted, skeleton.rows, submission_date=submission_date):
        indexes = [part["criterion_index"] for part in group["allocations"]]
        if any(len(checks_by_id.get(eligible[i].id, [])) > 1 or any(
            edit.get("field") in (*fields, "source_quote")
            for edit in (eligible[i].edit_json or {}).get("edits", [])
        ) for i in indexes):
            continue
        for i in indexes:
            criterion, corrected = eligible[i], extracted[i]
            before = {field: getattr(criterion, field) for field in fields}
            after = {field: getattr(corrected, field) for field in fields}
            checks = checks_by_id.get(criterion.id, [])
            check = checks[0] if checks else None
            old_check = ({"check_type": check.check_type, "field": check.field,
                          "params": check.params_json} if check else None)
            new_check = {"check_type": corrected.check_type, "field": corrected.params.get("field"),
                         "params": corrected.params}
            if before == after and old_check == new_check:
                continue
            for field, value in after.items():
                setattr(criterion, field, value)
            if check is None:
                check = CriterionCheck(criterion_id=criterion.id, on_fail="need_human",
                                       source_quote=criterion.source_quote)
                s.add(check)
            check.check_type = corrected.check_type
            check.field = corrected.params.get("field")
            check.params_json = corrected.params
            s.add(ReviewRecord(
                subject_type="criterion", subject_id=str(criterion.id), action="edit",
                actor=actor, reason=reason,
                old_value_json={**before, "max_score": str(before["max_score"]), "check": old_check},
                new_value_json={**after, "max_score": str(after["max_score"]), "check": new_check},
            ))
            repaired += 1
    return repaired


def normalize_package(package_id: int, actor: str = "auto") -> dict[str, int]:
    """确定性自愈草稿包（幂等）。只改数据，不改 status（状态由 auto-settle/人工处置）。

    处理的都是"抽取/合并造成的结构化缺陷"：
    0. category 错标（商务→技术等）→ 按招标文件章节标题校正；
    1. 单独的【证明材料】块 → 折叠进同页 count 项并 retired；
    2. 表头/结论行（资格审查不通过…）→ retired；
    3. 不闭合档位 → 删除（让引擎按 description 在 0-满分评分）；
    4. 价格公式补 deviation_deduct + 扣分率/基准法（优先 source node 原文）；
    5. count 项补 max_items/min_amount_yuan/person_scope；
    6. score_type=veto 但 is_veto=false → 归一。
    """
    from app.rules import compiler
    from app.rules.category_map import apply_category_from_nodes

    stats = {
        "category_corrected": 0,
        "materials_folded": 0,
        "summary_retired": 0,
        "levels_dropped": 0,
        "price_repaired": 0,
        "count_repaired": 0,
        "count_allocations_repaired": 0,
        "veto_normalized": 0,
        "veto_consequence_filled": 0,
        "match_scored_fixed": 0,
        "weight_rows_retired": 0,
        "duplicates_pruned": 0,
        "max_filled": 0,
    }
    summary_names = {
        "资格审查不通过",
        "符合性审查不通过",
        "技术平均分未达到技术总分值",
    }

    with session_scope() as s:
        pkg = s.get(RulePackage, package_id)
        if pkg is None or pkg.status not in ("draft", "confirmed"):
            return stats

    # ⓪ 类别确定性校正（独立会话：内部要读 doc_nodes/doc_pages）
    stats["category_corrected"] = apply_category_from_nodes(package_id, actor)

    with session_scope() as s:
        pkg = s.get(RulePackage, package_id)
        if pkg is None or pkg.status not in ("draft", "confirmed"):
            return stats
        crits = s.execute(
            select(Criterion).where(Criterion.package_id == package_id)
        ).scalars().all()
        active = [c for c in crits if c.status != "retired"]

        if config.scoring_skeleton_enabled():
            stats["count_allocations_repaired"] = _repair_explicit_count_allocations(s, pkg, active, actor)

        def record(c: Criterion, reason: str) -> None:
            s.add(
                ReviewRecord(
                    subject_type="criterion", subject_id=str(c.id), action="edit",
                    actor=actor, reason=reason,
                )
            )

        # ① 证明材料块折叠
        for c in list(active):
            if c.origin not in ("template", "document"):
                continue
            text = f"{c.description or ''}\n{c.source_quote or ''}".strip()
            if not text.startswith("【证明材料】"):
                continue
            if c.score_type not in ("veto", "match") or c.is_veto:
                continue
            targets = [
                t for t in active
                if t.id != c.id
                and t.origin in ("template", "document")
                and t.score_type == "count"
                and compiler.material_block_applies(text, t.name)
                and (
                    c.source_page is None
                    or t.source_page is None
                    or abs(int(t.source_page) - int(c.source_page)) <= 1
                )
            ]
            for t in targets:
                existing = (t.required_evidence or "").strip()
                if text not in existing:
                    t.required_evidence = (
                        f"{existing}\n{text}".strip() if existing else text
                    )
                    s.add(t)
                    record(t, "自动修复：合并【证明材料】要求到计数项")
            c.status = "retired"
            s.add(c)
            record(c, "自动修复：【证明材料】块不是独立评分项，已并入计数项")
            stats["materials_folded"] += 1
            active.remove(c)

        # ② 表头/结论行
        for c in list(active):
            if c.origin in ("template", "document") and c.name.strip() in summary_names and not c.source_node_id:
                c.status = "retired"
                s.add(c)
                record(c, "自动修复：表头/结论行不是独立条款，已退役")
                stats["summary_retired"] += 1
                active.remove(c)

        # ②b match 带分值归正（"match 不带分值"硬不变式的数据侧，2026-11-18
        # 利群 7 条实证：match 不计分语义下分值永远兑现不了，Σ 恒缺此分）。
        # 明示形态可判 → 归正 score_type + 计分参数（缺 check 补建）；
        # 形态判不出不猜——MATCH_WITH_SCORE 校验阻断交人工。
        from app.rules.check_infer import classify_scoring_form

        for c in list(active):
            if (
                c.origin not in ("template", "document")
                or c.score_type != "match"
                or c.is_veto
                or c.max_score is None
                or c.max_score <= 0
            ):
                continue
            form = classify_scoring_form(
                f"{c.name}\n{c.description or ''}\n{c.source_quote or ''}")
            if form is None:
                continue
            kind, params = form
            if kind == "all_or_nothing":
                new_type, params = "subjective", {
                    "_subjectivity_hint": "objective",
                    "_objective_form": "all_or_nothing",
                }
            else:
                new_type, params = "count", {**params, "_objective_form": kind}
            c.score_type = new_type
            s.add(c)
            check = s.execute(
                select(CriterionCheck).where(CriterionCheck.criterion_id == c.id)
            ).scalar_one_or_none()
            merged = dict(check.params_json or {}) if check is not None else {}
            for k, v in params.items():
                merged.setdefault(k, v)  # 既有显式参数优先
            if check is None:
                check = CriterionCheck(
                    criterion_id=c.id,
                    check_type="human_only" if new_type == "subjective" else "count_at_least",
                    field=merged.get("field") if isinstance(merged.get("field"), str) else None,
                    params_json=merged,
                    on_fail="need_human",
                    source_quote=c.source_quote,
                )
            else:
                check.params_json = merged
                if check.field is None and isinstance(merged.get("field"), str):
                    check.field = merged["field"]
            s.add(check)
            record(c, "自动修复：判断项不得带分值，已按细则形态归正为计分项")
            stats["match_scored_fixed"] += 1

        # ②c 权重表假项退役（利群 p125「产品名 10分」实证）：quote 空 + 权重表
        # 上下文 + 无计分语言 → 权重声明行不是评分项。与 compiler 抽取期剪枝
        # 同源判定（is_weight_table_item）；页文本按需加载（有候选才读）。
        from app.rules.check_infer import is_weight_table_item

        candidates = [
            c for c in list(active)
            if c.origin in ("template", "document") and not (c.source_quote or "").strip()
        ]
        if candidates and pkg.source_document_id:
            from app.db.models import DocumentPage

            pages_by_no = {
                p.page_no: (p.text or "")
                for p in s.execute(
                    select(DocumentPage).where(
                        DocumentPage.document_id == pkg.source_document_id)
                ).scalars()
            }
            for c in candidates:
                if is_weight_table_item(c.name, c.description or "", c.source_quote, pages_by_no):
                    c.status = "retired"
                    s.add(c)
                    record(c, "自动修复：权重表/加权表数据行不是评分项，已退役")
                    stats["weight_rows_retired"] += 1
                    active.remove(c)

        # ③ 不闭合档位
        from app.rules.validators import _check_level_closure

        for c in active:
            if c.score_type != "subjective" or c.origin not in ("template", "document"):
                continue
            levels = s.execute(
                select(CriterionLevel).where(CriterionLevel.criterion_id == c.id)
            ).scalars().all()
            if not levels:
                continue
            snap_levels = [
                {"label": lv.level_label, "min": lv.score_min, "max": lv.score_max,
                 "criteria": lv.description}
                for lv in levels
            ]
            findings = _check_level_closure({
                "code": c.code, "name": c.name, "score_type": "subjective",
                "levels": snap_levels, "max_score": c.max_score,
            })
            if not any(f.severity == "error" for f in findings):
                continue
            for lv in levels:
                s.delete(lv)
            c.edit_json = {
                **(c.edit_json or {}),
                "auto_dropped_levels": {
                    "reason": "档位未闭合覆盖 0-满分，改按 description 综合评分",
                    "by": actor,
                    "at": utcnow().isoformat(),
                },
            }
            s.add(c)
            record(c, "自动修复：删除不闭合档位（原文未给出完整档位表）")
            stats["levels_dropped"] += 1

        # ④ 价格公式
        for c in active:
            if c.category != "price" or c.origin not in ("template", "document"):
                continue
            formula = s.execute(
                select(PriceFormula).where(
                    PriceFormula.package_id == package_id,
                    PriceFormula.criterion_id == c.id,
                )
            ).scalar_one_or_none()
            if formula is None:
                # 兼容旧包的 criterion_id=NULL 单行
                formula = s.execute(
                    select(PriceFormula).where(
                        PriceFormula.package_id == package_id,
                        PriceFormula.criterion_id.is_(None),
                    )
                ).scalar_one_or_none()
                if formula is not None:
                    formula.criterion_id = c.id
            if formula is None:
                formula = PriceFormula(
                    package_id=package_id,
                    criterion_id=c.id,
                    formula_type="benchmark_ratio",
                    benchmark_method="average",
                )
                s.add(formula)
                s.flush()

            texts = [c.description or "", c.source_quote or ""]
            if c.source_node_id and pkg.source_document_id:
                node = s.execute(
                    select(DocNode).where(
                        DocNode.document_id == pkg.source_document_id,
                        DocNode.node_id == c.source_node_id,
                    )
                ).scalar_one_or_none()
                if node is not None:
                    texts.append(node.text or "")
            parsed = compiler.parse_price_formula_text("\n".join(texts))
            changed_formula = False
            if parsed:
                # 2026-10-28：不再硬编码 deviation_deduct——解析器已给出真实
                # formula_type（deviation_deduct 或 benchmark_ratio），硬编码会把
                # benchmark_ratio 型误改写成 deviation_deduct 且无扣分率，
                # confirm 时 PRICE_PARAMS_INCOMPLETE（test_merge 实证）。
                if parsed.get("formula_type"):
                    formula.formula_type = parsed["formula_type"]
                if parsed.get("k") is not None:
                    formula.k = parsed["k"]
                ext = dict(formula.params_json or {})
                for key in ("deduct_rate_down", "deduct_rate_up"):
                    if parsed.get(key) is not None:
                        ext[key] = str(parsed[key])
                for key in ("trim_count", "trim_threshold", "trim_threshold_op"):
                    if parsed.get(key) is not None:
                        ext[key] = str(parsed[key])
                for key in ("trim_tiers", "special_rules", "benchmark_gate", "outlier_policy"):
                    if parsed.get(key) is not None:
                        ext.setdefault(key, parsed[key])
                # 公式原文段（P0-2，锚定在扣分句前后，长度已有界）：冻结前校验端据此比对执行参数
                source_window = compiler.formula_source_window("\n".join(texts))
                if source_window:
                    ext["_price_source"] = source_window
                formula.params_json = ext
                if parsed.get("benchmark_method"):
                    formula.benchmark_method = parsed["benchmark_method"]
                changed_formula = True
            else:
                # 从同项目同 template_code 的完整公式继承缺失字段
                inherited = _inherit_formula(s, pkg, c, formula)
                changed_formula = inherited
            if formula.upper_bound is None and c.max_score is not None:
                formula.upper_bound = c.max_score
                changed_formula = True
            if formula.lower_bound is None:
                formula.lower_bound = Decimal(0)
                changed_formula = True
            if formula.rounding is None:
                formula.rounding = 2
                changed_formula = True
            if changed_formula:
                s.add(formula)
                record(c, "自动修复：补齐价格公式参数（偏离扣分/基准法）")
                stats["price_repaired"] += 1

        # ⑤ count 参数
        for c in active:
            if c.score_type != "count" or c.origin not in ("template", "document"):
                continue
            check = s.execute(
                select(CriterionCheck).where(CriterionCheck.criterion_id == c.id)
            ).scalar_one_or_none()
            if check is None:
                check = CriterionCheck(
                    criterion_id=c.id,
                    check_type="count_at_least",
                    field=None,
                    params_json={},
                    on_fail="need_human",
                    source_quote=c.source_quote,
                )
                s.add(check)
                s.flush()
            params = dict(check.params_json or {})
            before = dict(params)
            # 与 compiler 落库同源的确定性推断（per_item/max_items/min_amount/
            # person_scope/field 全口径），只填缺失项
            from app.rules.check_infer import infer_count_params

            params = infer_count_params(
                {"name": c.name, "description": c.description,
                 "source_quote": c.source_quote, "required_evidence": c.required_evidence,
                 "max_score": c.max_score},
                params,
            )
            added = params != before
            if added:
                check.params_json = params
                if check.field is None and isinstance(params.get("field"), str):
                    check.field = params["field"]
                s.add(check)
                record(c, "自动修复：补齐计数参数（计分口径/最高项数/金额门槛/人员范围）")
                stats["count_repaired"] += 1

        # ⑤b match/veto 检查定义补全：缺 check 会让评分端落入「缺少可执行的检查
        # 定义」恒 need_human 死项（2026-10-26 run 54 c51/c57/c63 实证）
        for c in active:
            if c.score_type not in ("match", "veto") or c.origin not in ("template", "document"):
                continue
            check = s.execute(
                select(CriterionCheck).where(CriterionCheck.criterion_id == c.id)
            ).scalar_one_or_none()
            if check is not None and check.check_type:
                continue
            from app.rules.check_infer import infer_check

            gen = infer_check(
                {"name": c.name, "description": c.description, "source_quote": c.source_quote}
            )
            check_type, gen_params = gen if gen else ("human_only", {})
            if check is None:
                check = CriterionCheck(
                    criterion_id=c.id,
                    check_type=check_type,
                    field=None,
                    params_json=dict(gen_params),
                    on_fail="recommend_reject" if c.score_type == "veto" else "need_human",
                    source_quote=c.source_quote,
                )
            else:
                check.check_type = check_type
                merged = dict(gen_params)
                merged.update(check.params_json or {})
                check.params_json = merged
            s.add(check)
            record(c, f"自动修复：补全检查定义（{check_type}）")
            stats["count_repaired"] += 1

        # ⑥ is_veto 归一 + 否决后果补全
        for c in active:
            if c.origin not in ("template", "document"):
                continue
            text = f"{c.name or ''}\n{c.description or ''}\n{c.source_quote or ''}"
            # 报价修正/澄清类规则被误标成否决项：它没有否决语义，降级为判断项，
            # 否则会卡在 VETO_CONSEQUENCE_MISSING 且用户无从定义（2026-10-21 实证）
            if (
                c.score_type == "veto"
                and compiler.is_correction_rule(text)
                and not compiler.has_veto_word(text)
            ):
                c.score_type = "match"
                c.is_veto = False
                c.max_score = None
                c.veto_consequence = None
                s.add(c)
                record(
                    c,
                    "自动修复：「报价修正/澄清原则」不是否决条款，已降级为判断项（不计分、不否决）",
                )
                stats["veto_normalized"] += 1
                continue
            if c.score_type == "veto" and not c.is_veto:
                c.is_veto = True
                c.max_score = None
                s.add(c)
                record(c, "自动修复：score_type=veto 与 is_veto 不一致，已归一")
                stats["veto_normalized"] += 1
            if c.is_veto and not c.veto_consequence:
                c.veto_consequence = "disqualify"
                s.add(c)
                record(c, "自动修复：否决项缺少否决后果，按原文默认补「否决投标」")
                stats["veto_consequence_filled"] += 1

        # ⑥b 同分近重复条目裁剪（2026-12-04 测试2 Σ=104≠100 根因的存量自愈）：
        # LLM 改写行文本致覆盖判定失配 → 缺口补齐与 LLM 条目同指评分表同一行、
        # 同满分双条目。保守判定（同分+同类别+页距±1+内容近重复），保 LLM 条目
        # （名称语义化）退役生成条目（名称=组名+行文前缀拼接形态），同侧保先出；
        # ReviewRecord 留痕，幂等（retired 不在 active）。低于阈值不裁，留待
        # TOTAL_SCORE 阻断——「绝不静默删条目」只放行可证明的同分重复。
        #
        # 满分硬闸（2026-12-05 测试3 Σ=96 实证）：裁剪**只作为超满分重复的
        # 补救**——本轮裁剪后合计不得低于满分（100）。条目集已闭合（=100）时
        # 再删任何一条都会制造缺口（测试3 c27/c28 误裁 100→96）；确有真重复
        # 但裁掉即破满分的包，保留双条目并交给 TOTAL_SCORE 阻断人工。
        from app.rules.reconcile import (
            SCORING_TYPES,
            find_near_duplicate_pairs,
            merge_missing_fields,
        )

        _PACKAGE_TOTAL = Decimal("100")

        def _active_scoring_total() -> Decimal:
            total = Decimal(0)
            for c in active:
                if c.status == "retired" or getattr(c, "is_veto", False):
                    continue
                if getattr(c, "score_type", None) not in SCORING_TYPES:
                    continue
                if c.max_score is not None:
                    total += Decimal(str(c.max_score))
            return total

        retired_now: set[int] = set()
        scoring_total = _active_scoring_total()
        for kept_i, drop_i in find_near_duplicate_pairs(active):
            if kept_i in retired_now or drop_i in retired_now:
                continue  # 链式对（A-B、B-C）只裁一次，防误裁级联
            kept, dropped = active[kept_i], active[drop_i]
            drop_score = Decimal(str(dropped.max_score)) if dropped.max_score is not None else Decimal(0)
            if scoring_total - drop_score < _PACKAGE_TOTAL:
                continue  # 再裁必破满分——留待人工，不制造缺口
            merge_missing_fields(kept, dropped)
            dropped.status = "retired"
            s.add(dropped)
            s.add(kept)
            record(dropped, f"自动裁剪：与「{kept.name}」同分近重复（同覆盖评分表同一行且满分重复），保留名称语义化条目")
            stats["duplicates_pruned"] += 1
            retired_now.add(drop_i)
            if dropped.max_score is not None:
                scoring_total -= Decimal(str(dropped.max_score))

        # ⑥c 表外声明段全额重复裁剪（2026-12-10 测试1 Σ=150 存量自愈）：
        # LLM 把「3、报价部分（50 分）」跨页段抽成两条各独占 50 分的 price
        # 条目（引文分居 p98/99、内容不同文 → ⑥b 近重复不命中；又是表外段
        # 无骨架行映射 → 同行裁剪不适用），报价分被计两次。判据锚定 node
        # 声明分值（「（N 分）」）：同 node + max == 声明分值的计分条目 ≥2 =
        # 同一段分值被重复全额声明，保内容更全一方（带计价公式的长描述才是
        # 可执行评分依据）。声明分值解析不出的整组不裁——「计算准确性 25 +
        # 口径完整性 25」是价格合法拆分，留待 TOTAL_SCORE 阻断。保留条目仍
        # 是全额声明、段覆盖无缺口，不受 ⑥b 满分硬闸约束（该闸是防内容近
        # 重复误裁的防线，本判据锚定声明值，误裁面不同）。
        # ⑥c-2 续段归并（2026-12-10 测试4 c53 缺满分实证）：同 node 的
        # max=None 尾段切片（「采用直线插入法计算报价得分…」）不是独立计分
        # 项，被 MAX_SCORE_MISSING + PRICE_PARAMS_INCOMPLETE 双 error 阻断。
        # 并入全额条目（merge_fragment_into 文本追加，补充评分规则不丢）。
        from app.rules.reconcile import (
            find_claim_fragments,
            find_full_claim_duplicates,
            merge_fragment_into,
        )
        from app.rules.scoring_skeleton import _parse_group_total

        def _cascade_formula(kept: Criterion, dropped: Criterion) -> None:
            """退役条目的 PriceFormula 行搬给保留条目（无公式行时）或删除——
            get_price_formula 取单行，孤儿/双行并存时取数不确定。"""
            dropped_formulas = s.execute(
                select(PriceFormula).where(
                    PriceFormula.package_id == package_id,
                    PriceFormula.criterion_id == dropped.id,
                )
            ).scalars().all()
            for f in dropped_formulas:
                kept_has = s.execute(
                    select(PriceFormula).where(
                        PriceFormula.package_id == package_id,
                        PriceFormula.criterion_id == kept.id,
                    )
                ).scalar_one_or_none()
                if kept_has is None:
                    f.criterion_id = kept.id
                    s.add(f)
                else:
                    s.delete(f)

        price_groups: dict[str, list[int]] = {}
        for i, c in enumerate(active):
            if c.status == "retired" or i in retired_now or getattr(c, "is_veto", False):
                continue
            if getattr(c, "score_type", None) not in SCORING_TYPES:
                continue
            if c.source_node_id:
                price_groups.setdefault(c.source_node_id, []).append(i)
        for node_id, idxs in price_groups.items():
            node = None
            if pkg.source_document_id:
                node = s.execute(
                    select(DocNode).where(
                        DocNode.document_id == pkg.source_document_id,
                        DocNode.node_id == node_id,
                    )
                ).scalar_one_or_none()
            declared = _parse_group_total(node.text) if node is not None and node.text else None

            # ⑥c-3 声明段满分补全（2026-12-10 测试6 c46 缺满分实证）：段内唯一
            # 计分条目漏抽分值（LLM 只给描述没给 max，报价段 60 分全缺 →
            # MAX_SCORE_MISSING + PRICE_PARAMS_INCOMPLETE 双 error）→ 按 node
            # 明示声明值（「3、报价部分（60 分）」）补全。声明值是原文明示
            # （与骨架分值校正同口径，非猜分值）；组内另有计分条目时不补——
            # 那是子项拆分/续段切片形态（走 ⑥c/⑥c-2）。无声明值不补。
            scored_idx = [
                i for i in idxs
                if i not in retired_now
                and active[i].status != "retired"
                and getattr(active[i], "score_type", None) in SCORING_TYPES
                and not getattr(active[i], "is_veto", False)
            ]
            null_idx = [i for i in scored_idx if active[i].max_score is None]
            valued_idx = [i for i in scored_idx if active[i].max_score is not None]
            if declared is not None and null_idx and not valued_idx:
                for i in null_idx:
                    c = active[i]
                    c.max_score = declared
                    s.add(c)
                    record(c, f"自动补全：计分项漏抽满分，按声明段明示分值「{declared} 分」补齐")
                    stats["max_filled"] = stats.get("max_filled", 0) + 1

            if declared is None or len(idxs) < 2:
                continue  # 无声明分值不裁（防价格合法子项被误裁）
            if not (any(active[i].category == "price" or active[i].score_type == "formula"
                        for i in idxs)):
                continue
            anchor = [(node_id, node.text or "", declared)]
            items_sub = [active[i] for i in idxs]
            for keep_i, drop_i in find_full_claim_duplicates(items_sub, anchor):
                ki, di = idxs[keep_i], idxs[drop_i]
                if di in retired_now or ki in retired_now:
                    continue
                kept, dropped = active[ki], active[di]
                merge_missing_fields(kept, dropped)
                dropped.status = "retired"
                s.add(dropped)
                s.add(kept)
                record(dropped, f"自动裁剪：与「{kept.name}」同属一个表外声明段的全额重复（段声明 {declared} 分被多条同分条目重复声明），保留内容更全条目")
                stats["duplicates_pruned"] += 1
                retired_now.add(di)
                if dropped.max_score is not None:
                    scoring_total -= Decimal(str(dropped.max_score))
                _cascade_formula(kept, dropped)
            for keep_i, frag_i in find_claim_fragments(items_sub, anchor):
                ki, di = idxs[keep_i], idxs[frag_i]
                if di in retired_now or ki in retired_now or di == ki:
                    continue
                kept, dropped = active[ki], active[di]
                merge_fragment_into(kept, dropped)
                dropped.status = "retired"
                s.add(dropped)
                s.add(kept)
                record(dropped, f"自动归并：「{dropped.name}」是「{kept.name}」同一声明段的尾段切片（无分值声明，非独立计分项），文本已并入保留条目")
                stats["duplicates_pruned"] += 1
                retired_now.add(di)
                _cascade_formula(kept, dropped)

    # ⑦ 描述补全（独立会话；复用编译期的节点续行逻辑）
    compiler.enrich_descriptions_from_nodes(package_id)
    return stats


def _formula_complete(f: PriceFormula) -> bool:
    if not f.formula_type or not f.benchmark_method:
        return False
    ext = f.params_json or {}
    if f.formula_type == "deviation_deduct":
        return bool(f.deduct_rate or ext.get("deduct_rate_down") or ext.get("deduct_rate_up"))
    if f.formula_type in ("benchmark_ratio", "lowest_ratio"):
        return f.k is not None
    return True


def _inherit_formula(s: Session, pkg: RulePackage, crit: Criterion, dst: PriceFormula) -> bool:  # noqa: ANN001
    """从同项目同 template_code 的完整公式继承缺失参数。"""
    if not crit.template_code:
        return False
    rows = s.execute(
        select(PriceFormula)
        .join(Criterion, Criterion.id == PriceFormula.criterion_id)
        .join(RulePackage, RulePackage.id == PriceFormula.package_id)
        .where(
            RulePackage.project_id == pkg.project_id,
            RulePackage.id != pkg.id,
            Criterion.template_code == crit.template_code,
            Criterion.category == "price",
            Criterion.status != "retired",
        )
        .order_by(RulePackage.version.desc())
    ).scalars().all()
    changed = False
    for src in rows:
        if not _formula_complete(src):
            continue
        for field in ("formula_type", "benchmark_method", "trim_ratio", "k",
                      "deduct_rate", "upper_bound", "lower_bound", "rounding",
                      "exclude_invalid", "tax_basis"):
            if getattr(dst, field) is None and getattr(src, field) is not None:
                setattr(dst, field, getattr(src, field))
                changed = True
        if not (dst.params_json or {}) and src.params_json:
            dst.params_json = src.params_json
            changed = True
        break
    return changed



    crits = list_criteria(package_id)
    # retired（本项目无此项）不阻断：它已从快照/总分口径中排除
    return [
        f"{c.code} {c.name}（{c.status}）"
        for c in crits
        if c.status != "verified" and c.status != "retired"
    ]


def _blocking_items(package_id: int) -> list[str]:
    crits = list_criteria(package_id)
    # retired（本项目无此项）不阻断：它已从快照/总分口径中排除
    return [
        f"{c.code} {c.name}（{c.status}）"
        for c in crits
        if c.status != "verified" and c.status != "retired"
    ]


def confirm_package(package_id: int, actor: str) -> RulePackage:
    pkg = _require_draft(package_id)
    if config.auto_mode():
        # 先修数据（档位/公式/证明材料块），再收敛状态；只改数据不改 status
        normalize_package(package_id, actor)
        _auto_settle_blocking(package_id, actor)
    findings = compiler.run_validations(package_id)
    errors = [f for f in findings if f["severity"] == "error"]
    if errors:
        raise ValidationFailed("规则包存在校验错误，不能确认", blockers=errors)
    blocking = _blocking_items(package_id)
    if blocking:
        raise ValidationFailed("仍有未确认的评分项", blockers=[
            {"code": "ITEMS_UNCONFIRMED", "message": "、".join(blocking[:10])}])
    with session_scope() as s:
        pkg = s.get(RulePackage, package_id)
        pkg.status = "confirmed"
        pkg.confirmed_by = actor
        pkg.confirmed_at = utcnow()
        s.add(
            ReviewRecord(
                subject_type="package", subject_id=str(package_id), action="confirm",
                actor=actor, reason="确认规则草稿",
            )
        )
        s.flush()
        s.expunge(pkg)
        project_id = pkg.project_id
    from app.services import audit_service

    audit_service.log(project_id, actor, "rules.confirm", "package", str(package_id), {})
    return get_package(package_id)


def freeze_package(package_id: int, actor: str) -> RulePackage:
    """冻结：确认态 → 重跑校验（防"确认后被绕过"）→ 计算快照与哈希 → 之后只读。"""
    pkg = get_package(package_id)
    if pkg.status != "confirmed":
        raise ValidationFailed("只有已确认的规则包可以冻结")
    if config.auto_mode():
        normalize_package(package_id, actor)
        _auto_settle_blocking(package_id, actor)

    # 冻结是最后一道闸门：即使确认时校验通过，这里也必须重跑并清零 error
    findings = compiler.run_validations(package_id)
    errors = [f for f in findings if f["severity"] == "error"]
    if errors:
        raise ValidationFailed("冻结前校验未通过（确认后被修改或数据异常）", blockers=errors)
    blocking = _blocking_items(package_id)
    if blocking:
        raise ValidationFailed("仍有未确认的评分项", blockers=[
            {"code": "ITEMS_UNCONFIRMED", "message": "、".join(blocking[:10])}])

    with session_scope() as s:
        criteria = load_criteria_for_snapshot(s, package_id)
        pkg_row = s.get(RulePackage, package_id)
        snapshot = build_snapshot(
            {"project_id": pkg_row.project_id, "version": pkg_row.version,
             "status": "frozen", "total_max": 100,
             "origin": pkg_row.origin,
             "template_id": pkg_row.template_id,
             "template_hash": pkg_row.template_hash,
             "library_version": pkg_row.library_version},
            criteria,
        )
        pkg_row.snapshot_json = snapshot
        pkg_row.content_hash = content_hash(snapshot)
        pkg_row.status = "frozen"
        pkg_row.frozen_by = actor
        pkg_row.frozen_at = utcnow()
        s.add(
            ReviewRecord(
                subject_type="package", subject_id=str(package_id), action="freeze",
                actor=actor, reason="冻结规则包（此后只读）",
                new_value_json={"content_hash": pkg_row.content_hash},
            )
        )
        s.flush()
        s.expunge(pkg_row)
        project_id = pkg_row.project_id
        frozen_hash = pkg_row.content_hash

    # 同项目旧冻结版本标记为 superseded
    with session_scope() as s:
        for other in s.execute(
            select(RulePackage).where(
                RulePackage.project_id == project_id,
                RulePackage.status == "frozen",
                RulePackage.id != package_id,
            )
        ).scalars():
            other.status = "superseded"
            s.add(other)

    from app.services import audit_service

    audit_service.log(project_id, actor, "rules.freeze", "package", str(package_id),
                      {"content_hash": frozen_hash})
    return get_package(package_id)


def new_version(package_id: int, actor: str, reason: str) -> RulePackage:
    """复制为新草稿（冻结后的修订入口）。"""
    if not reason.strip():
        raise ValidationFailed("创建新版本必须填写理由")
    pkg = get_package(package_id)
    # 解冻语义：仅冻结包可派生新版本（前端「解冻并创建新版本」按钮即走此端点）。
    # draft 应直接编辑；confirmed 走 confirm→freeze 流；superseded 已被评价流水
    # 引用，不允许再派生（此前不设防是个边界漏洞，2026-10-13 收紧）。
    if pkg.status == "draft":
        raise Conflict("规则包已是草稿，可直接编辑，无需创建新版本")
    if pkg.status == "confirmed":
        raise Conflict("规则包已确认：请先冻结，再创建新版本")
    if pkg.status == "superseded":
        raise Conflict("该版本已被新版本取代，不能再次派生")
    with session_scope() as s:
        version = s.execute(
            select(RulePackage.version).where(RulePackage.project_id == pkg.project_id)
            .order_by(RulePackage.version.desc()).limit(1)
        ).scalar_one_or_none() or 0
        new_pkg = RulePackage(
            project_id=pkg.project_id,
            version=version + 1,
            status="draft",
            parent_version_id=package_id,
            source_document_id=pkg.source_document_id,
            # 规则库溯源字段落必须随版本链延续（此前不复制，模板/法律/合并包
            # 派生的新版本会退化成 origin="document"——2026-10-13 修掉）
            origin=pkg.origin,
            template_id=pkg.template_id,
            template_hash=pkg.template_hash,
            library_version=pkg.library_version,
            compiled_by=actor,
            model=pkg.model,
            created_by=actor,
        )
        s.add(new_pkg)
        s.flush()
        new_id = new_pkg.id
        for c in s.execute(
            select(Criterion).where(Criterion.package_id == package_id)
        ).scalars().all():
            new_cid = _copy_criterion(s, c, new_id)
            for lv in s.execute(
                select(CriterionLevel).where(CriterionLevel.criterion_id == c.id)
            ).scalars().all():
                s.add(
                    CriterionLevel(
                        criterion_id=new_cid, level_label=lv.level_label,
                        score_min=lv.score_min, score_max=lv.score_max,
                        description=lv.description, source_quote=lv.source_quote,
                        source_node_id=lv.source_node_id,
                    )
                )
            for ck in s.execute(
                select(CriterionCheck).where(CriterionCheck.criterion_id == c.id)
            ).scalars().all():
                s.add(
                    CriterionCheck(
                        criterion_id=new_cid, check_type=ck.check_type, field=ck.field,
                        params_json=ck.params_json, expected=ck.expected,
                        on_fail=ck.on_fail, source_quote=ck.source_quote,
                    )
                )
            formula = s.execute(
                select(PriceFormula).where(
                    PriceFormula.package_id == package_id, PriceFormula.criterion_id == c.id
                )
            ).scalar_one_or_none()
            if formula is not None:
                s.add(
                    PriceFormula(
                        package_id=new_id, criterion_id=new_cid,
                        formula_type=formula.formula_type,
                        benchmark_method=formula.benchmark_method,
                        trim_ratio=formula.trim_ratio, k=formula.k,
                        deduct_rate=formula.deduct_rate,
                        upper_bound=formula.upper_bound, lower_bound=formula.lower_bound,
                        rounding=formula.rounding, exclude_invalid=formula.exclude_invalid,
                        tax_basis=formula.tax_basis, params_json=formula.params_json,
                        source_node_id=formula.source_node_id,
                        source_quote=formula.source_quote,
                        confirmed_by=formula.confirmed_by,
                    )
                )
        s.add(
            ReviewRecord(
                subject_type="package", subject_id=str(new_id), action="new_version",
                actor=actor, reason=reason,
                old_value_json={"parent": package_id},
            )
        )
        s.expunge(new_pkg)
        project_id = new_pkg.project_id
    from app.services import audit_service

    audit_service.log(project_id, actor, "rules.new_version", "package", str(new_id),
                      {"parent": package_id})
    return new_pkg


_CRIT_FIELDS = (
    "code", "category", "name", "description", "max_score", "weight", "score_type",
    "is_veto", "veto_consequence", "required_evidence", "source_node_id", "source_page",
    "source_quote", "status", "origin", "template_code", "template_hash", "library_version",
    "override_json", "signoff_json", "p_source", "edit_json", "confidence", "sort_order",
    "score_column", "score_column_source",
)


def _copy_criterion(s: Session, source: Criterion, new_package_id: int) -> int:  # noqa: ANN001
    new_c = Criterion(package_id=new_package_id, **{f: getattr(source, f) for f in _CRIT_FIELDS})
    s.add(new_c)
    s.flush()
    return new_c.id


def list_versions(project_id: str) -> list[RulePackage]:
    with session_scope() as s:
        rows = s.execute(
            select(RulePackage).where(RulePackage.project_id == project_id)
            .order_by(RulePackage.version)
        ).scalars().all()
        for r in rows:
            s.expunge(r)
        return list(rows)


def diff_versions(package_id: int, against_id: int) -> dict:
    """两个版本的评分项差异（按 code 对齐）。"""
    a = {c.code: c for c in list_criteria(package_id)}
    b = {c.code: c for c in list_criteria(against_id)}

    def _brief(c: Criterion) -> dict:
        return {"name": c.name, "max_score": str(c.max_score) if c.max_score else None,
                "score_type": c.score_type, "status": c.status}

    changed = []
    for code in sorted(set(a) & set(b)):
        if _brief(a[code]) != _brief(b[code]):
            changed.append({"code": code, "from": _brief(b[code]), "to": _brief(a[code])})
    return {
        "added": [{"code": c, **_brief(a[c])} for c in sorted(set(a) - set(b))],
        "removed": [{"code": c, **_brief(b[c])} for c in sorted(set(b) - set(a))],
        "changed": changed,
    }


def freeze_info(pkg: RulePackage) -> dict:
    return {
        "package_id": pkg.id,
        "version": pkg.version,
        "status": pkg.status,
        "content_hash": pkg.content_hash,
        "frozen_at": pkg.frozen_at.isoformat() if pkg.frozen_at else None,
        "frozen_by": pkg.frozen_by,
    }


def now_iso() -> str:
    return datetime.now().isoformat()
