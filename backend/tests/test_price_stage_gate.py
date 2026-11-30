"""_price_stage 门槛读数口径（run 119 诊断修复，2026-11-16）。

价格门槛（如"技术得分≥70%才进最佳报价值计算"）必须读**已定格**的上游分数
（含收尾暂定兜底分）；只有真正没有分数（未评/读取故障未定分）才按"未剔除"
暂定处理。旧实现按 worker 完成集判断，收尾兜底格被误判"分数未完成"→ 整体
放弃门槛、基准价算错（run 119 实证）。
"""
from __future__ import annotations

import hashlib
from decimal import Decimal

from sqlalchemy import select

from app.db.models import (
    Bidder, Criterion, Document, DocumentPage, EvaluationRun, Project,
    RulePackage, ScoreRecord,
)
from app.db.session import session_scope
from app.services import automatic_scoring_service as scoring


def _fallback_row(run_id, bid_id, crit_id, value="0"):
    fallback = {"kind": "provisional_zero", "value": value, "basis": "machine_fallback",
                "reason": "自动评审未产生有效结论", "score_type": "subjective"}
    return ScoreRecord(
        run_id=run_id, bidder_id=bid_id, criterion_id=crit_id,
        final_score=Decimal(value), machine_score=Decimal(value),
        machine_status="concern", review_status="auto_confirmed",
        ai_reasoning="自动评审未产生有效结论，按暂定 0 分兜底（非证据结论）",
        ai_raw_json={"auto_review": {"state": "completed", "basis": "fallback",
                                     "reasoning": "暂定兜底", "fallback": fallback}},
        warnings_json=[{"message": "暂定兜底", "fallback_score": fallback}],
    )


def _real_row(run_id, bid_id, crit_id, value):
    return ScoreRecord(
        run_id=run_id, bidder_id=bid_id, criterion_id=crit_id,
        final_score=Decimal(value), machine_score=Decimal(value),
        machine_status="pass", review_status="auto_confirmed",
        ai_reasoning="证据充分",
        ai_raw_json={"auto_review": {"state": "completed", "basis": "evidence",
                                     "reasoning": "证据充分"}},
    )


def _seed(app_env, *, mode: str):
    """两家投标人：甲=收尾兜底暂定 0 分（mode="fallback"）/真实 10 分（"real"）/
    无任何记录（"missing"）；乙=真实 40 分。"""
    content = "投标文件内容"
    source = app_env / "bid-gate.txt"
    source.write_text(content, encoding="utf-8")
    with session_scope() as s:
        s.add(Project(id="price-gate", name="门槛读数测试"))
        s.flush()
        package = RulePackage(project_id="price-gate", version=1, status="frozen",
                              content_hash="frozen")
        s.add(package)
        s.flush()
        tech = Criterion(package_id=package.id, code="T1", name="技术得分",
                         category="technical", score_type="subjective",
                         max_score=Decimal("46"), status="verified")
        price = Criterion(package_id=package.id, code="P1", name="商务报价得分",
                          category="price", score_type="formula",
                          max_score=Decimal("50"), status="verified")
        s.add_all([tech, price])
        s.flush()
        ids: dict[str, int] = {}
        for name in ("甲", "乙"):
            bidder = Bidder(project_id="price-gate", name=name,
                            bid_price=Decimal("1"), price_status="confirmed")
            s.add(bidder)
            s.flush()
            ids[name] = bidder.id
            doc = Document(project_id="price-gate", bidder_id=bidder.id, kind="bid",
                           parse_status="parsed", original_filename="bid.txt",
                           stored_path=str(source),
                           sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                           page_count=1)
            s.add(doc)
            s.flush()
            s.add(DocumentPage(document_id=doc.id, page_no=1, text=content, source="text"))
        tech_crit = {"id": tech.id, "code": "T1", "name": "技术得分", "category": "technical",
                     "score_type": "subjective", "max_score": "46"}
        formula_crit = {
            "id": price.id, "code": "P1", "name": "商务报价得分", "category": "price",
            "score_type": "formula", "max_score": "50",
            "formula": {
                "formula_type": "deviation_deduct", "benchmark_method": "average",
                "k": 1, "max_score": "50", "deduct_rate": "0.5",
                "params_json": {"benchmark_gate": {
                    "gate_on": "tech", "min_ratio": "70", "ratio_kind": "percent",
                    "on_fail": "exclude"}},
            },
        }
        manifest = {"bidders": [{"id": ids["甲"], "name": "甲"}, {"id": ids["乙"], "name": "乙"}],
                    "criteria": [tech_crit, formula_crit]}
        run = EvaluationRun(project_id="price-gate", package_id=package.id, package_version=1,
                            package_content_hash="frozen", status="running",
                            stages_json=["price"],
                            config_json={"automation_version": 1,
                                         "automation_manifest": manifest,
                                         "bidder_ids": [ids["甲"], ids["乙"]]})
        s.add(run)
        s.flush()
        run_id = run.id
        if mode == "fallback":
            s.add(_fallback_row(run_id, ids["甲"], tech.id))
        elif mode == "real":
            s.add(_real_row(run_id, ids["甲"], tech.id, "10"))
        s.add(_real_row(run_id, ids["乙"], tech.id, "40"))
    return run_id, ids, tech_crit, formula_crit


