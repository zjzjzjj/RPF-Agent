# -*- coding: utf-8 -*-
"""P1-E 新计分原语：属性分档 / 偏离表逐条扣分 / 值档位 / 线性步进 + 参数推断。

规则文本阈值全部来自 fixture 原文（语料句式），投标人侧事实从 BidFacts.text
确定性抽取——单测离线跑，不依赖 LLM。
"""
from __future__ import annotations

from decimal import Decimal

from app.engine.facts import BidFacts
from app.engine.objective import (
    _extract_response_hours,
    score_attribute_tier,
    score_deviation_deduct_table,
    score_value_linear,
    score_value_tier,
)
from app.rules.check_infer import infer_engine_params


def _facts(text: str, **kw) -> BidFacts:
    return BidFacts(text=text, **kw)


# --- infer_engine_params（规则文本 → params，只认明示） ------------------------

def test_infer_deviation_deduct_table() -> None:
    text = "按《技术偏离表》响应情况评审：每缺失一条扣 2 分，每负偏离一条扣 1 分，正偏离不加分，最低 0 分。"
    p = infer_engine_params(text)
    assert p["engine"] == "deviation_deduct_table"
    assert p["per_missing"] == "2"
    assert p["per_negative"] == "1"


def test_infer_value_tier_response_hours() -> None:
    text = "承诺 2 小时内到现场得 3 分，4 小时内得 2 分，6 小时内得 1 分，超出不得分。"
    p = infer_engine_params(text)
    assert p["engine"] == "value_tier"
    assert p["field"] == "response_hours"
    assert p["tiers"] == [
        {"max_value": "2", "score": "3"},
        {"max_value": "4", "score": "2"},
        {"max_value": "6", "score": "1"},
    ]


def test_infer_value_linear_warranty() -> None:
    text = "满足 1 年质保期以外，每额外增加 12 个月质保期加 1 分，最高 2 分。"
    p = infer_engine_params(text)
    assert p["engine"] == "value_linear"
    assert p["field"] == "warranty_months"
    assert p["base"] == "12"
    assert p["step"] == "12"
    assert p["per"] == "1"
    assert p["cap"] == "2"


def test_infer_attribute_tier_years() -> None:
    text = "项目负责人具有 5 年及以上工作经验得 3 分，4 年及以上得 2 分，3 年及以上得 1 分。"
    p = infer_engine_params(text)
    assert p["engine"] == "attribute_tier"
    assert p["attr"] == "years"
    assert {"min": "5", "score": "3"} in p["tiers"]
    assert {"min": "3", "score": "1"} in p["tiers"]


def test_infer_none_for_ordinary_count() -> None:
    """普通业绩计数不误触发新原语（≥2 档句式才认）。"""
    assert infer_engine_params(
        "自 2021 年 1 月 1 日以来同类业绩每个得 1 分，最高 4 分，合同金额 100 万元以上。"
    ) == {}


# --- score_deviation_deduct_table ---------------------------------------------

DEV_TEXT = """三、技术偏离表
序号 | 招标要求 | 投标响应 | 偏离情况
1 | 过滤精度≤5μm | ≤5μm | 无偏离
2 | 流量≥100L/min | 80L/min | 负偏离
3 | 材质 316L | 未提供 | 负偏离
4 | 接口 DN50 | DN50 | 无偏离
"""


def test_deviation_deduct_counts_and_caps() -> None:
    c = {"max_score": Decimal("20")}
    params = {"engine": "deviation_deduct_table", "per_missing": "2", "per_negative": "1"}
    r = score_deviation_deduct_table(c, params, _facts(DEV_TEXT))
    # 4 行；missing=1（行3）→ 行3 同时命中"未提供"与"负偏离"按 missing 归类（neg 优先不重复）
    # missing 判定排除了命中 neg 的行 → missing=0？行3 含"负偏离"→归 neg。
    # 期望：negative={行2,行3}=2 → deduct=2×1=2 → 18
    assert r.score == Decimal("18")
    assert r.conflict is True
    assert r.unresolved is None


