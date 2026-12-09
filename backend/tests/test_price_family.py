# -*- coding: utf-8 -*-
"""P0-A/P0-D：价格公式确定性正则目录 + 校验器细分。

句式 fixture 取自 21 份浙江中烟招标文件语料（docs/评分细则语料台账-招标文件集21份.md
第四节），数值为原文实录——仅作解析测试数据，不进引擎作为跨项目默认值（红线）。
"""
from __future__ import annotations

from decimal import Decimal

from app.rules.compiler import (
    _parse_benchmark_gate,
    _parse_outlier_policy,
    _parse_trim_tiers,
    parse_price_formula_text,
)
from app.engine.models import PriceBid
from app.engine.price import compute_price_scores
from app.rules.validators import run_validators


# --- 六变体基准价句式 ---------------------------------------------------------

# 次低价（2024 烟丝检验仪器）
SECOND_LOWEST_TEXT = """1）进入商务报价最佳报价值需满足以下条件：（1）有效投标报价，或经修正后的有效投标报价；
（2）技术部分评审得分达到技术部分总分的 70%及以上；
最佳报价值：满足进入商务报价最佳报价值条件的全部有效投标总价中的次低价为最佳报价值。
1）等于最佳报价值的评标价得满分 50分；
2）评标价偏离（高于或低于）最佳报价值的，按评标价偏离最佳报价值的正负百分率，计算报价得分：每低 1个百分点扣 0.3分；每高1 个百分点扣0.5分。扣完为止。
注：有效投标报价高于最佳报价的两倍或低于最佳报价的一半，其商务报价得分为 0分，并剔除该报价后重新计算得出最佳报价。
"""


def test_second_lowest_benchmark() -> None:
    parsed = parse_price_formula_text(SECOND_LOWEST_TEXT)
    assert parsed["benchmark_method"] == "second_lowest"
    assert parsed["deduct_rate_down"] == Decimal("0.3")
    assert parsed["deduct_rate_up"] == Decimal("0.5")


def test_smoke_entry_gate_and_text_outlier() -> None:
    parsed = parse_price_formula_text(SECOND_LOWEST_TEXT)
    gate = parsed["benchmark_gate"]
    assert gate["gate_on"] == "tech"
    assert gate["min_ratio"] == "70"
    assert gate["ratio_kind"] == "percent"
    assert gate["on_fail"] == "exclude"
    outlier = parsed["outlier_policy"]
    assert outlier["max_mult"] == "2"
    assert outlier["min_mult"] == "0.5"
    assert outlier["on_hit"] == "zero_and_recompute"


# 二次算术平均·复合（2025 实验室设备第一批：≥6 家首均去 1 高 1 低 + 低于首均再平均）
SECOND_AVG_TEXT = """若有效投标人≥6个，则全部有效投标人最终报价扣除一个最高价和一个最低价后，剩余有效投标人评标价的算术平均值为第一次算术平均值。对低于第一次算术平均值的有效投标价再进行算术平均值计算，得出“最佳报价值”；
若有效投标人＜6个，则全部有效投标人最终报价的算术平均值为第一次算术平均值。对低于第一次算术平均值的有效投标价再进行算术平均值计算，得出“最佳报价值”。
投标人报价低于最佳报价值时，每下浮一个百分点扣 0.4分；
投标人报价高于最佳报价值时，每上浮一个百分点扣 0.6分。
注：有效投标价格＞最佳报价*2或＜最佳报价/2，其商务报价得分为 0分，剔除该报价后重新计算得出最佳报价值。
"""


def test_compound_trimmed_then_average_below() -> None:
    parsed = parse_price_formula_text(SECOND_AVG_TEXT)
    assert parsed["benchmark_method"] == "average_trimmed_then_below"
    assert parsed["trim_count"] == 1
    assert parsed["trim_threshold"] == 6


def test_numeric_outlier_two_sided() -> None:
    parsed = parse_price_formula_text(SECOND_AVG_TEXT)
    outlier = parsed["outlier_policy"]
    assert outlier["max_mult"] == "2"
    assert outlier["min_mult"] == "0.5"


# ×0.95 三档去极值（多媒体维保 p137 实录，边界 5/10）
MM_TEXT = """1、若有效投标人＞10 个时，全部有效投标人投标总价中去掉一个最高价、一个次高价、一个最低价和一个次低价后的算术平均值*0.95 为评标基准价；
2、若5 个＜有效投标人≤10 个时，则全部有效投标人投标总价扣除一个最高价和一个最低价后的算术平均值*0.95 为最佳报价值；
3、若有效投标人≤5 个，则全部有效投标人最终报价的算术平均值*0.95 为最佳报价值。
每高于1 个百分点扣0.8 分，每低于一个百分点扣0.4 分。
注：1）投标有效家数超过5 家，经专家评审的（商务分+技术分）达不到（商务分+技术分）满分的70%的，不进入最佳报价计算。
2）有效投标报价高于最佳报价的两倍或低于最佳报价的一半，其商务报价得分为0 分，并剔除该报价后重新计算得出最佳报价。
"""


def test_k_factor_extracted() -> None:
    parsed = parse_price_formula_text(MM_TEXT)
    assert parsed["k"] == Decimal("0.95")
    assert parsed["trim_tiers"] == [[5, 0], [10, 1], [None, 2]]
    assert parsed["trim_threshold"] == 5


def test_biz_tech_gate() -> None:
    gate = _parse_benchmark_gate(MM_TEXT)
    assert gate is not None
    assert gate["gate_on"] == "biz_tech"
    assert gate["min_ratio"] == "70"
    assert gate["on_fail"] == "exclude"