def _price_cells(run_id):
    with session_scope() as s:
        rows = list(s.execute(select(ScoreRecord).where(
            ScoreRecord.run_id == run_id, ScoreRecord.criterion_id.in_(
                select(Criterion.id).where(Criterion.score_type == "formula")))).scalars())
        return {r.bidder_id: (r.ai_reasoning or "", r.ai_raw_json or {}) for r in rows}


def test_gate_reads_settled_fallback_scores(app_env):
    """收尾兜底终态分（已定格）必须进门槛：甲兜底 0 < 32.2 → 剔出基准；不再按'未剔除'跳过门槛。"""
    run_id, ids, tech_crit, formula_crit = _seed(app_env, mode="fallback")
    scoring._price_stage(
        run_id,
        {"bidders": [{"id": ids["甲"], "name": "甲"}, {"id": ids["乙"], "name": "乙"}],
         "criteria": [tech_crit, formula_crit]},
        [tech_crit, formula_crit],
        {ids["甲"]: Decimal("100"), ids["乙"]: Decimal("120")},
        completed=set(),  # 模拟旧 bug：worker 完成集不含收尾兜底格
    )
    cells = _price_cells(run_id)
    reason_a, raw_a = cells[ids["甲"]]
    reason_b, _ = cells[ids["乙"]]
    # 门槛已执行：甲未达门槛被剔出基准，基准=乙 120（不是 (100+120)/2=110）
    assert "未达基准价门槛" in reason_a
    assert "按未剔除计入" not in reason_a
    assert "门槛输入含描述兜底分" in reason_a
    assert "未达基准价门槛" not in reason_b
    assert raw_a.get("benchmark") == "120.00"
    # 门槛输入含描述兜底分 → 价格分标记（材料完整度提示）
    assert raw_a.get("price_provisional") is True
    assert raw_a.get("gate_fallback_criteria") == ["T1"]


def test_gate_missing_record_keeps_partial_run_safety(app_env):
    """真正没有分数（无记录）时保持'未剔除+暂定'语义（partial 运行安全阀不变）。"""
    run_id, ids, tech_crit, formula_crit = _seed(app_env, mode="missing")
    scoring._price_stage(
        run_id,
        {"bidders": [{"id": ids["甲"], "name": "甲"}, {"id": ids["乙"], "name": "乙"}],
         "criteria": [tech_crit, formula_crit]},
        [tech_crit, formula_crit],
        {ids["甲"]: Decimal("100"), ids["乙"]: Decimal("120")},
        completed=set(),
        allow_partial_gate=True,
    )
    cells = _price_cells(run_id)
    reason_a, raw_a = cells[ids["甲"]]
    assert "门槛所需评分尚未完成" in reason_a and "按未剔除计入" in reason_a
    # 门槛未执行 → 两家全量进基准：(100+120)/2=110
    assert raw_a.get("benchmark") == "110.00"