def test_deviation_no_table_unresolved() -> None:
    c = {"max_score": Decimal("20")}
    params = {"engine": "deviation_deduct_table", "per_missing": "2"}
    r = score_deviation_deduct_table(c, params, _facts("本投标文件无偏离表内容。"))
    assert r.unresolved == "no_facts"
    assert r.conflict is True


def test_deviation_missing_params_field_missing() -> None:
    r = score_deviation_deduct_table(
        {"max_score": Decimal("20")}, {"engine": "deviation_deduct_table"},
        _facts(DEV_TEXT),
    )
    # per 缺省=0 → 不扣分（参数未给视为不适用扣分），不是 field_missing
    assert r.unresolved is None
    assert r.score == Decimal("20")


# --- run 119 回归：真实偏离表形态（目录中毒 / 多行抽取 / 规则引文排除） -----------

TOC_QUOTE_THEN_TABLE = """投标文件目录
2.1 投标保证金汇款凭证 ................................... 10
2.4 技术偏离表 ........................................... 25
2.5 投标产品附加功能说明表 ............................... 48

评标办法响应表：技术指标符合性——根据用户需求书中条款，按照所选投标设备的
技术性能一一填写《2.4 技术偏离表》中技术参数，每缺失一条扣两分，每负偏离
一条扣一分，正偏离不加分。见投标文件（63）页

2.4 商务技术偏离表
项目名称：测试项目
序号 | 招标文件要求 | 投标文件的响应 | 偏离说明
1 | 过滤精度≤5μm | 过滤精度≤5μm | 无偏离
2 | 流量≥100L/min | 流量 80L/min | 负偏离
3 | 材质 316L | 材质 316L | 无偏离
4 | 接口 DN50 | 接口 DN40 | 负偏离
5 | 转速 14000rpm | 转速 14000rpm | 无偏离
注：投标人应根据招标文件要求详细填写本表，如果未填写，将作无效标处理
"""


def test_deviation_toc_and_rule_quote_do_not_poison_counting() -> None:
    """run 119 形态：目录/规则引文里的"偏离表"命中不得抢走真实表的行计数。"""
    c = {"max_score": Decimal("20")}
    params = {"engine": "deviation_deduct_table", "per_missing": "2", "per_negative": "1"}
    r = score_deviation_deduct_table(c, params, _facts(TOC_QUOTE_THEN_TABLE))
    # 真实表 5 行：负偏离 2（行2/4）→ 扣 2×1=2 → 18；目录/引文/注脚不计
    assert r.score == Decimal("18")
    assert r.unresolved is None


MULTILINE_TOKEN_TABLE = """2.4 商务技术偏离表
序
号
招标文
件条目
号
招标文件要求
投标文件的响应
偏离
说明
1
第三部分用户需求书
功能与用途：快速研磨破碎
功能与用途：快速研磨破碎
无偏离
2
第三部分用户需求书
速度：至少包含4-10 m/s
速度：包含0.8-10 m/s
正偏离
3
第三部分用户需求书
最大离心力：25,155
最大离心力：22132
负偏离
4
第三部分用户需求书
精度达±1 rpm
精度达±1 rpm
无偏离
5
第三部分用户需求书
升速：<2 s
升速：<3 s
负偏离
注：针对以上表格填写内容提供相关证明材料
"""


def test_deviation_multiline_token_rows_counted() -> None:
    """PyMuPDF 多行抽取形态：状态词独占行，每词恰一行 → 行数=词数。"""
    c = {"max_score": Decimal("20")}
    params = {"engine": "deviation_deduct_table", "per_missing": "2", "per_negative": "1"}
    r = score_deviation_deduct_table(c, params, _facts(MULTILINE_TOKEN_TABLE))
    # 5 行状态词：负偏离 2 → 扣 2 → 18
    assert r.score == Decimal("18")
    assert r.unresolved is None