# 老代分档 15/30（利群休闲细支）——旧硬编码 5/10 解析器对它直接失明
TIER_15_30_TEXT = """若参与评标基准价计算的有效投标人等于或不足15家时，则去掉1个最高投标报价和1个最低投标报价的算术平均值为评标基准价；
若参与评标基准价计算的有效投标人超过15家且不足30家，则去掉2个最高和2个最低投标报价的算术平均值为评标基准价；
若参与评标基准价计算的有效投标人达到或超过30家，则去掉4个最高和4个最低投标报价的算术平均值为评标基准价。
每低1个百分点扣0.4分；每高1个百分点扣0.6分。扣完为止。
"""


def test_generic_tier_bounds_15_30() -> None:
    parsed = parse_price_formula_text(TIER_15_30_TEXT)
    assert parsed["trim_tiers"] == [[15, 1], [30, 2], [None, 4]]
    assert parsed["benchmark_method"] == "average_trimmed"
    assert parsed["trim_threshold"] == 15


# 赋半分门槛（2026 一体化运维平台维保）
HALF_MAX_TEXT = """经专家评审的（商务分+技术分）达不到（商务分+技术分）满分的70%的，该供应商报价分赋值为满分报价分的50%（即从报价分满分30分开始计算得分），并剔除该报价后重新计算得出最佳报价值。
每低于一个百分点扣0.4分，每高于1个百分点扣0.8分。
"""


def test_half_max_gate() -> None:
    gate = _parse_benchmark_gate(HALF_MAX_TEXT)
    assert gate is not None
    assert gate["gate_on"] == "biz_tech"
    assert gate["on_fail"] == "half_max"
    assert gate["half_max_ratio"] == "50"


# 样品 0 分/商技绝对分数线剔基准（商标条盒新代）
SAMPLE_GATE_TEXT = """样品部分得分为0分或（和）“商务/资信部分+技术部分”合计分值＜32分的投标人，其投标报价不纳入评标基准价的计算。
未参与评标基准价计算的投标报价可以进入（商务）报价评审。
评标基准价为各有效投标人报价的算术平均价。
每低1个百分点扣0.2分；每高1个百分点扣1.0分。扣完为止。
"""


def test_sample_composite_gate_absolute_score() -> None:
    parsed = parse_price_formula_text(SAMPLE_GATE_TEXT)
    assert parsed["benchmark_method"] == "average"
    gate = parsed["benchmark_gate"]
    assert gate["gate_on"] == "sample_or_composite"
    assert gate["min_ratio"] == "32"
    assert gate["ratio_kind"] == "absolute"
    assert gate["on_fail"] == "exclude"
    assert gate["still_reviewable"] is True


def test_trim_tiers_none_for_single_tier() -> None:
    """单档截尾不产 tiers（走旧键），与 test_normalize_package 同口径。"""
    assert _parse_trim_tiers("若有效投标人＞5个，则全部有效投标人最终报价扣除一个最高价和一个最低价后的算术平均值为最佳报价值。") is None


def test_outlier_policy_requires_recompute_clause() -> None:
    """没有"剔除…重新计算"语境不产 outlier_policy（不猜阈值）。"""
    assert _parse_outlier_policy("报价高于最佳报价的两倍其商务报价得分为0分。") is None


# --- P0-D 校验器 --------------------------------------------------------------


def _price_crit(ext: dict) -> dict:
    return {
        "code": "P1", "category": "price", "name": "报价分", "score_type": "formula",
        "is_veto": False, "max_score": Decimal("50"),
        "formula": {
            "formula_type": "deviation_deduct", "benchmark_method": "average_trimmed",
            "k": Decimal("1"), "params_json": ext,
        },
    }


def _codes(criteria: list[dict]) -> set[str]:
    findings = run_validators({"package": {"total_max": 100}, "criteria": criteria})
    return {f.code for f in findings}


def test_validator_trim_tiers_malformed() -> None:
    assert "PRICE_TRIM_TIERS_MALFORMED" in _codes(
        [_price_crit({"deduct_rate_down": "0.2", "trim_tiers": [[10, 2], [5, 1]]})]
    )
    assert "PRICE_TRIM_TIERS_MALFORMED" not in _codes(
        [_price_crit({"deduct_rate_down": "0.2", "trim_tiers": [[5, 0], [10, 1], [None, 2]]})]
    )


def test_validator_gate_incomplete() -> None:
    assert "PRICE_GATE_INCOMPLETE" in _codes(
        [_price_crit({"deduct_rate_down": "0.2",
                      "benchmark_gate": {"min_ratio": "0.7", "on_fail": "half_max"}})]
    )
    assert "PRICE_GATE_INCOMPLETE" not in _codes(
        [_price_crit({"deduct_rate_down": "0.2",
                      "benchmark_gate": {"min_ratio": "70", "ratio_kind": "percent",
                                         "gate_on": "tech", "on_fail": "exclude"}})]
    )


def test_validator_outlier_incomplete_warns() -> None:
    assert "PRICE_OUTLIER_POLICY_INCOMPLETE" in _codes(
        [_price_crit({"deduct_rate_down": "0.2", "outlier_policy": {"on_hit": "zero_and_recompute"}})]
    )


def test_validator_label_mismatch_warns() -> None:
    assert "PRICE_METHOD_LABEL_MISMATCH" in _codes(
        [_price_crit({"deduct_rate_down": "0.2",
                      "_label_mismatch": {"model": "average_trimmed", "deterministic": "average_below"}})]
    )