def test_evidence_load_failure_does_not_zero_other_bidders(app_env):
    """单家证据页加载失败不得连坐他家的确定性价格分（2026-11-17 run 124 实证）。

    价格证据循环曾把 10 家串在一个 try 里：青云一家 DOCX 嵌入图片报错中断整环，
    尚未落库的 5 家确定性报价分（各 40~50 分）被同一个异常批量打成「暂定 0 分」。
    """
    run_id, ids, tech_crit, formula_crit = _seed(app_env, mode="real")
    # 乙的全部文档解析失败 → 乙的 _load_pages 整家抛错（读取故障），
    # 触发价格证据循环的逐家隔离路径
    with session_scope() as s:
        for d in s.execute(select(Document).where(Document.bidder_id == ids["乙"])).scalars():
            d.parse_status = "failed"
    scoring._price_stage(
        run_id,
        {"bidders": [{"id": ids["甲"], "name": "甲"}, {"id": ids["乙"], "name": "乙"}],
         "criteria": [tech_crit, formula_crit]},
        [tech_crit, formula_crit],
        {ids["甲"]: Decimal("100"), ids["乙"]: Decimal("120")},
        completed=set(),
    )
    with session_scope() as s:
        rows = {r.bidder_id: r for r in s.execute(select(ScoreRecord).where(
            ScoreRecord.run_id == run_id, ScoreRecord.criterion_id.in_(
                select(Criterion.id).where(Criterion.score_type == "formula")))).scalars()}
    row_a, row_b = rows[ids["甲"]], rows[ids["乙"]]
    # 两家确定性价格分都照常落库，不因乙的证据故障清零
    assert row_a.final_score is not None and row_a.final_score > 0
    assert row_b.final_score is not None and row_b.final_score > 0
    assert "暂定 0 分兜底" not in (row_a.ai_reasoning or "")
    assert "暂定 0 分兜底" not in (row_b.ai_reasoning or "")
    # 甲的证据正常：无降级标记；乙的证据页故障：降级为暂定并留痕
    raw_a = row_a.ai_raw_json or {}
    raw_b = row_b.ai_raw_json or {}
    assert raw_a.get("price_provisional") is False
    assert raw_b.get("price_provisional") is True
    warns_b = row_b.warnings_json or []
    assert any("evidence_pages_unavailable" in w for w in warns_b)
    assert not any("evidence_pages_unavailable" in w for w in (row_a.warnings_json or []))


def test_qualification_signals_never_exclude_from_benchmark(app_env):
    """基准价集合政策锁（2026-11-30 用户拍板，浩鲸实证 run205/208）。

    资格审核信号——存疑/建议否决/确定性 AI fail——**一律不剔除**：照常评分、
    照常进基准价；只有**人工确认无效标**（confirm_reject → status=rejected）
    才剔除。反向回归（旧行为）：AI 确定性建议否决把甲剔出 → 基准错成 乙价、
    甲反被标"未计入基准价"——本用例两向都锁。
    """
    run_id, ids, tech_crit, formula_crit = _seed(app_env, mode="real")
    # 去掉门槛干扰（本用例锁的是"谁进基准池"，不是门槛读数）
    formula_crit["formula"] = {
        "formula_type": "deviation_deduct", "benchmark_method": "average",
        "k": 1, "max_score": "50", "deduct_rate": "0.5",
    }
    with session_scope() as s:
        pkg = s.execute(select(RulePackage).where(
            RulePackage.project_id == "price-gate")).scalar_one()
        veto = Criterion(package_id=pkg.id, code="V1", name="资格否决点",
                         category="qualification", score_type="veto",
                         status="verified")
        s.add(veto)
        s.flush()
        # 甲：AI 确定性建议否决（资格信号）——政策：不得剔出基准价
        s.add(ScoreRecord(
            run_id=run_id, bidder_id=ids["甲"], criterion_id=veto.id,
            score_type="veto", machine_status="recommend_reject",
            warnings_json=[{"verdict_source": "deterministic",
                            "message": "资格存疑（AI 建议否决）"}],
        ))
        # 乙：人工确认无效标（confirm_reject 的落库形态）——政策：剔除
        s.get(Bidder, ids["乙"]).status = "rejected"
    manifest = {"bidders": [{"id": ids["甲"], "name": "甲"}, {"id": ids["乙"], "name": "乙"}],
                "criteria": [tech_crit, formula_crit]}
    scoring._price_stage(
        run_id, manifest, [tech_crit, formula_crit],
        {ids["甲"]: Decimal("100"), ids["乙"]: Decimal("120")},
        completed=set(),
    )
    cells = _price_cells(run_id)
    reason_a, raw_a = cells[ids["甲"]]
    reason_b, _ = cells[ids["乙"]]
    # 池 = {甲}（乙人工无效标剔除；甲的 AI 信号不剔）→ 基准 = 100
    assert raw_a.get("benchmark") == "100.00"
    assert "未计入基准价" not in reason_a   # 甲照常进基准
    assert "未计入基准价" in reason_b       # 乙（人工无效标）被剔
    # 双方照常产出价格分（资格信号/无效标都不吞分）
    assert "满分" in reason_a or "0.00%" in reason_a or "偏离基准" in reason_a
    assert "偏离基准" in reason_b