def test_deviation_missing_rows_without_status_token() -> None:
    """响应列写"未提供"且无状态词的行按缺失计（每条扣缺失率）。"""
    text = """2.4 技术偏离表
序号 | 招标文件要求 | 投标文件的响应 | 偏离说明
1 | 过滤精度≤5μm | 未提供 |
2 | 流量≥100L/min | 流量 80L/min | 负偏离
3 | 材质 316L | 材质 316L | 无偏离
"""
    c = {"max_score": Decimal("20")}
    params = {"engine": "deviation_deduct_table", "per_missing": "2", "per_negative": "1"}
    r = score_deviation_deduct_table(c, params, _facts(text))
    # 缺失 1（行1）×2 + 负偏离 1（行2）×1 = 扣 3 → 17
    assert r.score == Decimal("17")


def test_deviation_certificates_field_counts_certs_not_rows() -> None:
    """c31 形态（缺一个扣0.5分）：按有效证书份数计分，不数偏离行。"""

    class _F:
        certificates = [{"name": "计量检校证书1"}, {"name": "计量检校证书2"}, {"name": "计量检校证书3"}]
        text = ""

    c = {"max_score": Decimal("4")}
    params = {"engine": "deviation_deduct_table", "per_missing": "0.5", "field": "certificates"}
    r = score_deviation_deduct_table(c, params, _F())
    # 3 份 ×0.5 = 1.5（人工口径一致）
    assert r.score == Decimal("1.5")


def test_deviation_certificates_unseen_gives_unresolved_zero() -> None:
    """证书为扫描件/未检出：不冒充满分，unresolved 显式暂定 0 待人工核对。"""

    class _F:
        certificates = []
        text = "投标文件正文"

    c = {"max_score": Decimal("4")}
    params = {"engine": "deviation_deduct_table", "per_missing": "0.5", "field": "certificates"}
    r = score_deviation_deduct_table(c, params, _F())
    assert r.score == Decimal("0")
    assert r.unresolved == "no_facts"


# --- score_value_tier / score_value_linear ------------------------------------

HOURS_TEXT = "我方承诺：故障响应时间 2 小时内到现场，4 小时内恢复运行。"


def test_value_tier_hit_and_miss() -> None:
    params = {
        "engine": "value_tier", "field": "response_hours", "direction": "lower_better",
        "tiers": [
            {"max_value": "2", "score": "3"},
            {"max_value": "4", "score": "2"},
            {"max_value": "6", "score": "1"},
        ],
    }
    r = score_value_tier({"max_score": Decimal("3")}, params, _facts(HOURS_TEXT))
    assert r.score == Decimal("3")
    assert r.conflict is True

    # 8 小时 → 不落任何档 → 0 分 + conflict
    r2 = score_value_tier(
        {"max_score": Decimal("3")}, params,
        _facts("我方响应时间为 8 小时内到达。"),
    )
    assert r2.score == 0
    assert r2.conflict is True


def test_value_tier_no_value_unresolved() -> None:
    params = {
        "engine": "value_tier", "field": "response_hours",
        "tiers": [{"max_value": "2", "score": "3"}],
    }
    r = score_value_tier({"max_score": Decimal("3")}, params, _facts("无承诺文本"))
    assert r.unresolved == "no_facts"


def test_value_linear_warranty_capped() -> None:
    params = {
        "engine": "value_linear", "field": "warranty_months",
        "base": "12", "step": "12", "per": "1", "cap": "2",
    }
    # 3 年=36 月 → (36-12)/12=2 → 2 分（封顶 2）
    r = score_value_linear(
        {"max_score": Decimal("2")}, params,
        _facts("本项目提供 3 年免费保修服务。"),
    )
    assert r.score == Decimal("2")
    assert r.conflict is True
    # 1 年 → 0 步 → 0 分
    r2 = score_value_linear(
        {"max_score": Decimal("2")}, params,
        _facts("质保期：1 年。"),
    )
    assert r2.score == Decimal("0")
    # 5 年=60 月 → 4 步 → 4 分被 cap 2 封顶
    r3 = score_value_linear(
        {"max_score": Decimal("5")}, params,
        _facts("免费保修 5 年。"),
    )
    assert r3.score == Decimal("2")