def test_engine_approx_covers_new_keys() -> None:
    assert "PRICE_ENGINE_APPROX" in _codes(
        [_price_crit({"deduct_rate_down": "0.2",
                      "benchmark_gate": {"min_ratio": "70", "ratio_kind": "percent",
                                         "gate_on": "tech", "on_fail": "exclude"}})]
    )


def test_validator_ambiguous_subjectivity_warns() -> None:
    crit = {
        "code": "C1", "category": "commercial", "name": "增值服务", "score_type": "match",
        "is_veto": False, "max_score": Decimal("4"),
        "params": {"_subjectivity_hint": "objective"},
    }
    findings = run_validators({"package": {"total_max": 100}, "criteria": [crit]})
    assert "AMBIGUOUS_SUBJECTIVITY" in {f.code for f in findings}


# --- P1 引擎执行链 -------------------------------------------------------------

from decimal import Decimal as D  # noqa: E402

from app.engine.models import PriceBid  # noqa: E402
from app.engine.price import compute_benchmark, compute_price_scores, _tiers_cut  # noqa: E402


def _dev_formula(**ext) -> dict:
    f = {
        "formula_type": "deviation_deduct", "benchmark_method": "average",
        "k": D(1), "max_score": D(50), "rounding": 2,
        "params_json": {"deduct_rate_down": "0.2", "deduct_rate_up": "1.0", **ext},
    }
    return f


def test_tiers_cut_lookup() -> None:
    tiers = [[5, 0], [10, 1], [None, 2]]
    assert _tiers_cut(3, tiers) == 0
    assert _tiers_cut(8, tiers) == 1
    assert _tiers_cut(12, tiers) == 2
    # 老代 15/30 边界
    old = [[15, 1], [30, 2], [None, 4]]
    assert _tiers_cut(10, old) == 1
    assert _tiers_cut(20, old) == 2
    assert _tiers_cut(40, old) == 4


def test_benchmark_trim_tiers_beats_single_tier() -> None:
    """n=12 分档应去 2 高 2 低，单档近似只去 1 高 1 低 → 基准价不同（非等差报价）。"""
    prices = [D(80), D(90), D(95), D(98), D(100), D(102),
              D(104), D(106), D(110), D(120), D(150), D(300)]
    tiers = [[5, 0], [10, 1], [None, 2]]
    base_t, note_t = compute_benchmark(prices, "average_trimmed", trim_tiers=tiers)
    base_s, _ = compute_benchmark(prices, "average_trimmed", trim_count=1, trim_threshold=5)
    assert "分档规则" in note_t
    assert base_t != base_s  # 12 家：tiers 去 2 高 2 低，单档只去 1 高 1 低


def test_benchmark_compound_trimmed_then_below() -> None:
    prices = [D(100), D(102), D(104), D(106), D(108), D(200)]
    # 首步去 1 高 1 低（6>6? trim_threshold=6 → n>6 才截，6 家不截）→ 首均=120
    base, note = compute_benchmark(
        prices, "average_trimmed_then_below", trim_count=1, trim_threshold=6
    )
    assert "第一次算术平均" in note and "二次平均" in note
    # 首均 120；≤120 的报价 {100,102,104,106,108} 均值=104
    assert base == D("104.00")


def test_outlier_zero_and_recompute() -> None:
    f = _dev_formula(outlier_policy={
        "max_mult": "2", "min_mult": "0.5", "on_hit": "zero_and_recompute",
        "source_text": "超过基准2倍或低于一半记0并剔除重算",
    })
    bids = [
        PriceBid(1, "甲", D(100)),
        PriceBid(2, "乙", D(102)),
        PriceBid(3, "丙", D(104)),
        PriceBid(4, "丁", D(106)),
        PriceBid(5, "戊", D(500)),  # 5×均值 → 离群
    ]
    comp = compute_price_scores(bids, f)
    by_id = {r.bidder_id: r for r in comp.results}
    assert by_id[5].price_score == 0
    assert "离群保护" in comp.formula_explanation
    assert "剔除后重算" in comp.formula_explanation
    # 重算基准 = 100/102/104/106 均值 103 → 甲偏离为负得更多
    assert comp.benchmark == D("103.00")
    assert by_id[1].price_score > 0


def test_outlier_params_incomplete_not_executed() -> None:
    f = _dev_formula(outlier_policy={"on_hit": "zero_and_recompute", "source_text": "x"})
    bids = [PriceBid(1, "甲", D(100)), PriceBid(2, "乙", D(101))]
    comp = compute_price_scores(bids, f)
    assert "离群保护参数不全" in comp.formula_explanation


def test_gate_exclude_keeps_score_but_drops_from_benchmark() -> None:
    f = _dev_formula(benchmark_gate={
        "min_ratio": "70", "ratio_kind": "percent", "gate_on": "tech",
        "on_fail": "exclude", "source_text": "技术分≥70%进基准",
    })
    bids = [
        PriceBid(1, "甲", D(100), gate_value=D(40), gate_basis=D(50)),   # 80% 达标
        PriceBid(2, "乙", D(90), gate_value=D(30), gate_basis=D(50)),    # 60% 未达
        PriceBid(3, "丙", D(110), gate_value=D(46), gate_basis=D(50)),   # 92% 达标
    ]
    comp = compute_price_scores(bids, f)
    # 基准价只由甲、丙构成：(100+110)/2=105（乙 90 被剔出）
    assert comp.benchmark == D("105.00")
    by_id = {r.bidder_id: r for r in comp.results}
    assert by_id[2].price_score > 0  # 仍计分供评审（未达门槛≠不得分）
    assert "未达基准价门槛" in (by_id[2].explanation or "")


