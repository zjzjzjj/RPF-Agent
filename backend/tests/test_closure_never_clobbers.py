# -*- coding: utf-8 -*-
"""收口不得覆盖已产出结论（C-1/C-2/C-3，2026-12-09）。

run1 致成 c19 实证：格已算出 2.00（与人工一致，review_records 53087），运行
结束前 3 分钟被收口覆盖成终态 0，理由是通用默认文案「自动核验未走完（技术
故障）」，且已入库的证据引文被删除、审计链断裂。三处一起修：

- C-1 收口只处理「从未产出结果」的格（_has_produced_outcome / _produced_outcome_keys）。
- C-2 closure_sealed 封格不删除证据引文。
- C-3 收口原因独立于「技术故障」，写真实原因（reason_code=closure_sealed）。
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select

from app.db.models import (
    Bidder, Criterion, EvaluationRun, EvidenceCitation, Project, RulePackage, ScoreRecord,
)
from app.db.session import session_scope
from app.llm.base import LLMError
from app.services.automatic_scoring_service import (
    _has_produced_outcome,
    _persist_cell,
    _produced_outcome_keys,
    _write_closure_fallback,
)
from app.services.automation_service import _valid_cell
from app.services.review_collections import error_reason_code

_STALE_NOTE = "自动核验未走完（技术故障）"


class _Session:
    def __init__(self):
        self.added = []

    def add(self, item):
        self.added.append(item)


def _row(raw=None, final=None, reasoning=None):
    row = ScoreRecord(run_id=1, bidder_id=2, criterion_id=3, rule_version=1)
    row.ai_raw_json = raw
    row.final_score = final
    row.ai_reasoning = reasoning
    return row


def _closure_error():
    error = LLMError("自动评审已按当前材料形成最终结果")
    error.code = "closure_sealed"
    return error


def _setup(app_env):  # noqa: ANN001
    """建好外键链：项目 / 规则包 / 两条细则 / 两家投标人 / 一个运行。"""
    with session_scope() as s:
        s.add(Project(id="clo", name="收口不覆盖测试"))
        s.flush()
        pkg = RulePackage(project_id="clo", version=1, status="frozen", content_hash="h")
        s.add(pkg)
        s.flush()
        crit_ids = []
        for code in ("c3", "c4"):
            crit = Criterion(package_id=pkg.id, code=code, name=code,
                             category="technical", score_type="count",
                             max_score=Decimal("4"), status="verified")
            s.add(crit)
            s.flush()
            crit_ids.append(crit.id)
        bidder_ids = []
        for name in ("甲", "乙"):
            b = Bidder(project_id="clo", name=name,
                       bid_price=Decimal("100"), price_status="confirmed")
            s.add(b)
            s.flush()
            bidder_ids.append(b.id)
        run = EvaluationRun(project_id="clo", package_id=pkg.id, package_version=1,
                            package_content_hash="h", status="running",
                            config_json={"bidder_ids": bidder_ids},
                            stages_json=["objective", "price", "subjective"])
        s.add(run)
        s.flush()
        return {"run_id": run.id, "crit_ids": crit_ids, "bidder_ids": bidder_ids}


def test_has_produced_outcome_detects_every_kind_of_conclusion():
    # 有分值 → 已产出
    assert _has_produced_outcome(_row(final=Decimal("2.00"))) is True
    # 有理由（无论落没落分）→ 已产出
    assert _has_produced_outcome(_row(raw={"auto_review": {"reasoning": "已核"}},
                                     reasoning="已核")) is True
    assert _has_produced_outcome(_row(raw={"auto_review": {"reasoning": "已核"}})) is True
    # 自动评审状态完成 → 已产出
    assert _has_produced_outcome(_row(raw={"auto_review": {"state": "completed"}})) is True
    # 空格 → 未产出，允许收口补记录
    assert _has_produced_outcome(_row(raw=None)) is False
    assert _has_produced_outcome(_row(raw={"auto_review": {"state": "failed"}})) is False


def test_closure_sealed_is_not_reported_as_technical_fault():
    """C-3：收口原因必须与真正的执行故障区分开。"""
    error = _closure_error()
    assert error_reason_code(error) == "closure_sealed"

    row = ScoreRecord(run_id=1, bidder_id=2, criterion_id=3, rule_version=1)
    _write_closure_fallback(_Session(), row, {"score_type": "count"}, error)

    meta = row.ai_raw_json["auto_review"]
    note = meta["fallback"]["technical_note"]
    assert note != _STALE_NOTE, "仍在用「技术故障」误导性文案"
    assert "尚未产出评审结论" in note, note
    assert meta["fallback"]["reason_code"] == "closure_sealed"
    # 对外文案同样不得说成技术故障
    assert "技术故障" not in (meta.get("reasoning") or "")


def test_closure_keeps_existing_evidence_citations(app_env):  # noqa: ANN001
    """C-2：closure_sealed 封格不得删除已入库的证据引文。"""
    m = _setup(app_env)
    criterion = {"id": m["crit_ids"][0], "score_type": "count",
                 "max_score": Decimal("4")}
    with session_scope() as s:
        row = ScoreRecord(run_id=m["run_id"], bidder_id=m["bidder_ids"][0],
                          criterion_id=m["crit_ids"][0], rule_version=1,
                          score_type="count", final_score=Decimal("2.00"))
        s.add(row)
        s.flush()
        s.add(EvidenceCitation(score_record_id=row.id, created_by="auto",
                               quote="合同第 12 页载明…", page_no=12))
        s.add(EvidenceCitation(score_record_id=row.id, created_by="human",
                               quote="人工补录", page_no=13))
        s.flush()
        row_id = row.id

    _persist_cell(m["run_id"], m["bidder_ids"][0], criterion, None, _closure_error())

    with session_scope() as s:
        kept = list(s.execute(select(EvidenceCitation).where(
            EvidenceCitation.score_record_id == row_id)).scalars())
        assert len(kept) == 2, f"收口清掉了证据引文，只剩 {len(kept)} 条"


def test_produced_outcome_keys_reports_settled_cells(app_env):  # noqa: ANN001
    """C-1：已产出结论的格要被收口识别出来并跳过。"""
    m = _setup(app_env)
    with session_scope() as s:
        s.add(ScoreRecord(run_id=m["run_id"], bidder_id=m["bidder_ids"][0],
                          criterion_id=m["crit_ids"][0], rule_version=1,
                          score_type="count", final_score=Decimal("2.00"),
                          ai_reasoning="逐案例核验得 2.00"))
        s.add(ScoreRecord(run_id=m["run_id"], bidder_id=m["bidder_ids"][0],
                          criterion_id=m["crit_ids"][1], rule_version=1,
                          score_type="count",
                          ai_raw_json={"auto_review": {"state": "failed"}}))
        s.flush()
        key = (m["bidder_ids"][0], m["crit_ids"][0])
        other = (m["bidder_ids"][0], m["crit_ids"][1])

    assert _produced_outcome_keys(m["run_id"]) == {key}
    assert other not in _produced_outcome_keys(m["run_id"])


def test_closure_fallback_shape_for_an_empty_cell():
    """收口对空格补记录（R4 终态 0），形态与真实技术故障区分。"""
    row = ScoreRecord(run_id=1, bidder_id=2, criterion_id=3, rule_version=1)
    _write_closure_fallback(_Session(), row, {"score_type": "count"}, _closure_error())
    assert row.machine_status == "fail"
    assert row.final_score == Decimal("0")
    assert row.ai_raw_json["auto_review"]["auto_finalized"] is True


def _evidence_row(*, with_calculation: bool, final: str | None):
    return ScoreRecord(
        run_id=1, bidder_id=2, criterion_id=3, rule_version=1, score_type="count",
        review_status="auto_confirmed", machine_status="pass",
        final_score=Decimal(final) if final is not None else None,
        ai_reasoning="逐案例核验结论",
        ai_raw_json={
            "auto_review": {
                "state": "completed", "basis": "evidence", "attempts": 1,
                "auto_finalized": False, "confirmed_absent": True,
                "coverage_complete": True,
                "calculation": ("逐案例核验：提供案例 1 个，计入 1 个"
                                "（材料完整度：1 个仅见描述未见原件），得 2.00 分")
                if with_calculation else None,
            },
        },
    )


def test_evidence_basis_with_deterministic_trail_counts_as_complete():
    """run1 致成 c19 的完整因果：确定性计数轨迹无逐字引文，不该判「未完成」。

    此前 `basis == "evidence"` 一律要求已核验引文，把已算出 2.00 的格判未完成，
    收口随之覆盖成终态 0。确定性计数的依据是材料清点与细则档位，不是引文。
    """
    criterion = {"score_type": "count", "max_score": Decimal("4")}

    # 有确定性计算轨迹 + 已定分 → 完成（不再触发收口覆盖）
    assert _valid_cell(_evidence_row(with_calculation=True, final="2.00"), criterion, []) is True
    # 无轨迹、无引文的纯 LLM 叙述 → 仍未完成（防幻觉闸门保持不变）
    assert _valid_cell(_evidence_row(with_calculation=False, final="2.00"), criterion, []) is False
    # 有轨迹但没定分 → 仍未完成
    assert _valid_cell(_evidence_row(with_calculation=True, final=None), criterion, []) is False


def test_missing_evidence_does_not_veto_a_settled_score():
    """run6 用友 c26 实证：模型列了缺件清单但结论已定分，不得判「未完成」。

    计数格由确定性引擎算出结论（calculation 有推导），模型同时列出缺件——那是
    材料完整度标注。此前 missing_evidence 闸门在分支分派之前就把这类格否决：
    轻则「自动评审尚有 1 项未完成」运行收不了口，重则被收口覆盖成终态 0。
    判定格（final 恒 None）仍按未完成处理。
    """
    criterion = {"score_type": "count", "max_score": Decimal("6")}

    settled = ScoreRecord(
        run_id=1, bidder_id=2, criterion_id=3, rule_version=1, score_type="count",
        review_status="auto_confirmed", machine_status="pass",
        final_score=Decimal("4.00"), ai_reasoning="逐案例核验得 4.00",
        ai_raw_json={
            "missing_evidence": ["团队成员近六个月社保证明"],
            "auto_review": {"state": "completed", "basis": "evidence", "attempts": 1,
                            "auto_finalized": False,
                            "calculation": "逐案例核验：提供 2 个，计入 2 个，得 4.00 分"},
        },
    )
    assert _valid_cell(settled, criterion, []) is True

    # 判定格 final 恒为 None → 仍判未完成
    verdict_cell = ScoreRecord(
        run_id=1, bidder_id=2, criterion_id=3, rule_version=1, score_type="veto",
        review_status="auto_confirmed", machine_status="pass",
        final_score=None, ai_reasoning="待补材料",
        ai_raw_json={
            "missing_evidence": ["签章页"],
            "auto_review": {"state": "completed", "basis": "evidence", "attempts": 1,
                            "auto_finalized": False},
        },
    )
    assert _valid_cell(verdict_cell, {"score_type": "veto", "max_score": None}, []) is False