# --- 承诺值抽取窗口化（2026-11-02 run77 c54 实证） ----------------------------

RUN77_FULL = (
    "商务技术偏离表\n"
    "应急服务：根据实际情况，在现场运维人员无法处理用户提出的问题时，"
    "派遣高级技术人员8 小时到达现场，24 小时之内系统恢复正常；\n"
    "…（中间 300 页正文）…\n"
    "2.11.4.2.服务承诺\n"
    "7.我公司承诺提供应急服务：根据实际情况，在系统发生驻场运维人员无法解决的"
    "重大故障时，派遣远程服务团队在4 小时到达现场，24 小时之内系统恢复正常。"
)
RUN77_WINDOW = (
    "2.11.4.2.服务承诺\n"
    "7.我公司承诺提供应急服务：根据实际情况，在系统发生驻场运维人员无法解决的"
    "重大故障时，派遣远程服务团队在4 小时到达现场，24 小时之内系统恢复正常。"
)

_TIERS = {
    "engine": "value_tier", "field": "response_hours", "direction": "lower_better",
    "tiers": [
        {"max_value": "4", "score": "4"},
        {"max_value": "5", "score": "3"},
        {"max_value": "6", "score": "2"},
        {"max_value": "7", "score": "1"},
    ],
}


def test_value_tier_window_beats_deviation_first_match() -> None:
    """run77 c54：偏离表"8小时"在前、承诺函"4小时"在后。窗口（承诺函页）
    必须选出 4 → 满分；旧首匹配拿走 8 → 0 分误判。"""
    r = score_value_tier(
        {"max_score": Decimal("4"), "value_window_text": RUN77_WINDOW},
        _TIERS, _facts(RUN77_FULL),
    )
    assert r.score == Decimal("4"), r.detail


def test_value_tier_no_window_context_priority() -> None:
    """无窗口时弃首匹配改语境排序：承诺同句的"4小时"胜过偏离表的"8小时"。"""
    r = score_value_tier({"max_score": Decimal("4")}, _TIERS, _facts(RUN77_FULL))
    assert r.score == Decimal("4"), r.detail


def test_value_tier_window_miss_falls_back_full_text() -> None:
    """窗口里没有值（索引指针解析错位）→ 回退全文，仍按语境取值。"""
    r = score_value_tier(
        {"max_score": Decimal("4"), "value_window_text": "窗口里只有培训计划没有承诺"},
        _TIERS, _facts(RUN77_FULL),
    )
    assert r.score == Decimal("4"), r.detail


def test_response_hours_divergent_values_visible() -> None:
    """多值分歧并列进片段（可复算），取语境最优。"""
    value, snippet = _extract_response_hours(RUN77_FULL)
    assert value == Decimal("4")
    assert "多值分歧" in snippet


def test_response_hours_labeled_preferred() -> None:
    """带标签值（响应时间：2 小时）语境分最高。"""
    value, _ = _extract_response_hours(
        "服务承诺书：我方承诺重大故障远程服务团队在4 小时到达现场。响应时间：2 小时。"
    )
    assert value == Decimal("2")


# --- score_attribute_tier -----------------------------------------------------

def test_attribute_tier_cert_name_differentiated() -> None:
    """逐证不同分（G7）：ITSS 1 分 / ISO27001 1 分 / 其余不计；按名称匹配。"""
    params = {
        "engine": "attribute_tier", "attr": "cert_name",
        "tiers": [
            {"match": "ITSS", "score": "1"},
            {"match": "ISO27001", "score": "1"},
            {"match": "CMMI3", "score": "2"},
        ],
    }
    facts = _facts("", certificates=["ITSS三级证书", "ISO27001:2018", "ISO9001", "CMMI3"])
    r = score_attribute_tier({"max_score": Decimal("4")}, params, facts)
    assert r.score == Decimal("4")  # 1+1+2（ISO9001 不命中）
    assert r.conflict is True


