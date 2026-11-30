# -*- coding: utf-8 -*-
"""Technical failures settle terminal scores (R4, 2026-12-01)。

一切格子终态出分：已核实小计/确定性小计直接定格，崩溃模型小计只入审计，
读取/模型故障折成终态 0 并留痕——不再有「暂定/待核验/可续核」状态。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.db.models import (
    Bidder, Criterion, EvaluationRun, Project, ReviewCollectionBatch,
    ReviewCollectionSet, RulePackage, ScoreRecord, utcnow,
)
from app.db.session import session_scope
from app.llm.base import LLMError
from app.services.automatic_scoring_service import CellOutcome, _persist_cell
from app.services.automation_service import execution_progress, progress
from app.services.ranking_service import compute_ranking


def _run_context(app_env):
    with session_scope() as session:
        session.add(Project(id="technical-finality", name="技术终态测试"))
        session.flush()
        package = RulePackage(project_id="technical-finality", version=1, status="frozen")
        session.add(package)
        session.flush()
        bidder = Bidder(project_id="technical-finality", name="甲")
        first = Criterion(package_id=package.id, code="C1", name="案例一",
                          category="commercial", score_type="count", max_score=Decimal("10"))
        second = Criterion(package_id=package.id, code="C2", name="案例二",
                           category="commercial", score_type="count", max_score=Decimal("10"))
        session.add_all([bidder, first, second])
        session.flush()
        criteria = [
            {"id": first.id, "code": "C1", "name": first.name, "category": "commercial",
             "score_type": "count", "max_score": "10", "description": "未提供的不得分。"},
            {"id": second.id, "code": "C2", "name": second.name, "category": "commercial",
             "score_type": "count", "max_score": "10", "description": "满足条件得10分。"},
        ]
        manifest = {
            "criteria": criteria,
            "bidders": [{"id": bidder.id, "name": bidder.name}],
            "provider": "offline", "model": "offline",
        }
        run = EvaluationRun(
            project_id="technical-finality", package_id=package.id, package_version=1,
            status="running", stages_json=["objective"],
            config_json={"automation_version": 1, "bidder_ids": [bidder.id],
                         "automation_manifest": manifest},
        )
        session.add(run)
        session.flush()
        return {
            "run_id": run.id, "bidder_id": bidder.id,
            "criteria": criteria, "manifest": manifest,
        }


def test_model_failure_settles_verified_subtotal_as_terminal_score(app_env):
    """R4 终态：模型输出不完整 → 已核实小计直接定格（不再挂起）。

    人工模式（默认）下技术兜底值仍只作审计、不进已发布总分，但格子本身
    必须有终态分与 machine_status，progress 不再有 material_pending。"""
    ctx = _run_context(app_env)
    error = LLMError("INTERNAL-SECRET 输出字段缺失")
    error.review_attempts_exhausted = True
    error.verified_subtotal = Decimal("2.00")
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], None, error)

    with session_scope() as session:
        row = session.query(ScoreRecord).one()
        assert row.final_score == Decimal("2.00")  # 终态定格，不再是 None 挂起
        assert row.machine_status == "pass"
        assert row.machine_score == Decimal("2.00")
        assert row.ai_suggested_score is None  # count 格不落主观分
        meta = row.ai_raw_json["auto_review"]
        assert meta["state"] == "completed"
        assert meta["auto_finalized"] is True
        assert meta.get("provisional") is False
        assert meta.get("resumable") is False
        fallback = meta["fallback"]
        assert fallback["kind"] == "material_review_pending"
        assert fallback["reason_code"] == "model_output_incomplete"
        assert fallback["value"] == "2.00"
        assert fallback["value_role"] == "verified_subtotal"
        assert fallback["value_source"] == "deterministic"
        assert fallback["terminal"] is True
        assert "provisional_zero" not in str(row.ai_raw_json)

    state = progress(ctx["run_id"])
    assert state["material_pending"] == 0 and state["failed"] == 0
    assert state["is_final"] is False and state["complete"] is False
    ranked = compute_ranking("technical-finality", ctx["run_id"])
    assert ranked["rows"][0]["rank"] is None  # 运行未定稿，不发布名次
    # 人工模式：兜底值仅审计，不进已发布总分（全自动口径由下方 P0-A/R4 用例锁）
    assert ranked["rows"][0]["total"] == "0.00"
    assert ranked["rows"][0]["missing_final"] == ["案例一"]


def test_reading_failure_settles_terminal_zero_with_page_audit(app_env):
    """读取故障不再是「待补读挂起」：终态 0 出分，不可读页只留审计。"""
    ctx = _run_context(app_env)
    error = LLMError("INTERNAL-SECRET 原页无法读取")
    error.reading_incomplete = True
    error.unreadable_pages = [{"document_id": 7, "page_no": 9}]
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], None, error)

    with session_scope() as session:
        row = session.query(ScoreRecord).one()
        assert row.final_score == Decimal("0")
        assert row.machine_status == "fail"
        meta = row.ai_raw_json["auto_review"]
        assert meta["auto_finalized"] is True
        assert meta.get("provisional") is False
        assert meta.get("resumable") is False
        fallback = meta["fallback"]
        assert fallback["kind"] == "material_review_pending"
        assert fallback["reason_code"] == "reading_incomplete"
        assert fallback["value"] is None
        assert fallback["terminal"] is True
        assert fallback["unreadable_pages"] == [{"document_id": 7, "page_no": 9}]

    state = progress(ctx["run_id"])
    assert state["material_pending"] == 0
    assert state["is_final"] is False
    ranked = compute_ranking("technical-finality", ctx["run_id"])
    assert ranked["rows"][0]["rank"] is None
    assert ranked["rows"][0]["missing_final"] == ["案例一"]


def test_complete_confirmed_absence_with_explicit_sanction_still_settles_zero(app_env):
    ctx = _run_context(app_env)
    zero = CellOutcome(
        "fail", "完整核验确认未提供，按细则不得分", Decimal("0"), [], [],
        basis="absence", raw={
            "confirmed_absent": True, "coverage_complete": True,
            "zero_reason": "confirmed_absent",
        },
    )
    scored = CellOutcome(
        "pass", "完整证据核验后确定性计分", Decimal("5"), [], [],
        basis="deterministic", raw={"calculation": "满足条件，计5分"},
    )
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], zero)
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][1], scored)
    with session_scope() as session:
        session.get(EvaluationRun, ctx["run_id"]).status = "succeeded"

    state = progress(ctx["run_id"])
    assert state["is_final"] is True and state["material_pending"] == 0
    with session_scope() as session:
        rows = {row.criterion_id: row for row in session.query(ScoreRecord).all()}
        assert rows[ctx["criteria"][0]["id"]].final_score == Decimal("0")
        assert rows[ctx["criteria"][1]["id"]].final_score == Decimal("5")
    ranked = compute_ranking("technical-finality", ctx["run_id"])
    assert ranked["rows"][0]["rank"] == 1
    assert ranked["rows"][0]["total"] == "5.00"


# ==== 全自动口径（R4 终态，2026-12-01 起）：技术失败格=终态出分 ====
# run205 实证：同规则包两次运行，c44/c49 被收口定 0 翻转 18 分——管线失败
# 不得冒充评审结论。R4 后「暂定分+保留续跑」退役：以下用例锁
# 「崩溃小计只入审计绝不进分 + 确定性小计直接定格 + 终态格不可续核 +
#  终态格过 closure 不被二次覆盖」。


def _full_auto_env(monkeypatch):
    monkeypatch.setenv("BID_EVAL_FULL_AUTO", "1")
    monkeypatch.setenv("BID_EVAL_SCORE_CLOSURE", "1")


def test_full_auto_technical_failure_keeps_crash_subtotal_audit_only(app_env, monkeypatch):
    _full_auto_env(monkeypatch)
    ctx = _run_context(app_env)
    error = LLMError("INTERNAL-SECRET 输出字段缺失")
    error.review_attempts_exhausted = True
    error.verified_subtotal = Decimal("2.00")
    error.verified_subtotal_source = "model_crash"
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], None, error)
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][1], CellOutcome(
        "pass", "完整证据核验后确定性计分", Decimal("5"), [], [],
        basis="deterministic", raw={"calculation": "满足条件，计5分"},
    ))
    with session_scope() as session:
        session.get(EvaluationRun, ctx["run_id"]).status = "succeeded"

    with session_scope() as session:
        row = session.query(ScoreRecord).filter_by(criterion_id=ctx["criteria"][0]["id"]).one()
        # 崩溃模型小计 2.00 绝不进分（红线）：终态 0 定格并注明，仅审计留痕
        assert row.final_score == Decimal("0")
        assert row.machine_status == "fail"
        meta = row.ai_raw_json["auto_review"]
        assert meta["basis"] == "fallback"
        assert meta["auto_finalized"] is True
        assert meta.get("provisional") is False
        assert meta.get("provisional_value") is None
        assert meta.get("resumable") is False
        fallback = meta["fallback"]
        assert fallback["value"] == "2.00"  # 仅审计留痕
        assert fallback["value_source"] == "model_crash"
        assert fallback["terminal"] is True
        assert "provisional_zero" not in str(row.ai_raw_json)

    state = progress(ctx["run_id"])
    assert state["material_pending"] == 0 and state["failed"] == 0
    # 零未定分：终态格照常收口出排名；无「可翻案」状态
    assert state["is_final"] is True and state["resumable"] is False
    ranked = compute_ranking("technical-finality", ctx["run_id"])
    row0 = ranked["rows"][0]
    assert row0["rank"] == 1
    assert Decimal(row0["total"]) == Decimal("5")  # 5（定分）+ 0（终态）；崩溃小计 2.00 不在总分
    assert row0["fallback"] == ["案例一"]
    assert ranked["has_fallback"] is True


def test_full_auto_technical_failure_uses_deterministic_settled_value(app_env, monkeypatch):
    """确定性重算小计（provisional_value）→ 直接定格终态分，非暂定。"""
    _full_auto_env(monkeypatch)
    ctx = _run_context(app_env)
    error = LLMError("执行故障")
    error.provisional_value = Decimal("3.00")
    error.provisional_source = "deterministic"
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], None, error)
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][1], CellOutcome(
        "pass", "完整证据核验后确定性计分", Decimal("5"), [], [],
        basis="deterministic", raw={"calculation": "满足条件，计5分"},
    ))
    with session_scope() as session:
        session.get(EvaluationRun, ctx["run_id"]).status = "succeeded"

    with session_scope() as session:
        row = session.query(ScoreRecord).filter_by(criterion_id=ctx["criteria"][0]["id"]).one()
        assert row.final_score == Decimal("3.00")
        assert row.machine_status == "pass"
        meta = row.ai_raw_json["auto_review"]
        assert meta["auto_finalized"] is True
        assert meta.get("provisional") is False
        assert meta.get("resumable") is False
        fallback = meta["fallback"]
        assert fallback["value"] == "3.00"
        assert fallback["value_source"] == "deterministic"
        assert fallback["terminal"] is True

    state = progress(ctx["run_id"])
    assert state["material_pending"] == 0 and state["resumable"] is False
    assert state["is_final"] is True
    ranked = compute_ranking("technical-finality", ctx["run_id"])
    assert Decimal(ranked["rows"][0]["total"]) == Decimal("8")
    assert ranked["rows"][0]["rank"] == 1


def test_full_auto_terminal_cell_is_not_resumable(app_env, monkeypatch):
    """R4：一切格子终态出分——不再有「可续核」格。

    _is_reading_gap_row 恒 False；resume_run 只对显式执行失败（state=failed）
    的格重试。这里锁全自动终态格的续跑资格判定。"""
    _full_auto_env(monkeypatch)
    ctx = _run_context(app_env)
    error = LLMError("执行故障")
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], None, error)
    with session_scope() as session:
        session.get(EvaluationRun, ctx["run_id"]).status = "succeeded"
        row = session.query(ScoreRecord).one()

        from app.services.automation_service import (
            _is_reading_gap_row, material_review_pending, provisional_fallback,
            technical_fallback_kind,
        )

        assert _is_reading_gap_row(row) is False
        assert material_review_pending(row) is None
        assert provisional_fallback(row) is None
        # 材料完整度清单信号保留（只读展示，不驱动挂起/续核）
        assert technical_fallback_kind(row) == "material_review_pending"
        assert row.final_score == Decimal("0")
        assert row.machine_status == "fail"
        assert (row.ai_raw_json["auto_review"] or {}).get("auto_finalized") is True
    state = progress(ctx["run_id"])
    assert state["material_pending"] == 0 and state["resumable"] is False


def test_full_auto_settled_fallback_survives_closure_pass(app_env, monkeypatch):
    """run205 根因回归（2026-11-28 实证）：全自动定格过的真实评分（正已核实
    小计）不得被 closure 收口覆盖成通用 0——auto_finalized 必须落进
    auto_review 元数据，_valid_cell 警告闸据其放行，closure 只封真正
    未完成的格。c44/c48/c49 两次运行翻转 18 分即此覆盖链。"""
    _full_auto_env(monkeypatch)
    ctx = _run_context(app_env)
    outcome = CellOutcome(
        "concern", "仍需核验查询截图", None, [], [], "fallback", 1,
        {"fallback": {"kind": "material_review_pending", "value": "3",
                      "value_role": "verified_subtotal", "basis": "machine_fallback",
                      "required_materials": ["查询截图"], "candidate_pages": []},
         "coverage_complete": False},
        [{"message": "仍需核验查询截图",
          "fallback_score": {"kind": "material_review_pending", "value": "3"}}],
    )
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], outcome)

    # closure 再收口一次：已完成格必须原样保留（is_cell_completed 短路）
    sealed = LLMError("自动评审已按当前材料形成最终结果")
    sealed.code = "closure_sealed"
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], None, sealed)

    with session_scope() as session:
        row = session.query(ScoreRecord).one()
        assert row.final_score == Decimal("3")  # 真实定格分保留
        meta = row.ai_raw_json["auto_review"]
        assert meta.get("error_code") != "closure_sealed"
        assert meta.get("auto_finalized") is True


def test_full_auto_settled_zero_fallback_survives_closure(app_env, monkeypatch):
    """零值技术兜底格：终态 0 定格，closure 不得二次覆盖其审计内容。"""
    _full_auto_env(monkeypatch)
    ctx = _run_context(app_env)
    outcome = CellOutcome(
        "concern", "仍需核验查询截图", None, [], [], "fallback", 1,
        {"fallback": {"kind": "material_review_pending", "value": None,
                      "value_role": "verified_subtotal", "basis": "machine_fallback",
                      "required_materials": ["查询截图"], "candidate_pages": []},
         "coverage_complete": False},
        [{"message": "仍需核验查询截图",
          "fallback_score": {"kind": "material_review_pending", "value": None}}],
    )
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], outcome)
    sealed = LLMError("自动评审已按当前材料形成最终结果")
    sealed.code = "closure_sealed"
    _persist_cell(ctx["run_id"], ctx["bidder_id"], ctx["criteria"][0], None, sealed)
    with session_scope() as session:
        session.get(EvaluationRun, ctx["run_id"]).status = "succeeded"

    with session_scope() as session:
        row = session.query(ScoreRecord).one()
        meta = row.ai_raw_json["auto_review"]
        assert row.final_score == Decimal("0")
        assert row.machine_status == "fail"
        assert meta.get("auto_finalized") is True
        assert meta.get("provisional") is False  # 暂定概念已退役
        assert meta.get("resumable") is False
        assert meta.get("error_code") != "closure_sealed"
        assert meta["fallback"]["kind"] == "material_review_pending"
    state = progress(ctx["run_id"])
    assert state["material_pending"] == 0 and state["resumable"] is False
    assert state["failed"] == 0  # 终态格不算执行失败


def test_execution_progress_moves_only_later_covered_failures_to_history(app_env):
    ctx = _run_context(app_env)
    now = utcnow()
    failed_at = now - timedelta(minutes=5)
    covered_at = now + timedelta(minutes=1)
    collections = {}
    for index, criterion in enumerate(ctx["criteria"]):
        collection = ReviewCollectionSet(
            run_id=ctx["run_id"], group_key=f"v1-text:{index}",
            criterion_id=criterion["id"], bidder_id=ctx["bidder_id"],
            input_signature=f"signature-{index}", generation=1,
            plan_json={"kind": "v1-text", "batch_keys": ["b0"],
                       "units": [[{"unit_id": f"u{index}", "document_id": 7,
                                   "page_no": 20 + index}]]},
            state="failed",
        )
        with session_scope() as session:
            session.add(collection)
            session.flush()
            batch = ReviewCollectionBatch(
                collection_id=collection.id, batch_key="b0",
                unit_ids_json=[f"u{index}"], state="failed", generation=1,
                error_json={"code": "LLMError", "reason_code": "execution_incomplete",
                            "message": "材料采集或自动评审未形成可核验终态，待人工复核"},
                created_at=failed_at, updated_at=failed_at, started_at=failed_at,
            )
            session.add(batch)
            collections[criterion["id"]] = collection.id

    with session_scope() as session:
        covered = ScoreRecord(
            run_id=ctx["run_id"], bidder_id=ctx["bidder_id"],
            criterion_id=ctx["criteria"][0]["id"], review_status="auto_confirmed",
            machine_status="pass", final_score=Decimal("5"), confirm_time=covered_at,
            updated_at=covered_at,
            ai_raw_json={"auto_review": {"state": "completed", "basis": "deterministic",
                                         "reasoning": "后续补评已覆盖"}},
        )
        pending = ScoreRecord(
            run_id=ctx["run_id"], bidder_id=ctx["bidder_id"],
            criterion_id=ctx["criteria"][1]["id"], review_status="auto_confirmed",
            machine_status="concern", final_score=None, confirm_time=covered_at,
            updated_at=covered_at,
            ai_raw_json={"auto_review": {
                "state": "completed", "basis": "fallback", "reasoning": "待人工复核",
                "fallback": {"kind": "material_review_pending", "value": None},
            }},
        )
        session.add_all([covered, pending])

    state = execution_progress(ctx["run_id"])
    assert state["batches_failed"] == 1
    assert state["batches_failed_historical"] == 1
    assert [item["resolved"] for item in state["historical_failures"]] == [True]
    assert state["historical_failures"][0]["covered_by_score_id"] is not None
    assert [item["resolved"] for item in state["failures"]] == [False]
    assert "INTERNAL" not in str(state)
