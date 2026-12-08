# -*- coding: utf-8 -*-
"""确定性行不被校准层改写（B0，run261 c30 实证回归）。

R0 客观路由把「服务承诺」等格路由进 value_tier 确定性档值，但
score_type 仍是 subjective；`calibrate_subjective_scores` 按 score_type
选行把档值 3.00 横向校准成 2.98、`calibrate_objective_scores` 再加
multi_project_bias 改成 3.42——违反「final_score 只有确定性引擎/
人工确认/人工改分三处能写」不变式。

守卫：ai_raw_json.deterministic_plan==true 或
auto_review.basis=="deterministic" 的行跳过全部校准。
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select

from app.db.models import Bidder, Criterion, EvaluationRun, Project, RulePackage, ScoreRecord
from app.db.session import session_scope
from app.services.automatic_scoring_service import (
    _is_deterministic_row,
    calibrate_objective_scores,
    calibrate_subjective_scores,
)


def _setup(app_env):  # noqa: ANN001
    with session_scope() as s:
        s.add(Project(id="cal-guard", name="校准守卫测试"))
        s.flush()
        pkg = RulePackage(project_id="cal-guard", version=1, status="frozen", content_hash="h")
        s.add(pkg)
        s.flush()
        crit = Criterion(package_id=pkg.id, code="c30", name="服务承诺",
                         category="technical", score_type="subjective",
                         max_score=Decimal("4"), status="verified")
        s.add(crit)
        s.flush()
        bidder_ids = []
        for name in ("甲", "乙", "丙"):
            b = Bidder(project_id="cal-guard", name=name,
                       bid_price=Decimal("100"), price_status="confirmed")
            s.add(b)
            s.flush()
            bidder_ids.append(b.id)
        run = EvaluationRun(project_id="cal-guard", package_id=pkg.id, package_version=1,
                            package_content_hash="h", status="running",
                            config_json={"bidder_ids": bidder_ids},
                            stages_json=["objective", "price", "subjective"])
        s.add(run)
        s.flush()
        return {"run_id": run.id, "criterion_id": crit.id, "bidder_ids": bidder_ids}


def _add_row(run_id, bidder_id, criterion_id, score, raw):  # noqa: ANN001
    with session_scope() as s:
        row = ScoreRecord(run_id=run_id, bidder_id=bidder_id, criterion_id=criterion_id,
                          machine_status="pass", review_status="auto_confirmed",
                          final_score=Decimal(str(score)), score_type="subjective",
                          max_score=Decimal("4"), ai_reasoning="确定性档值",
                          ai_raw_json=raw)
        s.add(row)
        s.flush()
        return row.id


def test_deterministic_rows_skip_relative_calibration(app_env, monkeypatch):  # noqa: ANN001
    m = _setup(app_env)
    monkeypatch.setenv("BID_EVAL_SUBJECTIVE_RELATIVE_CALIBRATION", "1")
    # 三行同格：两行确定性档值 3.00、一行真主观 3.00（质量特征不同触发校准）
    det_raw = {"deterministic_plan": True,
               "calculation": "response_hours=5 命中档位 → 3 分"}
    _add_row(m["run_id"], m["bidder_ids"][0], m["criterion_id"], "3.00", det_raw)
    _add_row(m["run_id"], m["bidder_ids"][1], m["criterion_id"], "3.00", det_raw)
    _add_row(m["run_id"], m["bidder_ids"][2], m["criterion_id"], "3.00",
             {"auto_review": {"state": "completed", "basis": "deterministic"}})
    calibrate_subjective_scores(m["run_id"])
    with session_scope() as s:
        rows = list(s.execute(select(ScoreRecord).where(
            ScoreRecord.run_id == m["run_id"])).scalars())
        for row in rows:
            assert Decimal(str(row.final_score)) == Decimal("3.00"), (
                "确定性行被校准改写：", row.ai_raw_json)
            assert "subjective_relative_calibration" not in (row.ai_raw_json or {})


def test_deterministic_rows_skip_multi_project_bias(app_env, monkeypatch):  # noqa: ANN001
    m = _setup(app_env)
    monkeypatch.setenv("BID_EVAL_MULTI_PROJECT_BIAS", "1")
    # bias profile 走默认配置文件；确定性行即使 bias 命中也不改写
    _add_row(m["run_id"], m["bidder_ids"][0], m["criterion_id"], "3.00",
             {"deterministic_plan": True})
    _add_row(m["run_id"], m["bidder_ids"][1], m["criterion_id"], "3.00",
             {"deterministic_plan": True})
    _add_row(m["run_id"], m["bidder_ids"][2], m["criterion_id"], "3.00",
             {"deterministic_plan": True})
    calibrate_objective_scores(m["run_id"])
    with session_scope() as s:
        rows = list(s.execute(select(ScoreRecord).where(
            ScoreRecord.run_id == m["run_id"])).scalars())
        for row in rows:
            assert Decimal(str(row.final_score)) == Decimal("3.00")
            assert "multi_project_bias" not in (row.ai_raw_json or {})


def test_is_deterministic_row_detects_both_markers():  # noqa: ANN001
    class _Row:
        def __init__(self, raw):
            self.ai_raw_json = raw

    assert _is_deterministic_row(_Row({"deterministic_plan": True})) is True
    assert _is_deterministic_row(_Row({"auto_review": {"basis": "deterministic"}})) is True
    assert _is_deterministic_row(_Row({"auto_review": {"basis": "llm"}})) is False
    assert _is_deterministic_row(_Row({})) is False
    assert _is_deterministic_row(_Row(None)) is False