def test_attribute_tier_cert_capped() -> None:
    params = {
        "engine": "attribute_tier", "attr": "cert_name",
        "tiers": [{"match": "ITSS", "score": "3"}],
    }
    facts = _facts("", certificates=["ITSS三级", "ITSS二级"])
    r = score_attribute_tier({"max_score": Decimal("4")}, params, facts)
    assert r.score == Decimal("4")  # 3+3 封顶 4


def test_attribute_tier_person_years_no_facts() -> None:
    """人员年限口径缺 person_attributes → no_facts 不猜测（不是 0 分结论）。"""
    params = {
        "engine": "attribute_tier", "attr": "years",
        "tiers": [{"min": "5", "score": "3"}, {"min": "4", "score": "2"}],
    }
    r = score_attribute_tier({"max_score": Decimal("3")}, params, _facts("任意文本"))
    assert r.unresolved == "no_facts"


def test_attribute_tier_person_years_scoring() -> None:
    params = {
        "engine": "attribute_tier", "attr": "years",
        "tiers": [{"min": "5", "score": "3"}, {"min": "4", "score": "2"}],
    }
    facts = _facts("", person_attributes=[
        {"name": "张三", "years": "6"},
        {"name": "李四", "years": "4"},
    ])
    r = score_attribute_tier({"max_score": Decimal("6")}, params, facts)
    assert r.score == Decimal("5")  # 3 + 2
    assert r.unresolved is None


# --- R0 客观分路由执行（2026-11-03 run78）：双向防线 -------------------------
# 用友式（材料/承诺在不许清零）+ 德勤式（抽不到事实不许满额）。

def test_value_tier_window_promise_scores_full() -> None:
    """用友式：承诺函窗口「4小时内到达」→ 4 分（偏离表干扰值不再首匹配抢分）。"""
    from decimal import Decimal as D

    crit = {"max_score": D("4"),
            "value_window_text": "服务承诺函：我公司承诺远程服务团队在4 小时内到达现场。"}
    params = {"engine": "value_tier", "field": "response_hours",
              "direction": "lower_better",
              "tiers": [{"max_value": "4", "score": "4"}, {"max_value": "5", "score": "3"},
                        {"max_value": "6", "score": "2"}, {"max_value": "7", "score": "1"}]}
    facts = _facts("偏离表：响应时间 8 小时（通用条款）")  # 全文只有干扰值
    r = score_value_tier(crit, params, facts)
    assert r.score == D("4")  # 窗口优先于全文


def test_value_tier_no_promise_value_zero_no_facts() -> None:
    """德勤式：抽不到承诺值 → 0 + no_facts（不猜、不给印象分）。"""
    from decimal import Decimal as D

    crit = {"max_score": D("4")}
    params = {"engine": "value_tier", "field": "response_hours",
              "tiers": [{"max_value": "4", "score": "4"}]}
    facts = _facts("我公司提供周到的现场服务。")  # 无任何小时承诺
    r = score_value_tier(crit, params, facts)
    assert r.score == D("0")
    assert r.unresolved == "no_facts"


def test_attribute_tier_cert_level_scoring() -> None:
    """用友式：证书名带等级「（三级）」→ 命中「三级及以上」档 2 分。"""
    from decimal import Decimal as D

    from app.engine.facts import BidFacts

    crit = {"max_score": D("2")}
    params = {"engine": "attribute_tier", "attr": "cert_level",
              "tiers": [{"match_any": ["一级", "二级", "三级"], "score": "2"},
                        {"match_any": ["四级"], "score": "1"}]}
    facts = BidFacts(text="")
    facts.certificates = ["ITSS信息技术服务标准符合性证书（三级）"]
    r = score_attribute_tier(crit, params, facts)
    assert r.score == D("2")

    facts4 = BidFacts(text="")
    facts4.certificates = ["ITSS信息技术服务标准符合性证书（四级）"]
    r4 = score_attribute_tier(crit, params, facts4)
    assert r4.score == D("1")