def test_gate_half_max_short_circuit() -> None:
    f = _dev_formula(benchmark_gate={
        "min_ratio": "70", "ratio_kind": "percent", "gate_on": "biz_tech",
        "on_fail": "half_max", "half_max_ratio": "50", "source_text": "赋满分50%",
    })
    bids = [
        PriceBid(1, "甲", D(100), gate_value=D(40), gate_basis=D(50)),
        PriceBid(2, "乙", D(90), gate_value=D(20), gate_basis=D(50)),  # 40% 未达
    ]
    comp = compute_price_scores(bids, f)
    by_id = {r.bidder_id: r for r in comp.results}
    assert by_id[2].price_score == D("25.00")  # 50×50%
    assert "赋满分报价分的" in comp.formula_explanation


def test_gate_unknown_not_executed() -> None:
    f = _dev_formula(benchmark_gate={
        "min_ratio": "70", "ratio_kind": "percent", "gate_on": "tech",
        "on_fail": "exclude", "source_text": "技术分≥70%进基准",
    })
    bids = [PriceBid(1, "甲", D(100)), PriceBid(2, "乙", D(90))]
    comp = compute_price_scores(bids, f)
    # 分不可得 → 两家都不被门槛排除，基准=95 全量
    assert comp.benchmark == D("95.00")
    assert "门槛所需分不可得" in comp.formula_explanation


def test_gate_sample_composite_absolute() -> None:
    f = _dev_formula(benchmark_gate={
        "min_ratio": "32", "ratio_kind": "absolute", "gate_on": "sample_or_composite",
        "on_fail": "exclude", "source_text": "商技<32 剔基准",
    })
    bids = [
        PriceBid(1, "甲", D(100), gate_value=D(40)),  # 40≥32 达标
        PriceBid(2, "乙", D(90), gate_value=D(30)),   # 30<32 未达
        PriceBid(3, "丙", D(110), sample_pass=False),  # 样品 0 分
    ]
    comp = compute_price_scores(bids, f)
    assert comp.benchmark == D("100.00")  # 仅甲进基准


def test_gate_min_valid_bidders_precondition_excluded() -> None:
    """规则原文「投标有效家数超过5家…才不进入最佳报价」→ 前置条件不足不执行门槛。"""
    from app.rules.compiler import _parse_benchmark_gate

    seg = "注：1）投标有效家数超过5家，经专家评审的（商务分+技术分）达不到（商务分+技术分）满分的70%的，不进入最佳报价计算"
    gate = _parse_benchmark_gate(seg)
    assert gate is not None
    assert gate.get("min_valid_bidders") == 6  # 超过5家 → ≥6 才执行

    # 引擎侧：有效家数 5（< 6）→ 门槛不执行 → 全员进基准价
    f = _dev_formula(benchmark_gate=gate)
    bids = [
        PriceBid(1, "甲", D(100), gate_value=D(10), gate_basis=D(50)),   # 20% 但门槛不生效
        PriceBid(2, "乙", D(120), gate_value=D(8), gate_basis=D(50)),
    ]
    comp = compute_price_scores(bids, f)
    assert comp.benchmark == D("110.00")  # (100+120)/2 两家全进
    assert "不执行70%门槛" in comp.formula_explanation


def test_gate_all_excluded_falls_back_to_ungated() -> None:
    """门槛把全部投标人都排掉 → 不执行（规则自相矛盾/输入失真），禁全 0。"""
    f = _dev_formula(benchmark_gate={
        "min_ratio": "70", "ratio_kind": "percent", "gate_on": "tech",
        "on_fail": "exclude", "source_text": "技术≥70%进基准",
    })
    bids = [
        PriceBid(1, "甲", D(100), gate_value=D(10), gate_basis=D(50)),  # 20%
        PriceBid(2, "乙", D(120), gate_value=D(12), gate_basis=D(50)),  # 24%
    ]
    comp = compute_price_scores(bids, f)
    assert comp.benchmark is not None  # 护栏：不为空
    by_id = {r.bidder_id: r for r in comp.results}
    assert by_id[1].price_score > 0
    assert "规则自相矛盾" in comp.formula_explanation


# --- 2026-10-28：价格公式确定性识别（早退拆除 / 公式式扣分率 / 次低 n=2 / 未识别阻断） ---


# 公式式扣分率（语料 3/4 份）：投标报价得分（报价高于基准值）=50-（投标报价-基准值）/基准值*100*0.4
FORMULA_RATE_TEXT = """投标报价得分（报价高于基准值）=50-（投标报价-基准值）/基准值*100*0.4。
投标报价得分（报价低于基准值）=50-（基准值-投标报价）/基准值*100*0.2。
若有效投标人＞5个，则全部有效投标人最终报价扣除一个最高价和一个最低价后的算术平均值为最佳报价值。
"""


def test_formula_style_deduct_rate() -> None:
    parsed = parse_price_formula_text(FORMULA_RATE_TEXT)
    assert parsed["formula_type"] == "deviation_deduct"
    assert parsed["deduct_rate_up"] == Decimal("0.4")
    assert parsed["deduct_rate_down"] == Decimal("0.2")
    assert parsed["benchmark_method"] == "average_trimmed"


def test_benchmark_method_only_returns_benchmark_ratio() -> None:
    """只有基准法（无扣分率）→ benchmark_ratio，不再早退返回空。"""
    parsed = parse_price_formula_text("取算术平均值*0.95为最佳报价值。")
    assert parsed["formula_type"] == "benchmark_ratio"
    assert parsed["benchmark_method"] == "average"
    assert parsed["k"] == Decimal("0.95")
    assert "deduct_rate_up" not in parsed


def test_unrecognized_returns_empty() -> None:
    """完全不识别（无基准法也无扣分率）→ 空 dict，交调用方报未识别。"""
    assert parse_price_formula_text("本项目价格分由评标委员会讨论确定。") == {}


def test_second_lowest_two_bids_takes_lowest() -> None:
    """n=2 取最低价（宁波空调箱 p90：只有2家时取最低投标报价）。"""
    from app.engine.price import compute_benchmark

    two = [D("100"), D("120")]
    base, _note = compute_benchmark(two, "second_lowest", D("1"))
    assert base == D("100.00")  # 旧实现取 ordered[1]=120，与原文相反

    three = [D("100"), D("110"), D("120")]
    base3, _ = compute_benchmark(three, "second_lowest", D("1"))
    assert base3 == D("110.00")  # n=3 仍是次低


def test_engine_unknown_formula_type_returns_uncomputable() -> None:
    """未知 formula_type 不抛异常，返回"不可计算"说明。"""
    from app.engine.price import compute_price_scores

    f = {"max_score": D("50"), "formula_type": "unknown_type",
         "benchmark_method": "average", "k": D("1")}
    bids = [PriceBid(1, "甲", D(100))]
    comp = compute_price_scores(bids, f)
    by_id = {r.bidder_id: r for r in comp.results}
    assert "不可计算" in by_id[1].explanation
    assert by_id[1].price_score == D("0")


def test_validator_unrecognized_formula_finding() -> None:
    """公式未识别 → PRICE_FORMULA_UNRECOGNIZED（error）。"""
    crit = {
        "code": "P1", "category": "price", "name": "报价分", "score_type": "formula",
        "is_veto": False, "max_score": Decimal("50"),
        "formula": {"formula_type": "", "benchmark_method": "", "params_json": {}},
    }
    codes = _codes([crit])
    assert "PRICE_FORMULA_UNRECOGNIZED" in codes


def test_enrich_no_silent_default_formula_type() -> None:
    """enrich 路径：未识别的 window 不硬编码 formula_type/k。"""
    from app.rules.compiler import parse_price_formula_text

    parsed = parse_price_formula_text("价格分由评标委员会讨论确定。")
    assert parsed == {}  # 无 formula_type 可默认，交阻断


def test_engine_empty_formula_type_returns_uncomputable() -> None:
    """空 formula_type（未识别）→ 全员不可计算，不静默回退 benchmark_ratio。"""
    from app.engine.price import compute_price_scores

    f = {"max_score": D("50"), "formula_type": "",
         "benchmark_method": "average", "k": D("1")}
    bids = [PriceBid(1, "甲", D(100))]
    comp = compute_price_scores(bids, f)
    assert comp.benchmark is None
    assert "未识别" in comp.formula_explanation
    for r in comp.results:
        assert r.price_score == D("0")
        assert "不可计算" in r.explanation


# --- 真实项目回归（2026-11-11 PRJ-20261111-YIE5 烟丝仪器） -------------------
# 该包报价得分挂「商务部分（0-50 分）」下被标 commercial，类别门槛拦死整条
# 价格链路 → PRICE_FORMULA_UNRECOGNIZED + 缺 benchmark_method。原文实录作回归锚。

YIE5_PRICE_DESCRIPTION = (
    "投标价格的合理性：分析投标价格是否合理，投标价格范围是否完整，有否重大错漏项，"
    "报价口径是否一致。（注：投标人报价税率不一致时按不含税报价评审）1）进入商务报价"
    "最佳报价值需满足以下条件：（1）有效投标报价，或经修正后的有效投标报价；（2）技术"
    "部分评审得分达到技术部分总分的70%及以上；2）商务报价得分计算 最佳报价值：满足进入"
    "商务报价最佳报价值条件的全部有效投标总价中的次低价为最佳报价值。投标人评标价与最佳"
    "报价值对比，计算各投标人的报价得分：1）等于最佳报价值的评标价得满分50分；2）评标价"
    "偏离（高于或低于）最佳报价值的，按评标价偏离最佳报价值的正负百分率，计算报价得分："
    "每低1个百分点扣0.3分；每高1个百分点扣0.5分。扣完为止。采用直线插入法计算报价得分，"
    "百分率四舍五入取小数点后2位。注：有效投标报价高于最佳报价的两倍或低于最佳报价的"
    "一半，其商务报价得分为0分，并剔除该报价后重新计算得出最佳报价，然后再依此计算其它"
    "未剔除的有效投标报价的得分。"
)


def test_real_yie5_commercial_formula_forces_price_and_enriches(app_env) -> None:  # noqa: ANN001
    """commercial 标注的 formula 条目：类别强制 → enrich 解析出完整公式。"""
    from app.rules.category_map import apply_category_to_extracted
    from app.rules.compiler import enrich_extracted
    from app.rules.model import ExtractedCriterion

    c = ExtractedCriterion(
        category="commercial",
        name="商务报价得分",
        score_type="formula",
        max_score=Decimal("50"),
        description=YIE5_PRICE_DESCRIPTION,
        quote="最佳报价值：满足进入商务报价最佳报价值条件的全部有效投标总价中的次低价为最佳报价值。",
    )
    apply_category_to_extracted([c], 0)
    assert c.category == "price"
    enrich_extracted([c], "")
    assert c.formula_type == "deviation_deduct"
    assert c.benchmark_method == "second_lowest"
    assert c.deduct_rate_down == Decimal("0.3")
    assert c.deduct_rate_up == Decimal("0.5")
    assert (c.params or {}).get("benchmark_gate", {}).get("min_ratio") == "70"
    assert (c.params or {}).get("outlier_policy", {}).get("max_mult") == "2"