def test_attribute_tier_cert_level_no_certs_zero_no_facts() -> None:
    """德勤式：无证书清单 → 0 + no_facts。"""
    from decimal import Decimal as D

    from app.engine.facts import BidFacts

    crit = {"max_score": D("2")}
    params = {"engine": "attribute_tier", "attr": "cert_level",
              "tiers": [{"match_any": ["三级"], "score": "2"}]}
    facts = BidFacts(text="")
    r = score_attribute_tier(crit, params, facts)
    assert r.score == D("0")
    assert r.unresolved == "no_facts"


def test_run_check_unknown_type_falls_through() -> None:
    """存量降级路径锁死：围串标功能下线后，冻结包里残留的 check_type
    （如 collusion_check）不得崩、不得误判——run_check fallthrough 一律
    unknown + need_human（转人工/LLM 裁决）。"""
    from app.engine.objective import run_check

    facts = BidFacts(text="")
    for stale_type in ("collusion_check", "some_future_check"):
        r = run_check(stale_type, {}, facts)
        assert r.status == "unknown", r
        assert r.need_human is True
        assert "未知检查类型" in r.message


def test_infer_deviation_deduct_chinese_numerals_and_missing_one() -> None:
    """P0-4（测试10 run113）：'扣两分/扣一分'中文数字与'缺一个扣0.5分'变体可推断。"""
    p = infer_engine_params(
        "每缺失一条扣两分，每负偏离一条扣一分，正偏离不加分。最高20 分，最低得0 分。"
    )
    assert p["engine"] == "deviation_deduct_table"
    assert p["per_missing"] == "2"
    assert p["per_negative"] == "1"
    p2 = infer_engine_params("提供第三方计量检校证书，缺一个扣0.5 分，最高得4 分，最低得0 分。")
    assert p2["engine"] == "deviation_deduct_table"
    assert p2["per_missing"] == "0.5"


# --- B1 规则句排除 + 规则主语加权 + 「其他不得分」款（run261 c30 实证回归） -----

_RULE_C30 = (
    "针对本项目的服务承诺、服务响应，当系统发生驻厂人员不能解决的重大故障时，"
    "承诺远程服务团队在4小时内到达现场得4分,承诺5小时内到达现场得3分,"
    "承诺6小时内到达现场得2分,承诺7小时内到达现场得1分，其他不得分。"
)


def test_rule_quote_candidates_excluded() -> None:
    """投标文件抄回的细则档位句（"…到达现场得N分"）不得当承诺值。

    run261 c30：北京索引表整段抄了档位句，带内取最短抽出 5（规则句）挤掉
    承诺函真承诺 7。修复后规则句不进候选。"""
    text = (
        "详细评审索引表：服务承诺 见投标文件（298）页 评分办法："
        "承诺远程服务团队在4 小时内到达现场得4 分,承诺5 小时内到达现场得3 分,"
        "承诺6 小时内到达现场得2 分,承诺7 小时内到达现场得1 分，其他不得分。\n"
        "2.11.4 服务承诺：我公司承诺当系统发生驻厂人员不能解决的重大故障时，"
        "承诺远程服务团队在7 小时内到达现场。"
    )
    value, snippet = _extract_response_hours(text, rule_text=_RULE_C30)
    assert value == Decimal("7"), snippet


def test_e2_rule_quote_with_interrupted_score_still_excluded() -> None:
    """评标表列把档位句打断成「得 2   服务承诺   分」——「得+数字」即可判定
    规则句，不要求紧跟「分」字（run262 德勤 p24 实证：6/7 小时档位句曾借
    E2 拼窗后的完整语境压过真承诺 8 小时）。"""
    text = (
        "评分表：当系统发生驻厂人员不能解决的重大故障时，承诺远程服务团 队在 4 小时内"
        "到达现场得 4   分,承诺 5 小时内到达现场得 3  分,承诺 6 小时内到达现场得 2   "
        "服务承诺  分,承诺 7 小时内到达现场得 1  16  见投标文件  分，其他不得分。\n"
        "现场支持服务响应时间从招标人正式提出现场支持服务要求时算起，提供8 小时内到达现场服务支持。"
    )
    value, snippet = _extract_response_hours(text, rule_text=_RULE_C30)
    assert value == Decimal("8"), snippet