# --- 规则原文逐字口径回归（2025 实验室设备第一批，run 119 诊断锚） ---------------

def _lab_first_batch_formula() -> dict:
    """招标文件报价评分办法（原文）：≥6 家截 1 高 1 低后首均，对低于首均者二次均；
    等于最佳报价值 50 分、每低 1% 扣 0.4、每高 1% 扣 0.6（直线插入）；
    技术≥70%（32.2 分）才进最佳报价值计算；超 2 倍/半价记 0 剔除重算。"""
    return {
        "formula_type": "deviation_deduct", "benchmark_method": "average_trimmed_then_below",
        "k": D(1), "max_score": D(50), "rounding": 2,
        "params_json": {
            "deduct_rate_down": "0.4", "deduct_rate_up": "0.6",
            "trim_count": "1", "trim_threshold": "6", "trim_threshold_op": "ge",
            "benchmark_gate": {
                "source_text": "技术得分需达到技术部分总分的70%即32.2分及以上，未达到的不进入最佳报价值的计算",
                "gate_on": "tech", "min_ratio": "70", "ratio_kind": "percent",
                "stated_min_score": "32.2", "on_fail": "exclude",
            },
            "outlier_policy": {
                "source_text": "有效投标价格＞最佳报价*2或＜最佳报价/2，其商务报价得分为0分，剔除该报价后重新计算得出最佳报价值",
                "on_hit": "zero_and_recompute", "max_mult": "2", "min_mult": "0.5",
            },
        },
    }


def test_lab_first_batch_rule_text_reproduces_committee_scores() -> None:
    """门槛结果代入后，引擎须按规则原文逐分复现（数值由规则+报价确定性推出，回归锚）。

    门槛池 = 技术≥32.2 的两家（成尚/仪衡）→ 首均 8186477.10 → 低于首均者仅仪衡
    → 最佳报价值 8170465.00；四家均按 0.4/0.6 不对称扣率对最佳报价值计分。"""
    bids = [
        PriceBid(95, "成尚", D("8202489.20"), gate_value=D("36.36"), gate_basis=D(46)),
        PriceBid(96, "仪衡", D("8170465.00"), gate_value=D("43.14"), gate_basis=D(46)),
        PriceBid(97, "玖皇", D("8026700.02"), gate_value=D("32.04"), gate_basis=D(46)),  # 差 0.16
        PriceBid(98, "纳德", D("7107700.00"), gate_value=D("26.92"), gate_basis=D(46)),
    ]
    comp = compute_price_scores(bids, _lab_first_batch_formula(), strict=True)
    assert comp.benchmark == D("8170465.00")
    by_id = {r.bidder_id: r for r in comp.results}
    assert by_id[96].price_score == D("50.00")
    assert by_id[95].price_score == D("49.76")
    assert by_id[98].price_score == D("44.80")
    assert by_id[97].price_score == D("49.30")
    assert by_id[97].excluded_from_benchmark and by_id[98].excluded_from_benchmark
    assert not by_id[95].excluded_from_benchmark and not by_id[96].excluded_from_benchmark
    # 门槛失败者仍按扣分率计分（未达门槛≠不得分），且说明标注
    assert "未达基准价门槛" in (by_id[98].explanation or "")


def test_lab_first_batch_no_gate_would_pick_cheapest_as_benchmark() -> None:
    """反向锚：门槛缺席时最佳报价值会落到最低价（run 119 的错误形态）——
    同一组报价必须因门槛结果不同而得出不同基准价，证明门槛是价格分的决定性输入。"""
    no_gate = _lab_first_batch_formula()
    no_gate = {**no_gate, "params_json": {**no_gate["params_json"]}}
    no_gate["params_json"].pop("benchmark_gate")
    bids = [
        PriceBid(95, "成尚", D("8202489.20")),
        PriceBid(96, "仪衡", D("8170465.00")),
        PriceBid(97, "玖皇", D("8026700.02")),
        PriceBid(98, "纳德", D("7107700.00")),
    ]
    comp = compute_price_scores(bids, no_gate, strict=True)
    assert comp.benchmark == D("7107700.00")  # 无门槛 → 最低价成基准（错误形态）


def test_test2_effective_bidder_pool_reproduces_manual_price_scores() -> None:
    """7家递交、2家无效、5家有效：门槛/去极值均按5家有效标判断。"""
    formula = parse_price_formula_text(MM_TEXT)
    formula["params_json"] = {
        "deduct_rate_down": formula.pop("deduct_rate_down"),
        "deduct_rate_up": formula.pop("deduct_rate_up"),
        "trim_count": formula.pop("trim_count"),
        "trim_threshold": formula.pop("trim_threshold"),
        "trim_tiers": formula.pop("trim_tiers"),
        "benchmark_gate": formula.pop("benchmark_gate"),
        "outlier_policy": formula.pop("outlier_policy"),
        "special_rules": formula.pop("special_rules"),
    }
    formula.update({
        "max_score": Decimal("50"),
        "upper_bound": Decimal("50"),
        "lower_bound": Decimal("0"),
        "rounding": 2,
        "exclude_invalid": True,
    })
    prices = [
        ("科通", Decimal("4296180"), False),
        ("速腾", Decimal("4754100"), False),
        ("安保", Decimal("4951260"), False),
        ("西川", Decimal("4131668"), False),
        ("集服", Decimal("4968432"), False),
        ("金程", Decimal("4401120"), True),
        ("卓高", Decimal("4017400"), True),
    ]
    bids = [PriceBid(i + 1, name, price, excluded) for i, (name, price, excluded) in enumerate(prices)]
    comp = compute_price_scores(bids, formula, strict=True)
    assert comp.benchmark == Decimal("4389311.60")
    by_name = {row.name: row for row in comp.results}
    expected = {
        "科通": Decimal("49.15"),
        "速腾": Decimal("43.35"),
        "安保": Decimal("39.76"),
        "西川": Decimal("47.65"),
        "集服": Decimal("39.44"),
    }
    for name, score in expected.items():
        assert by_name[name].price_score == score
        assert not by_name[name].excluded_from_benchmark
    assert by_name["金程"].excluded_from_benchmark
    assert by_name["卓高"].excluded_from_benchmark


# --- P0-4（2026-12-09 西奥001 实证）通用措辞扩展 ------------------------------

XIAO_PCT_TEXT = (
    "所有通过初步评审和本章第2.2.4（3）目评审合格的投标人，投标报价得本附表第2.2.1 "
    "项规定分值的满分63 分。在此基础上，投标报价与评标基准价相比，每增加1%扣0.5 分，"
    "每减少1%扣0.25 分，扣完为止。按插入法计算得分。"
)


def test_pct_rates_both_directions() -> None:
    """百分比扣率双向（西奥001 p49 实录措辞，旧实现只认「个百分点」）。"""
    parsed = parse_price_formula_text(XIAO_PCT_TEXT)
    assert parsed["deduct_rate_up"] == Decimal("0.5")
    assert parsed["deduct_rate_down"] == Decimal("0.25")
    assert parsed["formula_type"] == "deviation_deduct"


def test_pct_rate_below_basis() -> None:
    """「每低于评标基准价1%，扣0.5 分」→ deduct_rate_down（旧电梯实录）。"""
    parsed = parse_price_formula_text(
        "旧电梯回收处置报价与评标基准价相比，等于评标基准价的得2 分，"
        "每低于评标基准价1%，扣0.5 分，以此类推，扣完为止。"
    )
    assert parsed["deduct_rate_down"] == Decimal("0.5")


XIAO_TRIM_TEXT = (
    "所有通过初步评审和本章第2.2.4（3）目评审合格的投标人的投标报价（或暂定投标报价）中"
    "去掉六分之一（不能整除的按小数点前整数取整，不足六家报价则不去掉）的最低价和"
    "相同家数的最高价后计算出的算术平均值，即为本项目投标报价的评标基准价。"
)


def test_trim_fraction_average() -> None:
    """分数形态截尾（西奥001 p43 实录）：average_trimmed + trim_ratio=1/6。"""
    parsed = parse_price_formula_text(XIAO_TRIM_TEXT)
    assert parsed["benchmark_method"] == "average_trimmed"
    assert parsed["trim_ratio"] == Decimal(1) / Decimal(6)
    assert parsed.get("trim_threshold") == 6       # 「不足六家…不去掉」（中文数字）
    assert parsed.get("trim_threshold_op") == "ge"
    # 不写 trim_count：引擎里 count 优先级高于 ratio，会盖掉比例截尾
    assert "trim_count" not in parsed


def test_trim_fraction_tolerates_column_junk() -> None:
    """PDF 双栏把相邻列头插进句中（p43 实录形态）仍要识别截尾。"""
    junk = XIAO_TRIM_TEXT.replace("则不去掉", "则电梯投标总报不去掉")
    parsed = parse_price_formula_text(junk)
    assert parsed["benchmark_method"] == "average_trimmed"
    assert parsed["trim_ratio"] == Decimal(1) / Decimal(6)


def test_highest_basis() -> None:
    """最高价基准（旧电梯 p44 实录：「…最高的报价，即为…评标基准价」）。"""
    parsed = parse_price_formula_text(
        "所有通过初步评审合格的投标人（招标人设有最低限价的，则旧电梯回收处置报价低于于"
        "最低限价的除外）的旧电梯回收处置报价最高的报价，即为本项目投标报价的评标基准价。"
    )
    assert parsed["benchmark_method"] == "highest"


def test_highest_basis_alternate_wording() -> None:
    assert parse_price_formula_text(
        "本项目以有效投标人最高报价为评标基准价。"
    )["benchmark_method"] == "highest"


def test_parse_no_downgrade_when_trim_signal_unparsed() -> None:
    """强截尾信号在而解析不出 → 不降级 average（宁缺勿错，交阻断/人工）。"""
    assert parse_price_formula_text(
        "去掉某比例的最高最低后的算术平均值为评标基准价。"
    ) == {}
    # 对照：无截尾信号的普通平均仍识别
    assert parse_price_formula_text(
        "评标基准价为全部有效投标报价的算术平均值。"
    )["benchmark_method"] == "average"


def test_enrich_name_anchored_highest_basis() -> None:
    """名称回查：2.2.2 基准句与评分句分处两页时，基准法仍要修正为 highest。"""
    from app.rules.compiler import enrich_extracted
    from app.rules.model import ExtractedCriterion

    quote = (
        "旧电梯回收处置报价与评标基准价相比，等于评标基准价的得2 分，"
        "每低于评标基准价1%，扣0.5 分，以此类推，扣完为止。按插入法计算得分。"
    )
    tender = (
        "2.2.2 评标基准价计算方法\n旧电梯回收处置报价评分标准（2 分）\n"
        "所有通过初步评审合格的投标人的旧电梯回收处置报价最高的报价，"
        "即为本项目投标报价的评标基准价。\n"
        "……（中间若干页）……\n"
        f"旧电梯回收处置报价\n{quote}\n"
    )
    c = ExtractedCriterion(
        name="旧电梯回收处置报价", category="price", score_type="formula",
        max_score=Decimal("2"), benchmark_method="average",  # 模型自报（错）
        quote=quote, description="",
    )
    enrich_extracted([c], tender)
    assert c.benchmark_method == "highest", "名称回查应修正基准法"
    assert c.deduct_rate_down == Decimal("0.5")
    # 基准句并入 _price_source → 冻结前 _check_formula_source 能看到并仲裁
    assert "最高的报价" in ((c.params or {}).get("_price_source") or "")