def test_rule_subject_weighting_prefers_real_promise() -> None:
    """规则主语加权：真承诺（照抄细则主语"重大故障/远程服务团队"）压过
    一般服务条款（"节假日2小时内到达现场"）。"""
    text = (
        "运维服务方式：节假日提供24 小时电话技术支持，2 小时内到达现场。\n"
        "服务承诺：我公司承诺当系统发生驻厂人员不能解决的重大故障时，"
        "承诺远程服务团队在8 小时内到达现场。"
    )
    value, _ = _extract_response_hours(text, rule_text=_RULE_C30)
    assert value == Decimal("8")


def test_e2_clause_window_joins_soft_line_breaks() -> None:
    """E2：PDF 折行「承诺远\\n程服务团队」不得断句丢「承诺/远程」语境。"""
    from app.engine.objective import _RE_HOURS, _clause_window

    text = ("当系统发生驻厂人员不能解决的重大故障时，"
            "承诺远\n程服务团队在7 小时内到达现场。")
    match = _RE_HOURS.search(text)
    window = _clause_window(text, match.end())
    assert "承诺远程服务团队" in window, window


def test_e2_resident_process_clause_not_boosted_as_promise() -> None:
    """E2：「驻厂工程师15 分钟内到达现场」是应急流程句不是承诺主语句——
    「驻厂」出主语池后不再与真承诺同分抢位（run262 云锦 c30 实证：15 分钟
    挤掉承诺函 7 小时）。"""
    text = (
        "应急响应流程：告警触发（Zabbix 监控告警）→驻厂工程师15 分钟内到达现场。\n"
        "2.11.4 服务承诺：当系统发生驻厂人员不能解决的重大故障时，"
        "承诺远\n程服务团队在7 小时内到达现场。"
    )
    value, snippet = _extract_response_hours(text, rule_text=_RULE_C30)
    assert value == Decimal("7"), snippet


def test_response_hours_shortest_is_final_tiebreak_only() -> None:
    """带内最短仅作同分平手裁决：语境分更高的长承诺不再被低分短值挤掉。"""
    from app.engine.objective import _pick_response_value

    # 语境分 5 的 8 小时（承诺+主语+到达） vs 语境分 2 的 2 小时（仅到达）
    cands = [
        (Decimal("8"), "承诺远程服务团队在8 小时内到达现场", 10, 5),
        (Decimal("2"), "2 小时内到达现场", 50, 2),
    ]
    value, _ = _pick_response_value(cands)
    assert value == Decimal("8")
    # 同分平手仍取最短
    cands2 = [
        (Decimal("6"), "承诺6 小时内到达现场", 10, 5),
        (Decimal("4"), "承诺4 小时内到达现场", 50, 5),
    ]
    value2, _ = _pick_response_value(cands2)
    assert value2 == Decimal("4")


def test_value_tier_out_of_tier_cites_other_no_score() -> None:
    """档位不命中且细则含「其他不得分」→ 确定性 0 引该款（免 conflict 转人工）。"""
    r = score_value_tier(
        {"max_score": Decimal("4"), "description": _RULE_C30},
        _TIERS, _facts("承诺远程服务团队在8 小时内到达现场"),
    )
    assert r.score == Decimal("0")
    assert r.conflict is False
    assert "其他不得分" in r.detail
    assert r.zero_reason == "rule_zero"


def test_value_tier_out_of_tier_without_clause_keeps_conflict() -> None:
    """细则无「其他不得分」款时维持原语义（conflict 转人工复核）。"""
    r = score_value_tier(
        {"max_score": Decimal("4")},
        _TIERS, _facts("承诺远程服务团队在9 小时内到达现场。"),
    )
    assert r.score == Decimal("0")
    assert r.conflict is True