def test_enrich_trim_fraction_ratio_written() -> None:
    """enrich 落 trim_ratio（不落 trim_count），供引擎比例截尾。"""
    from app.rules.compiler import enrich_extracted
    from app.rules.model import ExtractedCriterion

    tender = f"电梯投标报价评分标准\n{XIAO_TRIM_TEXT}\n"
    c = ExtractedCriterion(
        name="电梯投标报价", category="price", score_type="formula",
        max_score=Decimal("63"), quote=XIAO_TRIM_TEXT, description="",
    )
    enrich_extracted([c], tender)
    assert c.benchmark_method == "average_trimmed"
    assert c.trim_ratio == Decimal(1) / Decimal(6)
    assert c.trim_count is None, "比例截尾不得同时写 count（count 优先会盖掉比例）"


# --- P0-5：enrich 只补缺不覆盖 ------------------------------------------------

def _conflict_criterion():
    from app.rules.model import ExtractedCriterion

    text = XIAO_PCT_TEXT + "\n评标基准价为全部有效投标报价的算术平均值。\n"
    c = ExtractedCriterion(
        name="电梯投标报价", category="price", score_type="formula",
        max_score=Decimal("63"), formula_type="deviation_deduct",
        benchmark_method="average_trimmed",  # 模型自报（与窗口解析冲突）
        quote=text, description="",  # 窗口 = 自身文本，须含冲突句
    )
    return c, text


def test_enrich_fill_only_keeps_llm_and_traces_conflict() -> None:
    """P0-5 默认：窗口解析冲突不覆盖模型值，留 _label_mismatch 痕。"""
    from app.rules.compiler import enrich_extracted

    c, text = _conflict_criterion()
    enrich_extracted([c], text)
    # 窗口解析给出 average（算术平均）——fill-only 下不得覆盖模型的截尾平均
    assert c.benchmark_method == "average_trimmed"
    assert c.formula_type == "deviation_deduct"
    trace = (c.params or {}).get("_label_mismatch") or {}
    assert trace.get("deterministic") == "average"
    assert trace.get("model") == "average_trimmed"


def test_enrich_fill_only_switch_off_restores_override(monkeypatch) -> None:
    """开关置 0 回退旧行为：确定性值覆盖模型值（单点可回退）。"""
    from app.rules.compiler import enrich_extracted

    monkeypatch.setenv("BID_EVAL_ENRICH_FILL_ONLY", "0")
    c, text = _conflict_criterion()
    enrich_extracted([c], text)
    assert c.benchmark_method == "average", "开关关闭时应恢复旧覆盖行为"


def test_enrich_fill_only_fills_empty_fields() -> None:
    """fill-only 不是不写：模型没给的字段仍由确定性解析补齐。"""
    from app.rules.compiler import enrich_extracted
    from app.rules.model import ExtractedCriterion

    text = XIAO_TRIM_TEXT + "\n每增加1%扣0.5 分，每减少1%扣0.25 分。\n"
    c = ExtractedCriterion(
        name="电梯投标报价", category="price", score_type="formula",
        max_score=Decimal("63"), quote=text, description="",
        # 模型全空
    )
    enrich_extracted([c], text)
    assert c.benchmark_method == "average_trimmed"
    assert c.trim_ratio == Decimal(1) / Decimal(6)
    assert c.deduct_rate_up == Decimal("0.5")
    assert c.deduct_rate_down == Decimal("0.25")


# --- P0-7：引擎 highest 基准法 -------------------------------------------------

def test_benchmark_highest() -> None:
    base, expl = compute_benchmark(
        [Decimal("100"), Decimal("90"), Decimal("120")], "highest", Decimal("1"))
    assert base == Decimal("120")
    assert "最高" in expl


def test_price_scores_highest_basis_below_deduct() -> None:
    """旧电梯形态端到端：最高报价为基准 + 每低于基准 1% 扣 0.5 分（strict 通过）。"""
    formula = {
        "formula_type": "deviation_deduct",
        "benchmark_method": "highest",
        "max_score": Decimal("2"),
        "upper_bound": Decimal("2"),
        "lower_bound": Decimal("0"),
        "exclude_invalid": True,
        "rounding": 2,
        "params_json": {
            "deduct_rate_down": Decimal("0.5"),
            "deduct_rate_up": Decimal("0"),
        },
    }
    bids = [
        PriceBid(1, "甲", Decimal("100")),
        PriceBid(2, "乙", Decimal("90")),
        PriceBid(3, "丙", Decimal("120")),
    ]
    comp = compute_price_scores(bids, formula, strict=True)
    assert comp.benchmark == Decimal("120"), "strict 校验应放行 highest 并按最高价算基准"
    by_name = {r.name: r for r in comp.results}
    assert by_name["丙"].price_score == Decimal("2"), "基准价本身得满分"
    assert by_name["甲"].price_score == Decimal("0"), "低 16.7%×0.5 扣分超满分 → 截到下限"
    assert by_name["乙"].price_score == Decimal("0")
