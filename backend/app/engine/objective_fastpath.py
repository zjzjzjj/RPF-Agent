# -*- coding: utf-8 -*-
"""Deterministic objective scoring from a page-bound material inventory.

These plans are derived from the frozen rule text (name/description/quote and
params), never from a project-specific criterion code.  The LLM remains the
fallback for rules that cannot be mapped safely; a mapped plan always yields a
numeric score (0 with a reason when nothing qualifying was found).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from app import config

from app.engine.material_inventory import (
    CertRecord, ContractRecord, MaterialInventory, PersonRecord,
    _absence_confirmed, _meaningful_text, platform_query_details,
    requires_platform_certificate_query,
)
from app.engine.objective import (
    date_gate_state, date_window_from_rule, documented_project_type_state, normalize_cert,
)
from app.rules.check_infer import infer_count_params, infer_objective_route


@dataclass
class FastPathResult:
    score: Decimal
    detail: str
    verdict: str
    facts: dict[str, Any]
    pages: list[int]
    zero_reason: str | None = None
    confidence: str = "high"
    complete: bool = True
    warnings: list[dict] = field(default_factory=list)


@dataclass
class ObjectivePlan:
    kind: str
    params: dict[str, Any] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)


_RE_AMOUNT_TIER = re.compile(
    r"合同(?:金额|价款)?\s*(\d+(?:\.\d+)?)\s*万\s*(?:元)?\s*(?:及)?以上"
    r"[^。；]{0,40}?(?:每个|每份|每项|每)\s*得\s*(\d+(?:\.\d+)?)\s*分"
)
_RE_AMOUNT_TIER_GT = re.compile(
    r"合同(?:金额|价款)?\s*超\s*(?:过)?\s*(\d+(?:\.\d+)?)\s*万"
    r"[^。；]{0,40}?(?:每个|每份|每项|每)\s*得\s*(\d+(?:\.\d+)?)\s*分"
)
_RE_CAP_SCORE = re.compile(r"最高(?:不超过|得|为)?\s*(\d+(?:\.\d+)?)\s*分")
_RE_PER_PERSON = re.compile(r"每(?:人|位|名)\s*得\s*(\d+(?:\.\d+)?)\s*分")
_RE_YEARS_MIN = re.compile(r"(\d+)\s*年(?:以上|及以上|或以上)")
_RE_SENIOR_SCORE = re.compile(r"高级工程师[^。；]{0,20}?得\s*(\d+(?:\.\d+)?)\s*分")
_RE_MID_SCORE = re.compile(r"(?:中级工程师|工程师中级|工程师)[^。；]{0,20}?得\s*(\d+(?:\.\d+)?)\s*分")
_RE_TWO_THREE_TIER = re.compile(
    r"([一二两三四五六七八九十\d]+)\s*项[^。；]{0,12}?得\s*(\d+(?:\.\d+)?)\s*分"
)

_EQUIPMENT_CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("大屏", ("大屏", "LED")),
    ("中控", ("中控",)),
    ("投影", ("投影",)),
    ("调音台", ("调音台", "调音")),
    ("音箱", ("音箱", "音响")),
    ("功放", ("功放",)),
    ("数字音频", ("数字音频",)),
    ("灯光", ("灯光",)),
)
_SPECIAL_CERTS = ("电工证", "特种作业操作证", "高处作业", "登高证")
# P1-4（测试2 run166 c53）：细则「作业类别：电工作业和登高作业证，具备齐全的
# 每人得1分」——须同时具备电工作业族 + 登高/高处作业族两证才算齐全。旧 any()
# 数「持任一证的人」导致科通（3人各持单证）计 2、安保（3人只电工）计 2，人工
# 只认两证齐全者（科通 1、安保 0）。
_SPECIAL_CERT_ELECTRIC = ("电工", "电工作业")
_SPECIAL_CERT_CLIMBING = ("登高", "高处")

# P0-4（测试2 run166 c51）：人员主体词族——与 check_infer._LEADER_KW/_MEMBER_KW
# 同源。命中人员主体的「类似项目/业绩/合同金额」是**人员级经验档**（按项目经理
# 年限 5/4/3 年给分），不得被公司级合同金额桶（contracts）替代，否则无金额档
# →rate=0→结构性 0 分。run166 c51 五家全 0 即此根因（objective_fastpath.py:145
# 的业绩关键词分支前无此守卫，person_scope 因 c51 params=null 永不生效）。
_PERSON_SUBJECT_KW = re.compile(
    r"项目负责人|项目经理|负责人|拟派负责人|项目总监|技术负责人"
    r"|团队成员|驻[场厂]人员|驻[场厂]运维人员|人员名单|拟派人员|技术人员|"
    r"维护保养服务团队"
)
# 2026-12-01（run222 驻厂负责人/项目技术负责人）：「X负责人具有…证书…」是**一人**的资格分档
# （证书门槛 + 年限）。确定性统计按团队成员逐人相加且不核验证书门槛，不得路由。
_SINGLE_PERSON_CERT_TIERS_RE = re.compile(r"负责人具有[^。；]{0,90}?证书")


def _rule_text(criterion: dict) -> str:
    return "\n".join(str(criterion.get(key) or "") for key in (
        "name", "description", "source_quote", "required_evidence",
        "required_artifacts", "required_artifacts_raw",
    ))


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


def _cap(score: Decimal, criterion: dict) -> Decimal:
    maximum = _decimal(criterion.get("max_score"))
    if maximum is not None and score > maximum:
        return maximum
    return score.quantize(Decimal("0.01"))


def _max(criterion: dict) -> Decimal | None:
    return _decimal(criterion.get("max_score"))


def _confidence_from(inventory: MaterialInventory, section_found: bool) -> str:
    if section_found:
        return "high"
    return "low"


def build_objective_plan(criterion: dict) -> ObjectivePlan | None:
    """Map a frozen rule to a deterministic plan, or None for the LLM path."""
    score_type = criterion.get("score_type")
    if score_type not in ("count", "subjective", "match"):
        return None
    if score_type == "match":
        # match with points is a compile-time anomaly; do not invent a second
        # scoring semantic here (c38 is handled as a duplicate summary).
        return None
    text = _rule_text(criterion)
    name = str(criterion.get("name") or "")
    params = dict(criterion.get("params") or {})
    # 冻结包可能只留 per_item/max_items 而无 engine（测试8 c29）；
    # 运行时按规则原文补推 value_linear/count_tier 等，避免整格掉 LLM 路径。
    if score_type == "count" and not params.get("engine"):
        params = infer_count_params(criterion, params)
    expanded = f"{name}\n{text}"

    # 单人证书门槛 + 年限分档的主观格：交 LLM 按原文逐档判定（不走逐人相加的确定性统计）。
    if (score_type == "subjective" and _SINGLE_PERSON_CERT_TIERS_RE.search(expanded)
            and len(_RE_YEARS_MIN.findall(text)) >= 2):
        return None

    # 驻厂运维人员配置（测试4 c27）：云平台证书 + 社保 + 项目经验，每人 1 分。
    # 必须先于通用 person_certs（后者只按证书本数/持证人数，会把无云证书的
    # 驻厂人员也算进来，恒朴 3/人工0 假阳性）。
    if ("驻厂运维人员" in expanded and "云平台" in expanded
            and re.search(r"每\s*(?:1\s*)?人\s*得\s*1\s*分", expanded)):
        return ObjectivePlan("resident_person_tier", params)
    # 运维团队云平台认证计数（测试4 c16）：按团队人员云平台产品认证/培训证书
    # 数分档（2 项 1 分、4 项 2 分）。旧实现落 score_count_tier 只数公司证书，
    # 恒朴/咏数人员表里的 ACP/HCCDP 完全没进账。
    if (score_type == "count" and "运维团队" in expanded and "云平台" in expanded
            and re.search(r"认证|培训证书", expanded)
            and (params.get("tiers") or re.search(r"提供两项得\s*1\s*分", expanded))):
        return ObjectivePlan("person_cloud_tier", params)
    # 人员级证书（拟派负责人/工程师的 ITIL、PMP 等）：从人员情况表的上岗证书
    # 列确定性计数，按规则文本点名的证书族匹配；不再依赖模型逐案例产 facts
    # （run128/133 c27/c28 恒 no_facts）。
    if (score_type == "count" and params.get("person_scope")
            and params.get("field") == "certificates"):
        # 冻结包 v1 把“证书门槛 + N 个经验案例”编译成 field=certificates+
        # engine=count_tier（测试4 c24）；有 tiers 且文本数经验案例 → 按
        # 人员经验案例档计分（证书仍作门槛）。
        if params.get("tiers") and re.search(r"经验|案例|项目实施", text):
            return ObjectivePlan("person_certs", {**params, "field": "performance"})
        if _person_cert_targets(text):
            return ObjectivePlan("person_certs", params)
        # 证书族解析不出（"职称"类分级项也被编译成 field=certificates）→
        # 不锁死 LLM 路径，继续走下方规则文本路由（run241 c25 误入逐案例
        # 核验恒 0 实证：职称有分级规则，应落 title_tier）。

    if ("应急响应" in expanded and "响应" in expanded
            and re.search(r"得\s*\d+(?:\.\d+)?\s*分", expanded)):
        return ObjectivePlan("response_commitment", params)
    if ("额外增加" in expanded and "驻场人员" in expanded
            and re.search(r"得\s*\d+(?:\.\d+)?\s*分", expanded)):
        return ObjectivePlan("extra_resident_commitment", params)
    if "增值服务" in expanded:
        return ObjectivePlan("value_items", params)
    # 人员“证书门槛 + N 个经验案例”档位（测试4 c24 形态）：证书是门槛，
    # 计分对象是项目经历案例数（2/4 → 1/2），不能落“职称”逐人档。
    if (score_type == "count" and params.get("person_scope")
            and params.get("tiers") and params.get("field") == "performance"
            and re.search(r"经验|案例|项目实施", expanded)):
        return ObjectivePlan("person_certs", params)
    if "行业认证维修工程师" in expanded:
        return ObjectivePlan("equipment_certs", params)
    if "特种作业操作证" in expanded or ("电工" in expanded and ("登高" in expanded or "高处" in expanded)):
        return ObjectivePlan("special_certs", params)
    if "职称" in expanded:
        return ObjectivePlan("title_tier", params)
    # 年限分档负责人项（"五年及以上…得 3 分；四年…得 2 分"，run241 c22 双向错
    # 实证）：按人员类似项目经验年限档计分（leader_experience）；案例计数形态
    # （"每提供一个案例得 X 分"）保持 LLM 逐案例路径，不得走年限档。
    if (score_type == "count"
            and re.search(r"项目负责人|项目经理|项目总监|技术负责人", expanded)
            and re.search(r"[一二两三四五六七八九十\d]+\s*年(?:以上|及以上|或以上)?[^。；]{0,25}?得\s*\d+(?:\.\d+)?\s*分", text)
            and not re.search(r"每\s*(?:提供\s*)?(?:一\s*)?个(?!\s*年)|每个案例|每人[^。；]{0,12}?案例", expanded)):
        return ObjectivePlan("leader_experience", params)
    if "驻场人员" in expanded and "经验" in expanded:
        return ObjectivePlan("person_experience", params)
    if "电子与智能化" in expanded or "音视频集成" in expanded:
        return ObjectivePlan("cert_level_sum", params)
    # ITSS 等级档（测试4 c14）：四级得1分、三级及以上得2分——按证书等级
    # 而非证书本数计分（v1 参数 per_item=1/max_items=1 把三级压成 1 分）。
    if ("ITSS" in expanded or "信息技术服务标准" in expanded) and (
            re.search(r"(?:三|3)\s*级及以上[^。；]{0,12}?得\s*2\s*分", expanded)
            or re.search(r"(?:四|4)\s*级[^。；]{0,12}?得\s*1\s*分", expanded)):
        return ObjectivePlan("cert_level_tier", params)
    if ("ISO" in expanded or "体系认证" in expanded or "信息技术服务认证" in expanded) and re.search(
            r"[一二两三四五六七八九十\d]+\s*项[^。；]{0,12}?得\s*\d", expanded):
        return ObjectivePlan("cert_count_tier", params)
    if "业绩" in expanded or "合同金额" in expanded or "类似项目" in expanded:
        # P0-4：人员主体命中时按人员经验年限档计分；只有无法形成人员事实时
        # 才回退到逐案例 LLM，避免公司合同金额桶吞掉项目经理经验项。
        if (params.get("person_scope") == "leader"
                or re.search(r"项目负责人|项目经理|项目总监|技术负责人|总负责人", name)):
            # P1（2026-11-28）c48 路由修复：负责人项有两种形态——年限档
            # （"N年以上…得X分"）归 leader_experience；**案例计数**（"每提供
            # 一个案例得X分"+per_item/max_items）必须落 LLM+vl_rescore
            # （_rescore_person_cases 对 c48/c49 已证正确），否则年限档空表把
            # 案例计分项锁成 confirmed_absent 0（run195 c48 海晟 人工 4→AI 0）。
            if re.search(r"每\s*(?:提供\s*)?(?:一\s*)?个\s*案例|每个案例|每人[^。；]{0,12}?案例",
                         expanded):
                return None
            if (params.get("per_item") and params.get("max_items")
                    and not re.search(
                        r"[一二两三四五六七八九十\d]+\s*年(?:以上|及以上|或以上)?[^。；]{0,25}?得\s*\d+(?:\.\d+)?\s*分",
                        text)):
                return None
            return ObjectivePlan("leader_experience", params)
        if params.get("person_scope") or _PERSON_SUBJECT_KW.search(name):
            return None
        return ObjectivePlan("contracts", params)

    if score_type == "subjective":
        route = infer_objective_route(criterion)
        if not route:
            return None
        engine, route_params = route
        merged = {**params, **route_params}
        if engine != "count":
            merged["engine"] = engine
        if engine == "count_tier":
            return ObjectivePlan("cert_count_tier", merged)
        if engine == "attribute_tier":
            return ObjectivePlan("attribute_tier", merged)
        if engine in ("count", "value_tier", "value_linear", "deviation_deduct_table"):
            return ObjectivePlan("engine", merged)
        return None
    if params.get("engine") in (
            "count_tier", "attribute_tier", "value_tier", "value_linear",
            "deviation_deduct_table"):
        return ObjectivePlan("engine", params)
    return None


# ---------------------------------------------------------------------------
# Contract / performance
# ---------------------------------------------------------------------------
_RE_AMOUNT_RANGE_CLAUSE = re.compile(
    r"(\d+(?:\.\d+)?)\s*万\s*元?\s*(?:≤|<=|＜=|<)\s*合同(?:金额|价款)?\s*"
    r"(不超过|以下|<=|＜=|≤|＜|<)\s*(\d+(?:\.\d+)?)\s*万"
)
# 上界含等（P2-4）：「≤/不超过/以下」含本数（民法典「以上以下含本数」口径），
# 「＜/＜」不含——细则原文为准，不推断。
_RE_AMOUNT_HI_INCLUSIVE = ("不超过", "以下", "<=", "＜=", "≤")
_RE_AMOUNT_GE_CLAUSE = re.compile(
    r"合同(?:金额|价款)?\s*(≥|>=|不低于|不少于|达到|超过?)\s*"
    r"(\d+(?:\.\d+)?)\s*万"
)
_RE_AMOUNT_SUFFIX_CLAUSE = re.compile(
    r"(\d+(?:\.\d+)?)\s*万\s*元?\s*(及以上|以上)"
)
_RE_EACH_SCORE = re.compile(
    r"(?:每个|每份|每项|每)\s*(?:得|计)\s*(\d+(?:\.\d+)?)\s*分"
)


def _amount_bands_from_clauses(text: str) -> list[dict[str, Any]]:
    """明示金额区间/上下界 → 每案例分值档（2026-12-05 测试4 c17）。

    支持：
    - `50万元≤合同金额＜100万元…每个得0.5分`（区间）；
    - `合同金额≥100万元…每个得1分`、`50万及以上…每个得2分`（下界）；
    - `超100万…每个得3分`（下界，不含）。
    解析不出≥1 档或边界异常 → 返回空，调用方回退旧解析器（不猜）。
    """
    clauses = re.split(r"[；;\n]|(?<=分)\s*(?=\d+[、.．])", text or "")
    raw: list[dict[str, Any]] = []
    for clause in clauses:
        score_m = _RE_EACH_SCORE.search(clause)
        if not score_m:
            continue
        per = score_m.group(1)
        range_m = _RE_AMOUNT_RANGE_CLAUSE.search(clause)
        if range_m:
            lo = Decimal(range_m.group(1)) * 10_000
            hi_marker = str(range_m.group(2) or "")
            hi = Decimal(range_m.group(3)) * 10_000
            if hi <= lo:
                continue
            raw.append({
                "min_amount_yuan": str(lo), "max_amount_yuan": str(hi),
                "min_inclusive": True,
                # P2-4：上界符号按细则原文——「≤/不超过/以下」含本数，
                # 「＜」不含（c17 复合「≥100万」形态不受影响）。
                "max_inclusive": hi_marker in _RE_AMOUNT_HI_INCLUSIVE,
                "per_item": per,
            })
            continue
        ge_m = _RE_AMOUNT_GE_CLAUSE.search(clause)
        if ge_m:
            marker = ge_m.group(1)
            lo = Decimal(ge_m.group(2)) * 10_000
            raw.append({
                "min_amount_yuan": str(lo),
                "min_inclusive": marker not in ("超过", "超"),
                "per_item": per,
            })
            continue
        suffix_m = _RE_AMOUNT_SUFFIX_CLAUSE.search(clause)
        if suffix_m:
            lo = Decimal(suffix_m.group(1)) * 10_000
            raw.append({
                "min_amount_yuan": str(lo),
                "min_inclusive": True,
                "per_item": per,
            })
    if not raw:
        return []
    # description 与 source_quote 常重复同一段规则（引用原文）：去重后再分档，
    # 否则同一档出现两次会把边界校验打成空档（测试4 c17 实证）。
    seen_bands: set[tuple] = set()
    unique: list[dict[str, Any]] = []
    for band in raw:
        key = (band.get("min_amount_yuan"), band.get("max_amount_yuan"),
               band.get("per_item"), band.get("min_inclusive"),
               band.get("max_inclusive"))
        if key in seen_bands:
            continue
        seen_bands.add(key)
        unique.append(band)
    raw = unique
    raw.sort(key=lambda t: Decimal(t["min_amount_yuan"]))
    # 开区间下界档按下一个门槛封顶（50万及以上→2分；超100万→3分）。
    # 下一档不含门槛（“超100万”）时，上一档须含门槛，否则 100万整点落空。
    for i, band in enumerate(raw):
        if band.get("max_amount_yuan") is None and i + 1 < len(raw):
            nxt = raw[i + 1]
            band["max_amount_yuan"] = nxt["min_amount_yuan"]
            band["max_inclusive"] = not nxt.get("min_inclusive", True)
    # 重叠/空档校验
    for band in raw:
        lo = Decimal(band["min_amount_yuan"])
        hi = _decimal(band.get("max_amount_yuan"))
        if hi is not None and hi <= lo:
            return []
    return raw


def _amount_tiers(text: str) -> list[dict[str, Any]]:
    bands = _amount_bands_from_clauses(text)
    if bands:
        return bands
    first = _RE_AMOUNT_TIER.search(text)
    second = _RE_AMOUNT_TIER_GT.search(text)
    if not first:
        return []
    low = Decimal(first.group(1)) * 10_000
    low_per = first.group(2)
    if second:
        high = Decimal(second.group(1)) * 10_000
        high_per = second.group(2)
        if high > low:
            # P2-4：「超Y万」不含本数（min_inclusive=False）时上一档须含门槛，
            # 否则 Y 万整点落空（与主路径 _amount_bands_from_clauses 封顶同口径）。
            return [
                {"min_amount_yuan": str(low), "max_amount_yuan": str(high),
                 "max_inclusive": True, "per_item": low_per},
                {"min_amount_yuan": str(high), "min_inclusive": False, "per_item": high_per},
            ]
    return [{"min_amount_yuan": str(low), "per_item": low_per}]


def _magnitude_guard_min() -> Decimal:
    """R47 同源量级阈值（price_limit._MAGNITUDE_GUARD_MIN）——单一事实源，
    防两处硬编码漂移（P2-4）。"""
    from app.engine.price_limit import _MAGNITUDE_GUARD_MIN

    return _MAGNITUDE_GUARD_MIN


def _ensure_yuan_amount(amount: Decimal | None, tiers: list[dict[str, Any]]) -> Decimal | None:
    """P2-4（2026-12-07）：万元值被当元的量级自愈（双闸，镜像 R47 量级护栏）。

    只在 ①0<amount<10_000（price_limit._MAGNITUDE_GUARD_MIN 同源阈值，真实
    业绩额低于 1 万元不合理——疑似「94.976（万元）」错位成「94.976（元）」）
    且 ②×10000 后落进档位量级（floor_min ≤ healed ≤ floor_min×100）时换算；
    任一闸不过即原样返回（真小额不误抬）。修复为换算+留痕（amount_corrected），
    不是静默 0 分。
    """
    if amount is None or not tiers:
        return amount
    try:
        floor_min = Decimal(str((tiers[0] or {}).get("min_amount_yuan") or 0))
    except (InvalidOperation, TypeError, ValueError):
        return amount
    if floor_min <= 0 or not (Decimal(0) < amount < _magnitude_guard_min()):
        return amount
    healed = amount * 10_000
    if floor_min <= healed <= floor_min * 100:
        return healed
    return amount


def _contract_rate(tiers: list[dict[str, Any]], amount: Decimal) -> Decimal:
    for tier in tiers:
        lo = Decimal(str(tier.get("min_amount_yuan", 0)))
        hi = _decimal(tier.get("max_amount_yuan"))
        lo_ok = amount >= lo if tier.get("min_inclusive", True) else amount > lo
        hi_ok = True if hi is None else (
            amount <= hi if tier.get("max_inclusive", False) else amount < hi
        )
        if lo_ok and hi_ok:
            return Decimal(str(tier.get("per_item", 0)))
    return Decimal(0)


def _contract_material_ok(record: ContractRecord, requires_material: bool) -> bool:
    if not requires_material:
        return True
    # A row in the bidder's own performance table is itself a structured claim
    # of the contract; the material chain is recorded separately and must not
    # turn an otherwise countable table row into zero.
    # 测试2 run166 c39：表格行豁免不得无条件放行——materials_state 可读确认缺件
    # （contract/invoice/acceptance 全 False 且案例块完整）时按缺件处理（run158
    # 严口径），否则材料全缺的表行仍被计分（集服 6 分虚高）。
    if record.source == "table":
        ms = record.materials_state or {}
        if ms.get("_case_block_complete") and all(
                ms.get(k) is False for k in ("contract", "invoice", "acceptance")):
            return False
        return True
    return bool(record.materials.get("invoice") or record.materials.get("acceptance")
                or record.materials.get("owner_proof") or record.materials.get("contract"))


# P0-5（测试10 run113）：三件套材料链——细则点名材料 + 硬制裁句（"以上资料
# 未提供的不得分"）时逐案例 AND 核验；无制裁句不设闸（不猜）。
# 测试2 run166 c39：制裁句写作"否则不予认可"（非"不得分"）→ 旧正则漏判整段
# AND 核验不执行 → 集服材料全缺仍计 6 分。补制裁句同义族（认可/计分/得分）。
_RE_HARD_SANCTION = re.compile(
    r"(?:未提供|不提供|未按要求提供|未提交)[^。；]{0,30}不得分"
    r"|不提供或提供[^。；]{0,15}不全的不得分"
    r"|(?:否则|则|一律|均)?\s*(?:不予认可|不予计分|不予得分|不得分)"
)
_MATERIAL_NAME2KIND = {
    "合同": "contract", "中标通知书": "contract",
    "发票": "invoice", "验收": "acceptance",
    "业主证明": "owner_proof", "用户证明": "owner_proof", "使用证明": "owner_proof",
}
_RE_OR_MATERIAL = re.compile(
    r"(发票|验收|业主证明|用户证明|使用证明|中标通知书|合同)[^。；，,]{0,4}"
    r"或[^。；，,]{0,4}(发票|验收|业主证明|用户证明|使用证明|中标通知书|合同)"
)


def _hard_material_requirements(text: str) -> tuple[frozenset, frozenset]:
    """细则点名的必备材料（AND 口径，"A或B"对除外）；无硬制裁句 → 空集。

    规则文本驱动：制裁句（"…未提供的不得分"）+ 材料名单（【证明材料】段优先）
    双条件才启用硬闸门；细则未点名的材料类型一律不查（红线：不猜）。
    返回 (必备材料 kinds, OR 组 kinds——组内任一即可)。
    """
    if not _RE_HARD_SANCTION.search(text or ""):
        return frozenset(), frozenset()
    seg = text or ""
    marker = re.search(r"【?\s*证明材料\s*】?", seg)
    if marker:
        seg = seg[marker.start():]
    req: set = set()
    for name, kind in _MATERIAL_NAME2KIND.items():
        if name in seg:
            req.add(kind)
    or_group: set = set()
    m_or = _RE_OR_MATERIAL.search(seg)
    if m_or:
        or_group = {_MATERIAL_NAME2KIND[m_or.group(1)], _MATERIAL_NAME2KIND[m_or.group(2)]}
    return frozenset(req), frozenset(or_group & req)


def _missing_required_materials(
    record: ContractRecord, required: frozenset, or_group: frozenset
) -> tuple[list, list]:
    """逐案例必备材料三态核验（细则"未提供的不得分"制裁句的执行）。

    合同件：正文合同块（source=text）本身就是投标文件提供的合同复印件；
    业绩表行（source=table）只是主张，必须另有关联合同页才认。
    三态（2026-11-24 run155 实证）：True=材料在（或合同豁免）；False=可读
    确认缺；None=不可读/未绑上。返回 (确认缺失 kinds, 未核实 kinds)——
    计分侧按文档级供给决定是否制裁（见 _score_contracts 材料政策）。
    """
    def state(kind: str) -> bool | None:
        if kind == "contract":
            if record.source == "text" or record.materials.get("contract"):
                return True
        st = (record.materials_state or {}).get(kind)
        if st is not None:
            return bool(st)
        return True if record.materials.get(kind) else None

    satisfied_or = bool(or_group) and any(state(k) is True for k in or_group)
    missing: list = []
    unverified: list = []
    for kind in sorted(required):
        if kind in or_group and satisfied_or:
            continue
        st = state(kind)
        if st is False:
            missing.append(kind)
        elif st is None:
            unverified.append(kind)
    return missing, unverified


def _guard_on(inventory: MaterialInventory) -> bool:
    """PR4 护栏开关：BID_EVAL_MATERIAL_GUARD=1 且 locator 生效（on）才升级。"""
    try:
        from app import config
        from app.engine.material_locator import locator_enabled

        return config.material_guard_enabled() and locator_enabled() == "on"
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 产品类目类型闸 + 材料供给口径（2026-12-02 测试8 用户口径）
# ---------------------------------------------------------------------------
_RE_PRODUCT_ANCHOR = re.compile(r"所投产品\s*[（(]([^）)]{2,20})[）)]")
_RE_BUYER_IN_NAME = re.compile(r"[（(](?:甲方|买方|采购方|需方|发包人|采购单位)：\s*([^）)]{2,40})[）)]")
_MATERIAL_HEAD_TAIL = {
    "contract": re.compile(r"(?:^|\n)\s*(?:\d+(?:\.\d+)*\s*[、.．]?\s*)?[^\n]{0,60}合同\s*(?:\n|$)"),
    "invoice": re.compile(
        r"发票代码|发票号码|价税合计|发票专用章|开票人\s*[:：]"
        r"|(?:^|\n)\s*(?:\d+(?:\.\d+)*\s*[、.．]?\s*)?[^\n]{0,60}(?:电子)?发票[0-9０-９]{0,2}\s*(?:\n|$)"
    ),
    "acceptance": re.compile(r"验收报告|验收结论|验收意见|验收合格|验收单|终验证书|业主证明|用户证明"),
    "owner_proof": re.compile(r"业主证明|用户证明|使用证明"),
}


def _doc_material_presence(inventory: MaterialInventory,
                           exclude_pages: set[int] | None = None) -> dict[str, bool]:
    """文档级材料供给信号（任一页出现该类材料的标题/凭证特征即视为"有提供"）。

    2026-12-02 用户口径：业绩"证明核验只是辅助"——细则「以上资料未提供的不得分」
    按**该投标人是否提供过此类材料**执行，不按绑定器是否把材料挂到该案例行
    （未绑定≠未提供）。全篇一份都没提供的材料类型仍按细则制裁句剔除。

    2026-12-05 测试1 c11 先进数通虚高 6/人工0 修正：默认排除**已绑定到其他
    案例**的材料页——其他案例的发票/验收不能给本案作供给；只有游离材料页
    （未绑定任何案例）才作为文档级兜底。
    """
    exclude = {int(p or 0) for p in (exclude_pages or set())}
    presence = {kind: False for kind in _MATERIAL_HEAD_TAIL}
    for page in inventory.pages:
        number = int(page.get("page_no") or 0)
        if number in exclude:
            continue
        text = str(page.get("text") or "")
        if not text:
            continue
        for kind, pattern in _MATERIAL_HEAD_TAIL.items():
            if not presence[kind] and pattern.search(text):
                presence[kind] = True
    return presence


def _product_type_state(record, rule_text: str) -> bool | None:
    """「所投产品(P)…同类项目」类型闸（2026-12-02 测试8 c21）。

    规则点名产品类目时才启用；案例命中类目 2-gram，或采购方名含类目字
    （「中烟/烟草」含「烟」= 烟草行业使用场景）→ True；可评估且零命中 → False
    （"直接检查出不一致的大问题"——如医药洁净设备冒充烟丝检验仪器业绩）；
    评估不了 → None（保留）。合同购买方证明材料在 → 直接过（规则注解）。
    """
    m = _RE_PRODUCT_ANCHOR.search(rule_text or "")
    if not m:
        return None
    product = re.sub(r"[\s　]", "", m.group(1))
    if len(product) < 3:
        return None
    if (record.materials or {}).get("owner_proof"):
        return True
    text = " ".join(str(x) for x in (
        record.name, record.context, record.project_type) if x)
    if not text.strip():
        return None
    grams = {product[i:i + 2] for i in range(len(product) - 1)}
    if any(g in text for g in grams):
        return True
    buyer = str(record.name or "")
    mb = _RE_BUYER_IN_NAME.search(str(record.name or ""))
    if mb:
        buyer = mb.group(1)
    if getattr(record, "source", "") == "table":
        buyer = str(record.name or "")  # 表行 name 列即采购方/买方名称
    if buyer and any(ch in buyer for ch in product):
        return True
    return False


def _demote_cross_case_bindings(records: list) -> None:
    """材料绑定落在**其他案例块内**且不在本案材料续页窗内 = 归因错位——解除并降级未核实。

    run243 集服 c16 实证：VL 合成案例「通信联合调度系统无线维护项目合同」把
    东航/乌鲁木齐案例块内的页绑成自己的发票/验收 → 材料"齐全"虚计 3 分（人工 0）。
    本案材料续页（复制件紧随案例页，own+12 内）与块外游离页（材料附件区）照常
    作数——run245 科通 c16 实证：续页材料 [54,56] 被整解除致 2 分（人工 6）。
    """
    blocks = [(r, {int(n or 0) for n in r.pages or []}) for r in records]
    for rec in records:
        own = {int(n or 0) for n in rec.pages or []}
        window_hi = (max(own) + 12) if own else -1

        def _keep(number: int) -> bool:
            if number in own:
                return True
            if number <= window_hi:
                return True
            return not any(number in blk and number not in own
                           for _r, blk in blocks if _r is not rec)

        for kind in ("contract", "invoice", "acceptance", "owner_proof"):
            nums = [int(n or 0) for n in rec.materials.get(kind) or []]
            if not nums:
                continue
            kept = [n for n in nums if _keep(n)]
            if len(kept) != len(nums):
                rec.materials[kind] = kept
                if not kept and (rec.materials_state or {}).get(kind) is True:
                    rec.materials_state[kind] = None


def _score_contracts(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    text = _rule_text(criterion)
    maximum = _max(criterion) or Decimal(0)
    tiers = _amount_tiers(text)
    params = dict(criterion.get("params") or {})
    if not tiers:
        min_amount = _decimal(params.get("min_amount_yuan")) or Decimal(0)
        per_item = _decimal(params.get("per_item")) or Decimal(0)
        if per_item > 0:
            tiers = [{"min_amount_yuan": str(min_amount), "per_item": str(per_item)}]
    requires_material = any(word in text for word in ("发票", "验收", "业主证明", "用户证明"))
    # P0-5：细则有硬制裁句（"以上资料未提供的不得分"）+ 点名材料 → 逐案例
    # AND 核验（"至少一张发票"、业主证明不单独替代验收证明）；表格行不豁免。
    required_materials, or_group = _hard_material_requirements(text)
    # 三闸（2026-11-24 run159 对账）：时间窗/类型按细则明示条件剔除（剔除=不计分，
    # 非否决）；无法确认→保留+疑问。盖章：文本路无法核验≠未盖章，只记疑问。
    date_window = date_window_from_rule(text)
    seal_required = any(w in text for w in ("盖章", "公章", "签章"))
    page_text_by_no = {int(p.get("page_no") or 0): str(p.get("text") or "") for p in inventory.pages}
    page_by_no = {int(p.get("page_no") or 0): p for p in inventory.pages}
    def _material_heading_state(record: ContractRecord) -> None:
        """分类器漏绑时用案例块内的材料标题补三态；只有明确标题/凭证才升 True。"""
        block_text = "\n".join(page_text_by_no.get(int(no or 0), "") for no in (record.pages or []))
        noise_lines = (inventory.audit or {}).get("noise_lines") or ()
        has_block_text = any(_meaningful_text(page_text_by_no.get(int(no or 0), ""), noise_lines)
                             for no in (record.pages or []))
        state = dict(record.materials_state or {})
        materials = {k: list(v or []) for k, v in (record.materials or {}).items()}
        # 2026-11-30 run214：材料标题必须锚定行首（可带 1、/2. 编号）。
        # 全文搜索「发票」会把合同付款条款当发票页；「验收报告」会把合同
        # 验收条款当验收材料（先进数通 p132 实证 → c50 多计）。
        num = r"\d+(?:\.\d+)*\s*[、.]?\s*"
        patterns = {
            "contract": r"(?m)^\s*(?:" + num + r")?(?:合同(?:书)?(?:原件|扫描件|复印件)?|"
                        r"第[一二]部分\s*合同书|(?:信息系统|技术服务|运维服务)[^\n]{0,20}合同)\s*$",
            "invoice": r"(?m)^\s*(?:(?:" + num + r")?(?:电子)?发票(?:代码|号码|扫描件|复印件)?\s*$|发票代码)",
            "acceptance": r"(?m)^\s*(?:" + num + r")?(?:(?:项目)?验收(?:材料|报告|证明|单)|"
                          r"终验证书|(?:业主|用户|使用)证明)",
        }
        for kind, pattern in patterns.items():
            hits = sorted({int(no or 0) for no in (record.pages or [])
                           if re.search(pattern, page_text_by_no.get(int(no or 0), ""))})
            if hits:
                state[kind] = True
                materials.setdefault(kind, [])
                materials[kind] = sorted(set(materials[kind]) | set(hits))
            elif (record.source != "table" and has_block_text
                    and state.get(kind) is not True
                    and state.get("_case_block_complete")):
                # 文本抽取常把合同正文里的“发票/验收”条款误当附件标题；
                # 没有明确材料页标题时不得据此证明材料存在。
                # P0-B（2026-11-28）tri-state 诚实化：只有案例块完整可读
                # （_case_block_complete）时"块内无材料标题"才够格判确认缺
                # （False）；否则保持 None（未核实）→ 严口径剔除 + VL 翻案，
                # 防 OCR/抽取漏标题造误杀（confirmed_absent 是结论 0，翻案救不回）。
                state[kind] = False
                materials.pop(kind, None)
        record.materials_state = state
        record.materials = materials
    qualifying: list[tuple[ContractRecord, Decimal]] = []
    rejected: list[str] = []
    unverified_notes: list[str] = []
    unverified_records: list[dict] = []
    pending_notes: list[str] = []
    pending_records: list[dict] = []
    date_dropped = type_dropped = incomplete_dropped = 0
    date_unsure = type_unsure = seal_unverified = 0
    doc_presence = _doc_material_presence(inventory)
    _demote_cross_case_bindings(inventory.contracts)
    # 宽口径（2026-12-01 用户拍板 R1/R2）：合同记录本身（名称/金额/页码，来自
    # 业绩表行/合同块）即「描述」——缺件/未核实只作材料完整度标注，不再剔除；
    # 只有日期窗外/明确非同类（规则结论）才剔除。细则「未提供的不得分」按
    # 描述算已提供。VL 翻案链保留（只升不降，补全材料标注）。
    for record in inventory.contracts:
        if record.source == "person_proof":
            continue
        _material_heading_state(record)
        if (record.materials_state or {}).get("_case_block_complete"):
            for kind in ("contract", "invoice", "acceptance"):
                if (record.materials_state or {}).get(kind) is None:
                    record.materials_state[kind] = bool(
                        (record.materials or {}).get(kind)
                    )
        if record.period and record.signed_date:
            try:
                period_start = str(record.period).split("~", 1)[0]
                if period_start and record.signed_date[:4] < period_start[:4]:
                    record.signed_date = period_start
            except Exception:  # noqa: BLE001
                pass
        amount = record.amount_yuan
        # P2-4：万元值被当元的量级自愈（双闸）——修复+留痕，不静默 0 分。
        healed_amount = _ensure_yuan_amount(amount, tiers)
        if healed_amount is not amount:
            amount = healed_amount
            record.amount_yuan = healed_amount
            record.amount_corrected = True
        fallback_rate = None
        if amount is None:
            # 宽口径 R1（2026-12-01）：金额未载明但案例有记录（名称/来源）→
            # 按最高金额档计入，保留 amount_unverified 审计标记（偏向给分）。
            rates = [Decimal(str(t.get("per_item") or 0)) for t in tiers if isinstance(t, dict)]
            fallback_rate = max(rates) if rates else None
            if fallback_rate is None:
                rejected.append(f"{record.name}（无金额）")
                continue
        elif tiers and amount < Decimal(str(tiers[0].get("min_amount_yuan", 0))):
            continue
        d_state = date_gate_state(record.signed_date, date_window)
        if d_state is False:
            rejected.append(
                f"{record.name}（签订时间 {record.signed_date} 不在细则时间窗内）")
            date_dropped += 1
            continue
        t_state = documented_project_type_state(record.project_type, record.name, text)
        if t_state is False:
            rejected.append(f"{record.name}（明确非细则要求类型，按类型门槛剔除）")
            type_dropped += 1
            continue
        p_state = _product_type_state(record, text)
        if p_state is False:
            rejected.append(f"{record.name}（与细则所投产品非同类项目，按类型门槛剔除）")
            type_dropped += 1
            continue
        if t_state is None and "运维" in text:
            type_unsure += 1
        if d_state is None and (date_window[0] or date_window[1]):
            date_unsure += 1
        record_unverified: list[str] = []
        if fallback_rate is not None:
            record_unverified.append("金额未载明，按最高档计入")
        if required_materials:
            missing_kinds, unverified_kinds = _missing_required_materials(
                record, required_materials, or_group)
            # 材料政策（2026-12-04 回归修复 run240 + 2026-12-05 P0-B/C）：
            # 恢复 69bbf2c 的**逐案例严格闸门**——细则「未提供的不得分」按案例级
            # 三件套核验执行。0388012 的"文档级供给"过于宽松（叙述式豁免致先进数通
            # c50 虚高、文档级假阳性致诚道 c50 超计）且对扫描件假阴性（致成 c50 全丢）。
            # 叙述式业绩（source=narrative）同样执行材料闸门（先进数通人工 0 分实证）。
            # 缺口分两态处置（2026-12-05 run240/241 实证）：
            # - 确认缺（可读块内无材料信号，False）→ 剔除（终态，护住 先进数通
            #   c50=0 / 集服 c39=0）；
            # - 未核实（None：案例块含纯扫描/不可读页——机器看不见 ≠ 未提供，
            #   致成 c50/西川 c39 扫描三件套被误剔实证）→ 不落终态，转原页
            #   视觉/OCR 恢复（material_review_pending → VL 翻案链）。
            labels = {"contract": "合同", "invoice": "发票",
                      "acceptance": "验收证明", "owner_proof": "业主证明"}
            _policy = config.company_evidence_policy()
            # 细则原文写明「不提供或提供证明材料不全的不得分」时，按逐案例严格
            # 三件套执行（测试1 c11：先进仅合同→0、诚道缺件→4；2026-12-05
            # 用户拍板严格口径）。未核验扫描块仍转原页视觉/OCR 恢复，不静默 0。
            if _policy == "table_document" and re.search(
                    r"不提供或提供证明材料不全的不得分|提供证明材料不全的不得分",
                    text):
                _policy = "case"
            if _policy != "wide" and (missing_kinds or unverified_kinds):
                # 缺口两态（2026-12-05 P0-B/C）：
                # - 确认缺 = 可读确认缺（missing）∪ 可读块上的未证实缺口
                #   （absence 可确认——机器读过块内仍无材料信号，叙述式无附件
                #   同此，先进数通人工 0 分实证）→ 剔除（规则结论）；
                # - 未核实 = 扫描块（含纯扫描/不可读页）上的缺口——机器看不见
                #   ≠ 未提供（致成 c50/西川 c39 扫描三件套被误剔实证）→ 不落
                #   终态，转原页视觉/OCR 恢复（material_review_pending → VL 翻案）。
                scan_block = not _absence_confirmed(
                    record, page_by_no,
                    (inventory.audit or {}).get("noise_lines") or ())
                if _policy == "case":
                    pending_kinds = [k for k in unverified_kinds if scan_block]
                    confirmed_kinds = [k for k in missing_kinds]
                    confirmed_kinds += [k for k in unverified_kinds if not scan_block]
                    if confirmed_kinds:
                        gaps = "/".join(labels[k] for k in sorted(set(confirmed_kinds)))
                        rejected.append(
                            f"{record.name}（证明材料不全：{gaps}，按细则不计入）")
                        incomplete_dropped += 1
                        continue
                    if pending_kinds:
                        gaps = "/".join(labels[k] for k in pending_kinds)
                        pending_notes.append(
                            f"{record.name}（{gaps}未核实，已转原页视觉核验）")
                        pending_records.append({
                            "name": record.name,
                            "reason": f"{gaps}未核实（案例块含不可读/扫描页，机器看不见 ≠ 未提供）",
                            "pages": list(record.pages or []),
                            "materials": {k: list(v or [])
                                          for k, v in (record.materials or {}).items()},
                        })
                        continue
                else:
                    # table_document（2026-12-05 用户拍板）：材料在文档其他位置
                    # 已提供（doc_presence）或案例块为扫描/不可读（scan_block）
                    # → 计分并标注"未核验"；只有可读块内确认缺且文档无该材料
                    # 才按细则 0 分（确认缺仍 0）。
                    confirmed_kinds: list[str] = []
                    supplied_doc: list[str] = []
                    unverified_scan: list[str] = []
                    # 只把**未绑定到其他案例**的游离材料页作为文档级兜底；
                    # 其他案例的发票/验收不能给本案作供给（测试1 c11 先进 6/0）。
                    others_bound: set[int] = set()
                    for other in inventory.contracts:
                        if other is record:
                            continue
                        for kind in ("contract", "invoice", "acceptance", "owner_proof"):
                            for number in (other.materials or {}).get(kind) or []:
                                try:
                                    others_bound.add(int(number))
                                except (TypeError, ValueError):
                                    continue
                    record_doc = _doc_material_presence(
                        inventory, exclude_pages=others_bound)
                    # 支撑材料必须**绑定到本案**：细则要求合同+发票/验收/业主证明时，
                    # 只有合同页、发票/验收/业主证明全未绑定 → 本案材料不完整（测试1
                    # c11 先进数通 6/人工0：发票/验收存在于其他案例，不构成本案供给）。
                    support_kinds = [k for k in ("invoice", "acceptance", "owner_proof")
                                     if k in required_materials]
                    if support_kinds:
                        bound_support = any(
                            (record.materials or {}).get(k) for k in support_kinds)
                        state_support = any(
                            (record.materials_state or {}).get(k) is True
                            for k in support_kinds)
                        # 纯扫描案例块（块页无可读合同正文）仍按“材料存在”
                        # 计分；若块内有可读合同正文却无任何绑定的发票/验收/
                        # 业主证明，则按本案材料不完整 0（先进数通 c11 6/0）。
                        # 业绩表行（source=table，用户口径“清单条目即计分”）
                        # 保留扫描块豁免；正文合同块（source=text）是投标人
                        # 实际出示的合同复印件，必须有绑定的支撑材料才算完整。
                        scanned_only = (scan_block
                                        and str(record.source or "") == "table")
                        if not (bound_support or state_support or scanned_only):
                            gaps = "/".join(labels[k] for k in support_kinds)
                            rejected.append(
                                f"{record.name}（本案未绑定{gaps}，按细则不计入）")
                            incomplete_dropped += 1
                            continue
                    for kind in sorted(set(missing_kinds) | set(unverified_kinds)):
                        if record_doc.get(kind) and kind not in support_kinds:
                            supplied_doc.append(kind)
                        elif kind in unverified_kinds and scan_block:
                            unverified_scan.append(kind)
                        else:
                            confirmed_kinds.append(kind)
                    if confirmed_kinds:
                        gaps = "/".join(labels[k] for k in confirmed_kinds)
                        rejected.append(
                            f"{record.name}（证明材料不全：{gaps}，按细则不计入）")
                        incomplete_dropped += 1
                        continue
                    for kind in supplied_doc:
                        record_unverified.append(
                            f"{labels[kind]}未绑定本案但文档内已提供")
                    for kind in unverified_scan:
                        record_unverified.append(
                            f"{labels[kind]}疑似在扫描/不可读页")
            missing = [labels[k] for k in missing_kinds]
            unverified = [labels[k] for k in unverified_kinds]
            if missing:
                record_unverified.append(f"缺{'/'.join(missing)}")
            if unverified:
                record_unverified.append(f"{'/'.join(unverified)}不可读/未绑上")
        elif not _contract_material_ok(record, requires_material):
            record_unverified.append("缺发票/验收")
        if record_unverified:
            unverified_notes.append(
                f"{record.name}（{'；'.join(record_unverified)}，计入并标注）")
            unverified_records.append({
                "name": record.name,
                "reason": "；".join(record_unverified),
                "pages": list(record.pages or []),
                "materials": {k: list(v or [])
                              for k, v in (record.materials or {}).items()},
            })
        if seal_required and (record.materials_state or {}).get("seal") is not True:
            # 盖章三态：VL has_seal=true→True；其余→None。文本路无法核验盖章
            # ≠未盖章——不阻计，记疑问（确认缺判 0 仅对可读确认缺）
            seal_unverified += 1
        rate = fallback_rate if fallback_rate is not None else (_contract_rate(tiers, amount) if tiers else Decimal(0))
        if rate <= 0:
            continue
        qualifying.append((record, rate))
    score = min(maximum, sum((rate for _record, rate in qualifying), Decimal(0)))
    if qualifying:
        detail = "；".join(
            f"{record.name} 金额 {record.amount_yuan} 元 → {rate} 分"
            f"（p{'/'.join(str(p) for p in record.pages[:3])}）"
            for record, rate in qualifying
        )
    elif rejected:
        detail = "未找到满足金额/材料/时间/类型要求的业绩：" + "；".join(rejected[:6])
    elif inventory.performance_section_found:
        detail = "已定位业绩章节，未检出满足金额要求的合同"
    else:
        detail = "未定位到业绩章节或合同金额"
    if unverified_notes:
        detail += "；材料完整度标注：" + "；".join(unverified_notes[:6])
    if pending_notes:
        detail += "；材料待核验（转原页视觉/OCR 恢复）：" + "；".join(pending_notes[:6])
    if type_dropped:
        detail += f"（按'类似运维项目'类型门槛剔除 {type_dropped} 个明确非运维类案例）"
    if date_dropped:
        detail += f"（按细则时间窗剔除 {date_dropped} 个签订时间窗外案例）"
    if incomplete_dropped:
        detail += f"（{incomplete_dropped} 个案例证明材料不全，按细则不计入）"
    if type_unsure:
        detail += f"（{type_unsure} 个案例类型无法机器确认，按类似运维项目计入）"
    if date_unsure:
        detail += f"（{date_unsure} 个案例签订时间无法确认，按有利计入）"
    if seal_unverified:
        detail += f"（{seal_unverified} 个案例盖章未核验，按有利计入）"
    score = _cap(score, criterion)
    # 终态零分理由（2026-12-01 宽口径）：一切 0 分如实注明——未见相关材料与
    # 描述（no_evidence）/ 类型门槛（type_gate）/ 时间窗（date_gate）/ 规则
    # 未达给分条件（rule_zero）。不再有"未核实待翻案"的 0 分。
    company_contracts = [
        record for record in inventory.contracts
        if record.source != "person_proof"
    ]
    unknown_amounts = any(record.amount_yuan is None for record in company_contracts)
    complete = (inventory.performance_section_found and bool(company_contracts)
                and not unknown_amounts and not unverified_notes
                and not pending_records)
    zero_reason = None
    if score == 0:
        if pending_records:
            # 案例材料未核实（扫描块）待视觉/OCR 恢复——不是规则结论 0。
            zero_reason = "material_unverified"
        elif type_dropped:
            zero_reason = "type_gate"
        elif date_dropped:
            zero_reason = "date_gate"
        elif incomplete_dropped:
            zero_reason = "rule_zero"
        elif company_contracts:
            zero_reason = "rule_zero"  # 有案例但金额/档位不达给分条件
        else:
            zero_reason = "no_evidence"  # 未见相关材料与描述
    warnings = []
    if unverified_notes:
        warnings.append({"code": "material_gap",
                         "message": "；".join(unverified_notes[:6])})
    if pending_records:
        warnings.append({"code": "material_pending",
                         "message": "；".join(pending_notes[:6])})
    gate_concern = bool(type_unsure or date_unsure or seal_unverified)
    if gate_concern:
        _gate_msgs = []
        if type_unsure:
            _gate_msgs.append(f"{type_unsure} 个案例类型无法机器确认")
        if date_unsure:
            _gate_msgs.append(f"{date_unsure} 个案例签订时间无法确认")
        if seal_unverified:
            _gate_msgs.append(f"{seal_unverified} 个案例盖章未核验")
        warnings.append({"code": "gate_unverified",
                         "message": "、".join(_gate_msgs) + "（按有利计入）"})
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        # 一切格子终态（R4）：有分 pass / 0 分 fail；材料缺口与三闸歧义
        # 只落 warnings+detail 标注（进材料完整度清单）。
        verdict="pass" if score > 0 else "fail",
        warnings=warnings,
        facts={"contracts": [
            {"name": r.name, "amount_yuan": str(r.amount_yuan), "pages": r.pages,
             "materials": r.materials, "materials_state": r.materials_state}
            for r in inventory.contracts
        ], "unverified_records": unverified_records,
            "pending_records": pending_records},
        pages=sorted({p for r in inventory.contracts for p in r.pages}),
        zero_reason=zero_reason,
        confidence=_confidence_from(inventory, complete),
        complete=complete,
    )


# ---------------------------------------------------------------------------
# Personnel
# ---------------------------------------------------------------------------
_RE_EXPERIENCE_RANGE = re.compile(
    r"(20\d{2})\s*年?\s*(?:\d{1,2}\s*月)?\s*(?:至|—|~|－|\-|到)\s*"
    r"(20\d{2})\s*年?\s*(?:\d{1,2}\s*月)?"
)
_RE_EXPERIENCE_YEARS = re.compile(r"(\d{1,2})\s*年(?:以上|及以上|余|多)?")


def _experience_years(text: str) -> Decimal | None:
    values: list[Decimal] = []
    for match in _RE_EXPERIENCE_RANGE.finditer(text or ""):
        values.append(Decimal(int(match.group(2)) - int(match.group(1)) + 1))
    for match in _RE_EXPERIENCE_YEARS.finditer(text or ""):
        # 「最近 3 年内无重大违法」等资格声明不是经验年限。
        prefix = (text or "")[max(0, match.start() - 4):match.start()]
        if re.search(r"最近|近\s*$", prefix):
            continue
        value = Decimal(match.group(1))
        if 0 < value <= 55:
            values.append(value)
    return max(values) if values else None


def _leader_experience_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    maximum = _max(criterion) or Decimal(0)
    text = _rule_text(criterion)
    tiers: list[tuple[Decimal, Decimal]] = []
    cn = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    for years, score in re.findall(
            r"([一二两三四五六七八九十\d]+)\s*年(?:以上|及以上|或以上)?[^。；]{0,25}?得\s*(\d+(?:\.\d+)?)\s*分", text):
        years_value = cn.get(years, years)
        tiers.append((Decimal(str(years_value)), Decimal(score)))
    tiers.sort(reverse=True)
    if not tiers:
        # P1（2026-11-28）护栏：规则文本解析不出任何年限档（案例计数形态误入
        # 本引擎等）→ 不给结论分，更不得锁 confirmed_absent 0（结论 0 绕过
        # VL 翻案救不回）；交回 LLM/vl_rescore 逐案例路径。
        return FastPathResult(
            Decimal(0), "规则未解析出可执行的年限档，转逐案例核验", "concern",
            {}, [], zero_reason="no_facts", complete=False, confidence="low",
        )
    leader_re = re.compile(r"项目负责人|项目经理|项目总监|技术负责人|总负责人")
    requires_proof = bool(re.search(r"需提供[^。；]{0,12}证明", text))
    candidates = []
    for person in inventory.persons:
        scope_ok = bool(leader_re.search(person.role or "")) or not any(
            leader_re.search(p.role or "") for p in inventory.persons
        )
        if not scope_ok:
            continue
        proof_pages = sorted(set(person.experience_pages or []) | set(person.pages or []))
        has_proof = bool(person.project_rows or person.experience_pages)
        if requires_proof and not has_proof:
            continue
        years = _leader_years_from_evidence(person, inventory)
        candidates.append((years, person, proof_pages))
    if not candidates:
        return FastPathResult(
            Decimal(0), "未从项目负责人资料中核定满足年限的类似项目经验", "concern",
            {"persons": [{"name": p.name, "role": p.role, "years": str(p.years) if p.years else None}
                         for p in inventory.persons]},
            sorted({page for p in inventory.persons for page in p.pages}),
            zero_reason="no_facts", complete=False, confidence="low",
        )
    years, person, proof_pages = max(candidates, key=lambda item: item[0] or Decimal(0))
    score = Decimal(0)
    if years is not None:
        for minimum, value in tiers:
            if years >= minimum:
                score = value
                break
    score = _cap(score, criterion)
    if years is None:
        detail = (f"项目负责人{person.name}的项目经历未载明可考年份"
                  "（需提供相关证明），未能证明达到细则最低年限档")
        zero_reason = "rule_zero"
    else:
        detail = f"项目负责人{person.name}类似项目经验约{years}年，按年限档计{score}分"
        zero_reason = None if score > 0 else "rule_zero"
    return FastPathResult(
        score=score, detail=detail, verdict="pass" if score > 0 else "fail",
        facts={"persons": [{"name": person.name, "role": person.role, "years": str(years)}]},
        pages=proof_pages,
        zero_reason=zero_reason,
        complete=True, confidence="high",
    )


def _leader_years_from_evidence(person: PersonRecord, inventory: MaterialInventory) -> Decimal | None:
    """负责人「类似项目经验」年限（2026-12-05 run241 c22 对齐人工）。

    语义=「具有 N 年类似项目经验」：自项目经历列明的**首个类似项目**起算至
    投标时点（项目周期起始年/投标落款年可考，run241 五家人工分判别实证）。
    - 显式年限（"共计 6 年"）优先；
    - 年份只认项目形态（"2018-2020 年度…""自 2013 年起""2022 年东方航空…"），
      排除毕业时间/证书编号形态；
    - 项目经历未载明可考年份 → None（不得按人员表工龄主张计分——
      集服人工 1 分实证：工龄 14 年主张 vs 2022 年起类似项目 3 年）。
    """
    texts = [str(person.experience or "")]
    page_by_no = {int(p.get("page_no") or 0): str(p.get("text") or "") for p in inventory.pages}
    for row in person.project_rows or []:
        texts.append(str(row.get("quote") or row.get("name") or ""))
        # 行证据页（负责人表"项目应列明细"列）——行 quote 常被表格抽取截断，
        # 页文本才带完整的年份序列与落款日期。
        if row.get("page_no") is not None:
            texts.append(page_by_no.get(int(row["page_no"] or 0), ""))
    # 取经历证明页（人员表整页会吸入同表邻行的他人项目年份，不取 person.pages）。
    for no in sorted(set(person.experience_pages or [])):
        texts.append(page_by_no.get(int(no or 0), ""))
    blob = "\n".join(texts)
    explicit = [Decimal(int(n)) for n in re.findall(r"(?:共计|合计|共)\s*(\d{1,2})\s*年", blob)]
    # 投标时点：项目周期「20xx-20xx 年度」起始年（取最晚=本项目周期），
    # 其次落款/表单日期「20xx 年 x 月」；不超过当前年。
    as_of = 0
    for start, _end in re.findall(r"(20\d{2})\s*[-~～—]\s*(20\d{2})\s*年度", blob):
        if not _is_graduation_year(blob, int(start)):
            as_of = max(as_of, int(start))
    if not as_of:
        for year, month in re.findall(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", blob):
            if int(month) <= 12 and not _is_graduation_year(blob, int(year)):
                as_of = max(as_of, int(year))
    try:
        from datetime import date as _date

        as_of = min(as_of, _date.today().year) if as_of else 0
    except Exception:  # noqa: BLE001
        pass
    starts = [int(n) for n in re.findall(r"(?:自|从)?\s*(20\d{2})\s*年(?:起|开始|至|以来)", blob)]
    ends: list[int] = []
    for a, b in re.findall(r"(20\d{2})\s*(?:年)?\s*[-~～—]\s*(20\d{2})\s*年?度?", blob):
        starts.append(int(a))
        ends.append(int(b))
    starts += [int(n) for n in re.findall(r"(20\d{2})\s*年(?!\s*\d{1,2}\s*月)", blob)]
    starts = [y for y in starts if 2000 <= y <= 2026 and not _is_graduation_year(blob, y)]
    ends = [y for y in ends if 2000 <= y <= 2026]
    if explicit:
        return max(explicit)
    if not starts:
        return None
    first = min(starts)
    # 终点=投标时点（项目周期/落款）或证据中活动年份的最晚者（"2024~2025"区间
    # 终点即在办证明）。
    end = max([y for y in (as_of, *ends, *starts) if y >= first], default=first)
    return Decimal(end - first)


def _is_graduation_year(blob: str, year: int) -> bool:
    """毕业时间/年龄语境里的年份不算项目起始年（"毕业时间 2008 年 9 月"）。"""
    for match in re.finditer(rf"(?:毕业时间|出生|年龄|岁)\s*[^0-9]{{0,6}}{year}", blob):
        return True
    return False


def _person_experience_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    maximum = _max(criterion) or Decimal(0)
    minimum_years = None
    match = _RE_YEARS_MIN.search(_rule_text(criterion))
    if match:
        minimum_years = Decimal(match.group(1))
    per_person = _RE_PER_PERSON.search(_rule_text(criterion))
    per = _decimal(per_person.group(1)) if per_person else Decimal(1)
    eligible: list[PersonRecord] = []
    related_re = re.compile(r"会议|多媒体|音视频|运维|维护|维保")
    for person in inventory.persons:
        # 规则原文点名「**驻场人员**具有 3 年以上…经验」——只有驻场岗位计入
        # （run241 五家人工判别实证：集服/西川的团队成员未标驻场人工 0 分）。
        if not re.search(r"驻[场厂]", person.role or ""):
            continue
        person_text = person.experience or ""
        for page in inventory.pages:
            if person.name and person.name in str(page.get("text") or ""):
                person_text += "\n" + str(page.get("text") or "")
        years = person.years or _experience_years(person_text)
        if years is not None and minimum_years is not None:
            if years >= minimum_years and re.search(r"驻[场厂]|维保|维护|团队|技术员", person.role or ""):
                eligible.append(person)
            continue
        if person.experience_pages or re.search(r"年|场", person_text):
            eligible.append(person)
    score = min(maximum, Decimal(len(eligible)) * (per or Decimal(0)))
    detail = (
        "驻场/团队人员经验：" + "、".join(
            f"{p.name}{('（' + str(p.years) + '年）') if p.years is not None else ''}"
            for p in eligible[:10]
        ) if eligible else "未从团队表检出满足年限的驻场/团队成员"
    )
    score = _cap(score, criterion)
    complete = inventory.personnel_table_found and inventory.personnel_detail_found
    if not eligible and any(
            "详见" in (p.experience or "") or "个人介绍" in (p.experience or "")
            for p in inventory.persons):
        # The table points at individual resumes instead of stating years;
        # let the LLM path read those pages rather than recording a hard zero.
        complete = False
    if not eligible and any(
            "负责" in (p.role or "") and p.years is not None
            and (minimum_years is None or p.years >= minimum_years)
            for p in inventory.persons):
        # Site-lead roles ("本部负责") may or may not be the clause's 驻场人员;
        # let the LLM decide instead of silently treating them as absent.
        complete = False
    zero_reason = None if score > 0 else ("confirmed_absent" if complete else "no_facts")
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if complete else "concern"),
        facts={"persons": [{"name": p.name, "role": p.role, "years": str(p.years) if p.years else None}
                           for p in inventory.persons]},
        pages=sorted({page for p in eligible for page in p.pages}),
        zero_reason=zero_reason, complete=complete,
        confidence=_confidence_from(inventory, complete),
    )


def _has_special_cert_pair(certs: list) -> bool:
    """c53「电工作业和登高作业证，具备齐全的每人得1分」：须同持电工族+登高族。"""
    joined = "、".join(str(c) for c in (certs or []))
    has_electric = any(k in joined for k in _SPECIAL_CERT_ELECTRIC)
    has_climbing = any(k in joined for k in _SPECIAL_CERT_CLIMBING)
    return has_electric and has_climbing


def _person_special_certs(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    maximum = _max(criterion) or Decimal(0)
    per_person = _RE_PER_PERSON.search(_rule_text(criterion))
    per = _decimal(per_person.group(1)) if per_person else Decimal(1)
    # P1-4：齐全 = 同时具备电工作业族 + 登高/高处族（见 _has_special_cert_pair）。
    eligible = []
    for person in inventory.persons:
        # 表格解析出的本人证书列是行级准确的——**有值即为准**；只有解析为空
        # （列交错表格漏捕）时才用姓名窄窗兜底。旧实现总是叠加宽窗，邻行的
        # 电工证被算进宋继勇（run241 科通人工 1 分、AI 误计 2 实证）。
        if person.certs:
            if _has_special_cert_pair(person.certs):
                eligible.append(person)
            continue
        row_text = person.name
        for page in inventory.pages:
            page_text = str(page.get("text") or "")
            if person.name and person.name in page_text:
                at = page_text.find(person.name)
                row_text += "\n" + page_text[max(0, at - 50):at + len(person.name) + 60]
        if _has_special_cert_pair([row_text]):
            eligible.append(person)
    score = min(maximum, Decimal(len(eligible)) * (per or Decimal(0)))
    detail = (
        "特种作业证两证齐全人员：" + "、".join(f"{p.name}（{'/'.join(p.certs)}）" for p in eligible[:10])
        if eligible else "未从团队表检出电工+登高两证齐全人员"
    )
    score = _cap(score, criterion)
    zero_reason = None if score > 0 else ("confirmed_absent" if inventory.personnel_table_found else "no_facts")
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if inventory.personnel_table_found else "concern"),
        facts={"persons": [{"name": p.name, "certs": p.certs} for p in inventory.persons]},
        pages=sorted({page for p in eligible for page in p.pages}),
        zero_reason=zero_reason,
        complete=inventory.personnel_table_found and any(p.certs for p in inventory.persons),
        confidence=_confidence_from(inventory, inventory.personnel_table_found),
    )


def _title_claim_near_name(person: PersonRecord, inventory: MaterialInventory) -> str:
    """人员表职称列为空时，从姓名邻窗取职称主张（资信表"…高级工程师认证"）。

    run241 西川张宏飞实证：团队表职称列为"/"，但资信表载"张宏飞建筑电气
    （建筑智能化）高级工程师认证"，人工 c54 计 2 分。
    """
    if not person.name:
        return ""
    for page in inventory.pages:
        text = str(page.get("text") or "")
        at = text.find(person.name)
        if at < 0:
            continue
        window = text[max(0, at - 40):at + len(person.name) + 60]
        match = re.search(r"高级工程师|中级工程师|工程师", window)
        if match:
            return "高级工程师" if match.group(0) == "高级工程师" else "工程师"
    return ""


def _person_title_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    maximum = _max(criterion) or Decimal(0)
    text = _rule_text(criterion)
    senior_match = _RE_SENIOR_SCORE.search(text)
    mid_match = _RE_MID_SCORE.search(text)
    senior_value = _decimal(senior_match.group(1)) if senior_match else Decimal(1)
    mid_value = _decimal(mid_match.group(1)) if mid_match else Decimal("0.5")
    # B4（run261 c28 实证）：①角色排除——细则「（技术负责人除外）」把被点名
    # 角色剔出计数（德勤把技术负责人姜小华计入）。②阈值形态「N名及以上…
    # 得M分」是人数门槛（≥N 合格→M 分），不是逐人加分求和。
    exclusions = tuple(
        word for word in re.findall(r"[（(]([^）)]{2,12})除外[）)]", text)
        for word in re.split(r"[或和、/]", word) if word.strip()
    )
    threshold = re.search(
        r"([一二两三四五六七八九十\d]+)\s*名及以上[^。；]{0,80}?得\s*(\d+(?:\.\d+)?)\s*分", text)
    # 阈值形态点名的证书族（"软考高级证书（系统分析师或系统架构设计师…）"）
    cert_targets = []
    if threshold:
        for group in re.findall(r"[（(]([^）)]{2,60})[）)]", text):
            cert_targets.extend(t.strip() for t in re.split(r"或|、|/", group)
                                if 2 <= len(t.strip()) <= 12)

    def _excluded(p) -> bool:
        role = str(p.role or "")
        return any(word.strip() and word.strip() in role for word in exclusions)

    senior = []
    mid = []
    qualified = []
    for p in inventory.persons:
        if _excluded(p):
            continue
        title = p.title or _title_claim_near_name(p, inventory)
        if threshold:
            hit = (title == "高级工程师"
                   or any(t and t in "、".join(str(c) for c in (p.certs or [])) for t in cert_targets))
            if hit:
                qualified.append(p)
            continue
        if title == "高级工程师":
            senior.append(p)
        elif title == "工程师":
            mid.append(p)
    if threshold:
        need = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5}.get(threshold.group(1))
        if need is None:
            try:
                need = int(threshold.group(1))
            except ValueError:
                need = 1
        value = _decimal(threshold.group(2)) or Decimal(0)
        score = value if len(qualified) >= need else Decimal(0)
        score = _cap(score, criterion)
        names = "、".join(p.name for p in qualified)
        detail = (f"满足规则证书/职称的成员 {len(qualified)} 人（门槛 {need} 名）：{names}"
                  if qualified else f"未检出满足规则证书/职称的成员（门槛 {need} 名）")
        if exclusions:
            detail += f"（已排除 {'、'.join(w.strip() for w in exclusions if w.strip())}）"
        zero_reason = None if score > 0 else (
            "confirmed_absent" if inventory.personnel_table_found else "no_facts")
        return FastPathResult(
            score=score, detail=detail + f"；合计 {score} 分",
            verdict="pass" if score > 0 else ("fail" if inventory.personnel_table_found else "concern"),
            facts={"persons": [{"name": p.name, "title": p.title} for p in qualified]},
            pages=sorted({page for p in qualified for page in p.pages}),
            zero_reason=zero_reason,
            complete=inventory.personnel_table_found and any(p.title for p in inventory.persons),
            confidence=_confidence_from(inventory, inventory.personnel_table_found),
        )
    score = min(maximum, Decimal(len(senior)) * (senior_value or Decimal(0))
                + Decimal(len(mid)) * (mid_value or Decimal(0)))
    detail = (
        f"高级工程师 {len(senior)} 人、工程师 {len(mid)} 人："
        + "、".join(p.name for p in senior + mid)
        if senior or mid else "未从团队表检出高级/中级工程师职称"
    )
    score = _cap(score, criterion)
    zero_reason = None if score > 0 else ("confirmed_absent" if inventory.personnel_table_found else "no_facts")
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if inventory.personnel_table_found else "concern"),
        facts={"persons": [{"name": p.name, "title": p.title} for p in inventory.persons]},
        pages=sorted({page for p in senior + mid for page in p.pages}),
        zero_reason=zero_reason,
        complete=inventory.personnel_table_found and any(p.title for p in inventory.persons),
        confidence=_confidence_from(inventory, inventory.personnel_table_found),
    )


def _person_equipment_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    maximum = _max(criterion) or Decimal(0)
    categories: dict[str, list[str]] = {}
    for person in inventory.persons:
        for cert in person.certs:
            for category, words in _EQUIPMENT_CATEGORIES:
                if any(word in cert for word in words):
                    categories.setdefault(category, []).append(f"{person.name}:{cert}")
    score = min(maximum, Decimal(len(categories)))
    detail = (
        "行业认证维修工程师设备类别：" + "；".join(
            f"{category}（{'、'.join(names[:3])}）" for category, names in categories.items()
        ) if categories else "未从团队表检出设备行业认证维修工程师"
    )
    score = _cap(score, criterion)
    zero_reason = None if score > 0 else ("confirmed_absent" if inventory.personnel_table_found else "no_facts")
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if inventory.personnel_table_found else "concern"),
        facts={"categories": {k: v for k, v in categories.items()}},
        pages=sorted({page for p in inventory.persons for page in p.pages}),
        zero_reason=zero_reason,
        complete=inventory.personnel_table_found and any(p.certs for p in inventory.persons),
        confidence=_confidence_from(inventory, inventory.personnel_table_found),
    )


# ---------------------------------------------------------------------------
# Additional resident commitment
# ---------------------------------------------------------------------------
def _rule_quote_noise(window: str) -> bool:
    """评分应答索引/细则复述行（"…得 2 分；见投标文件（）页"）不是投标承诺。

    run241 科通 c21 实证：唯一「额外增加驻场人员」命中在应答索引表的规则
    原文复述行（页面引用为空），人工 0 分；西川的命中在真实承诺章节，人工
    2 分。含评分措辞 + 指引性引用的窗口一律不当承诺证据。
    """
    return bool(re.search(r"得\s*\d+(?:\.\d+)?\s*分", window)
                and re.search(r"见投标文件|见投标技术文件|评分(?:细则|标准|索引)|评审索引|应答", window))


def _extra_resident_commitment_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    """“额外增加一名驻场人员（驻场地点由招标人确定）”按二值承诺项计分。"""
    maximum = _max(criterion) or Decimal(0)
    text = inventory.full_text or ""
    windows = []
    for match in re.finditer(r"额外增加|增加(?:一)?名[^。；\n]{0,20}驻场|驻场人员增加", text):
        candidate = text[max(0, match.start() - 180):min(len(text), match.end() + 260)]
        if _rule_quote_noise(candidate):
            continue
        windows.append(candidate)
    window = "\n".join(windows)
    has_extra = bool(re.search(r"额外增加|增加(?:一)?名[^。；\n]{0,20}驻场|驻场人员增加", window))
    has_free_location = bool(re.search(
        r"(?:驻场地点|地点|派驻地点)(?:由|需由|根据)?[^。；\n]{0,12}招标人(?:确定|指定|安排)"
        r"|由招标人(?:确定|指定|安排)(?:驻场)?地点", window,
    ))
    has_fixed_location = bool(re.search(
        r"(?:驻场(?:地点)?(?:在|位于|派驻)?)[^。；\n]{0,16}(?:本部|杭州卷烟厂|宁波卷烟厂|卷烟厂|园区|大楼)",
        window,
    ))
    # 规则读法（2026-12-05 run241 西川实证）：「承诺额外增加一名驻场人员的
    # （驻场地点由招标人确定），得 2 分」——给分条件是**额外驻场承诺**；
    # 括注是规则对驻场地点的安排说明，不是投标须同时出现的短语，不得当
    # 第二条件误杀（西川人工 2 分、旧匹配器双条件恒 0）。
    passed = has_extra
    score = maximum if passed else Decimal(0)
    detail = (
        "已核验额外增加驻场人员承诺"
        + ("，且驻场地点由招标人确定" if has_free_location else
           "（驻场地点条款未见明示，按细则括注安排执行）")
        if passed else
        "未核验到‘额外增加驻场人员’的承诺"
    )
    return FastPathResult(
        score=_cap(score, criterion), detail=detail + f"；合计 {_cap(score, criterion)} 分",
        verdict="pass" if passed else "fail",
        facts={"extra_resident_commitment": {
            "extra": has_extra, "free_location": has_free_location,
            "fixed_location": has_fixed_location,
        }},
        pages=sorted({
            int(page.get("page_no") or 0) for page in inventory.pages
            if re.search(r"额外增加|驻场人员增加|驻场地点", str(page.get("text") or ""))
        }),
        zero_reason=None if passed else "confirmed_absent",
        complete=bool(windows),
        confidence=_confidence_from(inventory, bool(windows)),
    )


# ---------------------------------------------------------------------------
# Value-added services
# ---------------------------------------------------------------------------
def _value_items_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    maximum = _max(criterion) or Decimal(0)
    per_person = _RE_PER_PERSON.search(_rule_text(criterion))
    per = _decimal(per_person.group(1)) if per_person else Decimal(1)
    score = min(maximum, Decimal(len(inventory.value_items)) * (per or Decimal(0)))
    detail = (
        "增值服务清单：" + "、".join(item.name for item in inventory.value_items[:10])
        if inventory.value_items else "未在增值服务章节检出清单条目"
    )
    score = _cap(score, criterion)
    # 增值服务章节已定位且过滤后 0 项 → 确认无合格增值服务（0 分）；
    # 章节未定位 → no_facts 交 LLM（清单形态多样，run241 科通人工满分实证）。
    if score > 0:
        complete = True
        zero_reason = None
    elif inventory.value_section_found:
        complete = True
        zero_reason = "confirmed_absent"
        detail += "（已定位增值服务章节，未检出合格清单条目）"
    else:
        complete = False
        zero_reason = "no_facts"
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if complete else "concern"),
        facts={"items": [{"name": item.name, "page": item.page} for item in inventory.value_items]},
        pages=[item.page for item in inventory.value_items],
        zero_reason=zero_reason, complete=complete,
        confidence=_confidence_from(inventory, complete),
    )


# ---------------------------------------------------------------------------
# Binary response commitment
# ---------------------------------------------------------------------------
def _response_commitment_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    """“优于要求响应时间一半且有可行方式”是二值承诺项，不套响应小时档位。"""
    maximum = _max(criterion) or Decimal(0)
    text = inventory.full_text or ""
    anchors = []
    for match in re.finditer(r"应急响应|非工作时间|非招标人工作时间|响应时间", text):
        start = max(0, match.start() - 300)
        end = min(len(text), match.end() + 700)
        candidate = text[start:end]
        if _rule_quote_noise(candidate):
            continue
        anchors.append(candidate)
    window = "\n".join(anchors)
    has_half = bool(re.search(
        r"优于[^。；]{0,50}(?:一半|1\s*/\s*2|50\s*%)"
        r"|(?:常规要求|招标要求|要求)[^。；]{0,16}(?:服务)?响应时间[^。；]{0,10}一半"
        r"|响应时间[^。；]{0,50}(?:常规要求|招标要求|要求)[^。；]{0,20}(?:50\s*%|一半)"
        r"|控制在[^。；]{0,30}(?:50\s*%|一半)(?:以内|之内)?"
        r"|(?:缩短|减少|降低|减半)[^。；]{0,30}(?:一半|50\s*%|1\s*/\s*2)"
        r"|(?:不高于|不超过|短于|低于)[^。；]{0,30}(?:一半|50\s*%)"
        r"|(?:一半|50\s*%)[^。；]{0,10}(?:以内|之内|以下)",
        window,
    ))
    # 承诺值算术（"30 分钟内到场（要求 1 小时）"= 明显优于一半）：响应时间
    # 数值 ≤ 要求数值的一半同样认定。
    if not has_half:
        for match in re.finditer(
                r"(\d+(?:\.\d+)?)\s*(分钟|小时)[^。；\n]{0,40}[（(][^）)]{0,30}?(?:要求|常规|招标要求)[^）)]{0,20}?(\d+(?:\.\d+)?)\s*(分钟|小时)",
                window):
            unit = {"分钟": 1.0, "小时": 60.0}
            promised = float(match.group(1)) * unit[match.group(2)]
            required = float(match.group(3)) * unit[match.group(4)]
            if required > 0 and promised <= required / 2:
                has_half = True
                break
    has_method = bool(re.search(r"方式|措施|流程|值班|电话|远程|到场|可行|响应机制", window))
    score = maximum if has_half else Decimal(0)
    score = _cap(score, criterion)
    if score > 0:
        complete = True
        zero_reason = None
        detail = ("已核验非工作时间应急响应承诺优于要求一半"
                  + ("，并含可行响应方式" if has_method else "（可行方式按细则括注由评标委员会评审）"))
    else:
        # 未匹配到半时承诺 ≠ 确认无承诺（措辞形态多样，run241 科通/速腾/集服
        # 人工满分实证）——不锁 confirmed_absent，转 LLM 按细则原文判定。
        complete = False
        zero_reason = "no_facts"
        detail = "未匹配到‘优于要求响应时间一半’承诺的确定性措辞，转逐条评审"
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else "concern",
        facts={"response_commitment": {"half": has_half, "method": has_method}},
        pages=sorted({
            int(page.get("page_no") or 0) for page in inventory.pages
            if re.search(r"应急响应|非招标人工作时间|响应时间", str(page.get("text") or ""))
        }),
        zero_reason=zero_reason,
        complete=complete,
        confidence=_confidence_from(inventory, complete),
    )


# ---------------------------------------------------------------------------
# Certificates
# ---------------------------------------------------------------------------
def _platform_query_families(inventory: MaterialInventory) -> set[str]:
    families: set[str] = set()
    for page in inventory.pages:
        found, _numbers = platform_query_details(
            str(page.get("text") or ""), require_seal=True
        )
        families.update(found)
    return families


def _query_screenshot_proof_present(inventory: MaterialInventory) -> bool:
    """只认实际查询截图/平台详情页，不把证书上的‘可查询’免责声明当截图。"""
    from app.engine.material_inventory import _is_platform_detail_page

    for page in inventory.pages:
        raw = str(page.get("text") or "")
        text = re.sub(r"\s+", "", raw)
        if _is_platform_detail_page(raw):
            return True
        if re.search(r"附[^。；\n]{0,20}(?:认证认可信息公共服务平台|住建部|建筑市场监管|音视频)[^。；\n]{0,20}查询截图", text):
            return True
        if re.search(r"(?:认证认可信息公共服务平台|cx\.cnca\.cn|住建部|建筑市场监管|音视频)[^。；\n]{0,30}查询截图", text):
            return True
    return False


def _cert_count_tier_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    maximum = _max(criterion) or Decimal(0)
    query_required = requires_platform_certificate_query(criterion)
    query_families = _platform_query_families(inventory) if query_required else set()
    query_proof = _query_screenshot_proof_present(inventory) if query_required else True
    families: list[str] = []
    skipped_unverified: list[str] = []
    for cert in inventory.certs:
        key = cert.normalized or normalize_cert(cert.name)
        if not (key.startswith("ISO") or "信息技术服务" in (cert.name or "")):
            continue
        if query_required:
            if not query_proof:
                continue
            if query_families and key not in query_families and cert.backing is False:
                continue
            if not query_families and cert.backing is False:
                continue
            if not query_families and cert.backing is None:
                skipped_unverified.append(key)
        if key not in families:
            families.append(key)
    # Tiers from the rule text: "两项得1分，三项得2分".
    tiers: dict[int, Decimal] = {}
    for raw_n, raw_score in _RE_TWO_THREE_TIER.findall(_rule_text(criterion)):
        n = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5}.get(raw_n)
        if n is None:
            try:
                n = int(raw_n)
            except ValueError:
                continue
        value = _decimal(raw_score)
        if value is not None:
            tiers[n] = value
    grouped_count = len(families)
    rule_text = _rule_text(criterion)
    if "信息技术服务认证" in rule_text and re.search(r"两项得\s*1\s*分.{0,20}三项得", rule_text):
        keys = set(families)
        grouped_count = 0
        if any(k in keys for k in ("ISO9001", "质量管理体系")):
            grouped_count += 1
        if any(k in keys for k in ("ISO14001", "ISO45001", "环境管理体系", "职业健康安全管理体系", "GBT24001", "GBT45001")):
            grouped_count += 1
        if any(k in ("ITSERVICE", "ISO20000") or "信息技术服务" in k for k in keys):
            grouped_count += 1
    score = Decimal(0)
    for minimum in sorted(tiers):
        if grouped_count >= minimum:
            score = max(score, tiers[minimum])
    score = _cap(score, criterion)
    detail = (
        f"有效体系认证 {grouped_count} 项（原始证书族 {len(families)} 项）：{'、'.join(families)}"
        if families else "未检出 ISO/信息技术服务管理体系认证证书"
    )
    if query_required and not query_proof:
        detail = "未见认证平台查询结果截图，按规则不计体系认证分"
    if skipped_unverified:
        detail += f"（{'、'.join(skipped_unverified)} 仅有申报/未见查询截图，按未核验计入）"
    complete = bool(inventory.certs) or inventory.cert_section_present
    # 证书页常为纯扫描件（咏数 p36-44、公众 p35-40）：文本层只有章节标题，
    # 机器看见 1 项 ≠ 只有 1 项。标题页点名的 ISO 族多于已识别证书时，
    # 本格交回视觉/OCR 恢复链（set no_facts），不落确定性低分。
    heading_families: set[str] = set()
    for page in inventory.pages:
        text = str(page.get("text") or "")
        for number in re.findall(r"ISO\s*(?:/IEC)?\s*(9001|20000|27001|14001|45001)",
                                 text, re.I):
            heading_families.add("ISO" + number)
    partial_scan_gap = (score < maximum and len(families) < 3
                        and len(heading_families) > len(families))
    if partial_scan_gap:
        complete = False
    zero_reason = None if score > 0 else ("confirmed_absent" if complete else "no_facts")
    if partial_scan_gap:
        zero_reason = "no_facts"
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if complete else "concern"),
        facts={"certificates": families},
        pages=sorted({page for cert in inventory.certs for page in cert.pages}),
        zero_reason=zero_reason, complete=complete,
        confidence=_confidence_from(inventory, complete),
    )


def _cert_level_tier_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    """ITSS 等级档（2026-12-05 测试4 c14）：四级 1 分、三级及以上 2 分。"""
    maximum = _max(criterion) or Decimal(0)
    records = [c for c in inventory.certs
               if re.search(r"ITSS|信息技术服务标准", c.name or "", re.I)]
    complete = bool(inventory.cert_section_present)
    if not records:
        # ITSS 证书页常是扫描件（测试4 五家 p35/47/56 等只有标题+证书图）：
        # 文本层读不到等级不等于没提供。标题出现 ITSS 时交视觉恢复链，
        # 不落确定性 0（run267 该格由 visual_fallback 得 2）。
        mentioned = any(
            re.search(r"ITSS|信息技术服务标准", str(page.get("text") or ""))
            for page in inventory.pages
        )
        if mentioned:
            complete = False
        return FastPathResult(
            score=Decimal(0),
            detail="未识别到 ITSS 证书（未见相关材料与描述）",
            verdict="fail" if complete else "concern",
            facts={"certificates": []},
            pages=[],
            zero_reason="confirmed_absent" if complete else "no_facts",
            complete=complete,
            confidence="low",
        )
    best = Decimal(0)
    details: list[str] = []
    unverified = False
    for cert in records:
        level = str(cert.level or "")
        if re.search(r"(?:一|二|三|壹|贰|叁)\s*级|(?:1|2|3)\s*级", level):
            value = Decimal(2)
        elif re.search(r"(?:四|肆)\s*级|4\s*级", level):
            value = Decimal(1)
        else:
            value = Decimal(1)  # 等级未识别：按最低档计分并标注（材料存在即计分）
            unverified = True
        best = max(best, value)
        details.append(f"{cert.name}（{level or '等级未识别'}）→{value}分")
    score = _cap(best, criterion) if maximum else best
    detail = "ITSS 证书等级：" + "、".join(details)
    if unverified:
        detail += "；等级未识别，按四级（1分）保守计入，标注未核验"
    return FastPathResult(
        score=score,
        detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else "fail",
        facts={"certificates": [c.name for c in records]},
        pages=sorted({p for c in records for p in (c.pages or [])}),
        zero_reason=None if score > 0 else "confirmed_absent",
        complete=complete,
        confidence="high" if complete else "low",
    )


def _cert_level_sum_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    maximum = _max(criterion) or Decimal(0)
    text = _rule_text(criterion)
    scores: dict[str, Decimal] = {}
    for cert in inventory.certs:
        name = cert.name or ""
        level = cert.level or ""
        value = None
        family = None
        if "电子与智能化" in name:
            family = "电子与智能化工程专业承包"
            if level == "一级":
                value = Decimal(1)
            elif level == "二级":
                value = Decimal("0.5")
        elif "音视频" in name and ("集成" in name or "系统" in name):
            family = "音视频集成工程能力"
            if level == "一级":
                value = Decimal(1)
            elif level == "二级":
                value = Decimal("0.5")
        if value is not None and family is not None:
            scores[family] = max(scores.get(family, Decimal(0)), value)
    # （1）体系认证档（run241 c15 半边漏计实证）："ISO9001 质量管理、环境管理
    # 及职业健康安全管理体系认证、信息技术服务认证两项得 1 分，三项得 2 分"——
    # 与（2）资质等级分**合并**计，旧实现只算（2）致科通/安保/速腾各 −1~−2。
    tier_note = ""
    if re.search(r"两项得\s*1\s*分[^。；]{0,14}三项得", text):
        # P2-2-C：按细则原文的**分组**判定——「ISO9001 质量管理、环境管理及
        # 职业健康安全管理体系认证、信息技术服务认证 两项得 1 分，三项得 2 分」
        # 是 3 个计数项（①ISO9001 质量管理 ②环境+职安合一项 ③信息技术服务
        # 认证），不是 flat ISO 张数（科通 p38-40 三张体系证书=2 项→1 分，
        # 人工 2.5 实证；flat 3 张→2 分过给 +1）。
        # 2026-12-05 用户口径：材料存在即计分；backing None（扫描/未绑定）也计入，
        # 只有确认无复印件（False）才排除。
        keys = {normalize_cert(c.name) for c in inventory.certs
                if normalize_cert(c.name) and c.backing is not False}
        grouped = 0
        if any(k in keys for k in ("ISO9001", "质量管理体系")):
            grouped += 1
        if any(k in keys for k in ("ISO14001", "ISO45001", "环境管理体系",
                                   "职业健康安全管理体系", "GBT24001", "GBT45001")):
            grouped += 1
        if any(("ITSERVICE" in k or "ISO20000" in k or "信息技术服务" in k) for k in keys):
            grouped += 1
        if grouped >= 3:
            scores["体系认证（三体系+信息技术服务）"] = Decimal(2)
        elif grouped >= 2:
            scores["体系认证（三体系+信息技术服务）"] = Decimal(1)
        tier_note = f"（体系认证 {grouped} 项）"
    score = min(maximum, sum(scores.values(), Decimal(0)))
    score = _cap(score, criterion)
    detail = (
        ("资质等级：" + "、".join(f"{name}={value}分" for name, value in scores.items())) + tier_note
        if scores else "未检出电子与智能化/音视频集成资质证书等级"
    )
    complete = bool(inventory.certs) or inventory.cert_section_present
    zero_reason = None if score > 0 else ("confirmed_absent" if complete else "no_facts")
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if complete else "concern"),
        facts={"certificates": [
            {"name": c.name, "level": c.level, "pages": c.pages} for c in inventory.certs
        ]},
        pages=sorted({page for cert in inventory.certs for page in cert.pages}),
        zero_reason=zero_reason, complete=complete,
        confidence=_confidence_from(inventory, complete),
    )


# ---------------------------------------------------------------------------
# Person-level certificates (拟派负责人/工程师的 ITIL、PMP 等)
# ---------------------------------------------------------------------------
_RE_CERT_TARGET = re.compile(r"(?:具有|具备|持有)\s*([^，。；;、]{2,40}?)\s*(?:认证|证书)")
_RE_LEADER_ROLE = re.compile(r"负责人|项目经理|项目总监")


def _norm_material_text(value: Any) -> str:
    return re.sub(r"[^0-9a-zA-Z一-龥]", "", str(value or "")).lower()


def _person_cert_targets(text: str) -> list[str]:
    """规则文本点名的证书族：`具有<X>认证/证书得N分` → [X]。

    只认"具有/具备/持有…认证/证书"句式——"提供证书复印件""以上认证证书"
    等材料说明不会成为证书目标。
    """
    seen: set[str] = set()
    out: list[str] = []
    def _add_variants(name: str) -> None:
        variants = [name]
        # 2026-12-05 测试4 c24：“项目经理PMP证书或工程师职称证书”拆成
        # PMP / 工程师 两个证书目标；否则长短语无法与人名表证书列匹配。
        for part in re.split(r"或|、|/|；|;", name):
            part = re.sub(
                r"^(?:项目负责人|项目经理|项目总监|驻厂负责人|驻场负责人|"
                r"技术负责人|项目技术负责人)\s*", "", part.strip())
            part = re.sub(r"(?:证书|认证|职称|复印件|扫描件|原件)+\s*$", "", part)
            part = part.strip()
            if len(_norm_material_text(part)) >= 2:
                variants.append(part)
        for variant in variants:
            key = _norm_material_text(variant)
            if len(key) < 2 or key in seen:
                continue
            seen.add(key)
            out.append(variant)

    for match in _RE_CERT_TARGET.finditer(text or ""):
        _add_variants(re.sub(r"\s+", " ", match.group(1)).strip(" 、，。；;"))
    # “具有 A 证书或 B 职称证书”整句（现有正则停在第 1 个「证书」）
    for match in re.finditer(r"(?:具有|具备|持有)\s*([^，。；;]{2,80})", text or ""):
        phrase = match.group(1)
        # 只扩展「证书/认证」并列短语；职称等级档（"高级工程师或以上职称"）
        # 不是证书目标，仍走 title_tier（测试2 c25 回归锚）。
        if ("或" in phrase or "、" in phrase) and re.search(
                r"证书|认证|PMP|资格|软考", phrase):
            _add_variants(re.sub(r"\s+", " ", phrase).strip(" 、，。；;"))
    return out


def _person_in_scope(person: PersonRecord, scope: str) -> bool:
    is_leader = bool(_RE_LEADER_ROLE.search(str(person.role or "")))
    if scope == "leader":
        return is_leader
    if scope == "member":
        return not is_leader
    return True


def _person_has_cert(person: PersonRecord, target_key: str) -> bool:
    if not target_key:
        return False
    values = list(getattr(person, "certs", []) or [])
    title = getattr(person, "title", "") or ""
    if title:
        values.append(title)
    for cert in values:
        cert_key = _norm_material_text(cert)
        if cert_key and (target_key in cert_key or cert_key in target_key):
            return True
    return False


def _cert_copy_state(target: str, pages: list[dict]) -> bool | None:
    """证书复印件页三态（与公司证书背书同语义）：OCR/扫描页命中 → True；
    仅文本申报、文档含扫描页 → None（计入+疑问）；全文可读且无命中 → False。"""
    key = _norm_material_text(target)
    if not key:
        return None
    has_scan = any(str(p.get("source") or "") in ("ocr", "ocr_img") for p in pages)
    for page in pages:
        if (str(page.get("source") or "") in ("ocr", "ocr_img")
                and key in _norm_material_text(page.get("text") or "")):
            return True
    return None if has_scan else False


def _cloud_section_present(inventory: MaterialInventory) -> bool:
    """标书是否真提供了「云平台开发或运维经验」专项小节（非评分索引行）。

    测试4 c16 规则原文要求投标人具有云平台开发/运维经验，可提供运维团队云
    平台产品认证。恒朴 7.7（p65-66）/咏数 2.7.7（p45）有专项小节；公众/邮电
    只在公司简介或目录里出现证书名，人工均 0 分。
    """
    for page in inventory.pages:
        text = str(page.get("text") or "")
        if "云平台开发或运维经验" not in text and "云平台产品认证" not in text:
            continue
        compact = re.sub(r"\s+", "", text)
        if "评审内容" in compact or "见投标文件" in compact or "详细评审索引" in compact:
            continue
        if re.search(r"(?:^|\n)\s*(?:\d+(?:[.．]\d+)*[.．]?\s*)?(?:7[.．]7|2[.．]7[.．]7)",
                     text):
            return True
        if re.search(r"(?:^|\n)\s*(?:\d+(?:[.．]\d+)*[.．]?\s*)?"
                     r"投标人具有相应云平台开发或运维经验", text):
            return True
    return False


def _person_cloud_score(criterion: dict, inventory: MaterialInventory,
                        params: dict | None = None) -> FastPathResult:
    """运维团队云平台产品认证/培训证书计数（2026-12-05 测试4 c16）。"""
    from app.engine.objective import _cert_family_match, _tier_score
    from app.engine.vl_rescore import _person_social_state

    params = dict(params or criterion.get("params") or {})
    maximum = _max(criterion) or Decimal(0)
    tiers = params.get("tiers") or [
        {"min_count": 2, "score": "1"}, {"min_count": 4, "score": "2"},
    ]
    complete = bool(inventory.cert_section_present) or inventory.personnel_table_found
    if not _cloud_section_present(inventory):
        return FastPathResult(
            score=Decimal(0),
            detail="未提供「云平台开发或运维经验」专项材料（细则要求）",
            verdict="fail" if complete else "concern",
            facts={"cloud_certs": []},
            pages=[],
            zero_reason="confirmed_absent" if complete else "no_facts",
            complete=complete,
            confidence="high" if complete else "low",
        )
    def _cloud_family(cert: str) -> str:
        text = str(cert)
        if re.search(r"阿里云|ACP|ACE|ACA|Apsara", text, re.I):
            return "aliyun"
        if re.search(r"华为云|华为认证|HCIP|HCIE|HCIA|HCNA|HCCDP", text, re.I):
            return "huawei"
        if re.search(r"天翼云", text):
            return "tianyi"
        if re.search(r"腾讯云", text):
            return "tencent"
        if re.search(r"移动云", text):
            return "mobile"
        if re.search(r"AWS|Azure", text, re.I):
            return "global"
        return "generic"

    holders: list[str] = []
    units = 0
    for person in inventory.persons:
        social = _person_social_state(person, inventory)
        if social is False:
            continue
        cloud = [cert for cert in (person.certs or [])
                 if _cert_family_match(str(cert), "cloud")]
        # 同一张证书常被拆成厂商+缩写两个 token（阿里云 + ACP）；按厂商族
        # 每族只计 1 项，避免一人一证被算成两项。
        families = {_cloud_family(cert) for cert in cloud}
        specific = families - {"generic"}
        chosen = specific or families
        if not chosen:
            continue
        units += len(chosen)
        display = [cert for cert in cloud
                   if _cloud_family(cert) in chosen]
        holders.append(f"{person.name}（{'、'.join(str(c) for c in display)}）")
    score = _tier_score(tiers, Decimal(units))
    score = _cap(score if score is not None else Decimal(0), criterion)
    if holders:
        detail = f"运维团队成员云平台认证 {units} 项：" + "；".join(holders)
    elif inventory.persons:
        detail = "已定位云平台经验小节，但团队人员表未检出云平台产品认证/培训证书"
    else:
        detail = "未识别到项目团队人员表"
    return FastPathResult(
        score=score,
        detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if complete else "concern"),
        facts={"cloud_certs": holders, "count": units},
        pages=[],
        zero_reason=None if score > 0 else (
            "confirmed_absent" if complete else "no_facts"),
        complete=complete,
        confidence="high" if inventory.personnel_table_found else "low",
    )


def _resident_person_score(criterion: dict, inventory: MaterialInventory) -> FastPathResult:
    """驻厂运维人员配置（2026-12-05 测试4 c27）：云证书 + 社保 + 项目经验每人1分。"""
    from app.engine.objective import _cert_family_match
    from app.engine.vl_rescore import _person_social_state

    params = dict(criterion.get("params") or {})
    maximum = _max(criterion) or Decimal(0)
    per = _decimal(params.get("per_item")) or Decimal(1)
    max_items = int(params.get("max_items") or 3)
    qualified = []
    reasons = []
    for person in inventory.persons:
        if not re.search(r"驻[厂场]", str(person.role or "")):
            continue
        cloud_values = list(person.certs or [])
        if person.title:
            cloud_values.append(person.title)
        if person.experience:
            cloud_values.append(person.experience)
        cloud = any(_cert_family_match(str(cert), "cloud")
                    for cert in cloud_values)
        if not cloud:
            reasons.append(f"{person.name}:无云平台认证")
            continue
        if _person_social_state(person, inventory) is False:
            reasons.append(f"{person.name}:社保确认缺")
            continue
        if not (getattr(person, "project_rows", None) or []):
            reasons.append(f"{person.name}:无项目经验")
            continue
        qualified.append(person)
    units = min(len(qualified), max_items)
    score = _cap(Decimal(units) * per, criterion)
    detail = (
        "驻厂人员：" + "、".join(p.name for p in qualified) + f"（{units} 人）"
        if qualified else "未检出同时具备云平台认证/社保/项目经验的驻厂人员"
    )
    if reasons:
        detail += "；" + "；".join(reasons[:6])
    complete = inventory.personnel_table_found
    return FastPathResult(
        score=score, detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if complete else "concern"),
        facts={"persons": [p.name for p in qualified]},
        pages=sorted({page for p in qualified for page in (p.pages or [])}),
        zero_reason=None if score > 0 else (
            "confirmed_absent" if complete else "no_facts"),
        complete=complete,
        confidence="high" if complete else "low",
    )


def _person_cert_score(criterion: dict, inventory: MaterialInventory,
                       params: dict | None = None) -> FastPathResult:
    params = dict(params or criterion.get("params") or {})
    scope = str(params.get("person_scope") or "")
    maximum = _max(criterion) or Decimal(0)
    per_item = _decimal(params.get("per_item")) or Decimal(0)
    max_items = int(params.get("max_items") or 0)
    targets = _person_cert_targets(_rule_text(criterion))
    persons = [p for p in inventory.persons if _person_in_scope(p, scope)]
    matched: list[str] = []
    backing: dict[str, bool | None] = {}
    holders: list[str] = []
    for target in targets:
        key = _norm_material_text(target)
        hit = [p for p in persons if _person_has_cert(p, key)]
        if not hit:
            continue
        matched.append(target)
        backing[target] = _cert_copy_state(target, inventory.pages)
        holders.extend(f"{p.name}（{target}）" for p in hit)
    tiers = params.get("tiers") or []
    if tiers and str(params.get("field") or "") == "performance":
        # 人员“证书门槛 + N 个经验案例”档位（测试4 c24）：证书是门槛，
        # 计分对象是项目经历案例数（2/4 个 → 1/2 分），不是证书本数。
        # 门槛只认证书清单里的证书（职称文字不够），且人员必须在团队表中
        # （邮电范雪庆只在负责人表单 → 人工 0；中科胡剑只有“中级工程师”
        # 职称文字、无证书清单 → 人工 0）。
        from app.engine.objective import _tier_score

        def _cert_list_has(person: PersonRecord, target_key: str) -> bool:
            for cert in getattr(person, "certs", []) or []:
                cert_key = _norm_material_text(cert)
                if cert_key and (target_key in cert_key or cert_key in target_key):
                    return True
            return False

        cert_people = [
            p for p in persons
            if getattr(p, "in_personnel_table", False)
            and any(_cert_list_has(p, _norm_material_text(t)) for t in targets)
        ]
        # B4（run261 恒朴 c24 实证）：计数对象是**项目负责人本人**的项目实施
        # 经验——旧实现 sum(cert_people 全体的 project_rows)，把团队成员简历
        # 混入。细则点名「项目负责人具有…N 个及以上信息系统项目实施经验」。
        leader_people = [p for p in cert_people
                         if re.search(r"项目负责|项目经理|项目总监",
                                      str(p.role or ""))] or cert_people
        # 实施经验类型过滤：细则限定「项目**实施**经验」，纯运维/维保类
        # 项目名（"…运维项目/运行维护项目"）不属实施经验（恒朴 7 行简历
        # 实证：2 个实施类（信创化改/App 建设）恰为人工的「2 个实施经验」）。
        # 仅当细则点名「实施经验」时启用；「运维案例」类细则不过滤。
        rule_says_impl = "实施经验" in _rule_text(criterion)

        def _is_impl_case(name: str) -> bool:
            compact = _norm_material_text(name)
            if re.search(r"实施|建设|开发|改造|升级|新建|部署|信创化", compact):
                return True
            return not re.search(r"运维|运行维护|维保|维护|保养", compact)

        case_rows: list = []
        for p in leader_people:
            for row in (getattr(p, "project_rows", None) or []):
                if rule_says_impl and not _is_impl_case(str(row.get("name") or "")):
                    continue
                case_rows.append(row)
        case_units = len(case_rows)
        tier_score = _tier_score(tiers, Decimal(case_units))
        score = _cap(tier_score if tier_score is not None else Decimal(0), criterion)
        detail = (
            f"证书门槛：{len(cert_people)} 人持证（负责人 {len(leader_people)} 人）；"
            f"经验案例 {case_units} 个 → {score} 分"
            if cert_people else "团队人员情况表中未检出规则点名的证书"
        )
        complete = inventory.personnel_table_found and bool(persons)
        return FastPathResult(
            score=score,
            detail=detail + f"；合计 {score} 分",
            verdict="pass" if score > 0 else ("fail" if complete else "concern"),
            facts={"certificates": matched, "cert_backing": backing,
                   "holders": holders},
            pages=[],
            zero_reason=None if score > 0 else (
                "confirmed_absent" if complete else "no_facts"),
            complete=complete,
            confidence="high" if inventory.personnel_table_found else "low",
        )
    if str(params.get("_objective_form") or "") == "per_item":
        units = len({p.name for p in persons
                     if any(_person_has_cert(p, _norm_material_text(t)) for t in targets)})
    else:
        units = len(matched)
    effective = min(Decimal(units), Decimal(max_items)) if max_items else Decimal(units)
    score = _cap(effective * per_item, criterion)
    if matched:
        detail = "人员证书：" + "、".join(holders)
    elif not inventory.personnel_table_found:
        detail = "未定位到项目团队人员情况表"
    elif not persons:
        detail = ("未识别到项目负责人" if scope == "leader" else "未识别到团队成员")
    else:
        detail = "团队人员情况表中未检出规则点名的证书"
    doubts = [name for name, state in backing.items() if state is None]
    if doubts:
        detail += f"（{'、'.join(doubts)} 仅见申报、未见复印件页，按证书清单计入）"
    missing = [name for name, state in backing.items() if state is False]
    if missing:
        detail += f"（{'、'.join(missing)} 确认无证书复印件，不计）"
    complete = inventory.personnel_table_found and bool(persons)
    zero_reason = None if score > 0 else ("confirmed_absent" if complete else "no_facts")
    return FastPathResult(
        score=score,
        detail=detail + f"；合计 {score} 分",
        verdict="pass" if score > 0 else ("fail" if complete else "concern"),
        facts={"certificates": matched, "cert_backing": backing,
               "holders": holders},
        pages=[],
        zero_reason=zero_reason,
        complete=complete,
        confidence="high" if inventory.personnel_table_found else "low",
    )


def _generic_engine_score(criterion: dict, inventory: MaterialInventory,
                         params: dict[str, Any]) -> FastPathResult | None:
    from app.services.automatic_scoring_service import _ENGINES
    from app.engine.objective import score_count

    facts = inventory.to_bid_facts()
    engine = params.get("engine")
    # 承诺值字段的全文抽取语料（包A）：该家 source=='text' 页的文本层拼接，
    # 纯文本零成本（严禁 OCR/视觉/读页图）。facts.text 已是全页文本，语料作为
    # score_value_* 的第三级兜底契约注入，供前两级（窗口/送审选段）都抽不到时使用。
    text_corpus = "\n".join(
        str(p.get("text") or "") for p in inventory.pages
        if str(p.get("source") or "text") == "text"
    )
    scoring_criterion = {
        **criterion,
        "verified_facts": {"inventory": inventory.audit},
        "cert_backing": inventory.cert_backing,
        "cert_section_present": inventory.cert_section_present,
        "fulltext_corpus": text_corpus,
    }
    try:
        if engine in _ENGINES:
            result = _ENGINES[engine](scoring_criterion, params, facts)
        else:
            result = score_count(scoring_criterion, params, facts)
    except Exception:  # noqa: BLE001 - unsupported shape falls back to LLM
        return None
    score = _cap(Decimal(str(result.score or 0)), criterion)
    zero_reason = getattr(result, "zero_reason", None)
    unresolved = getattr(result, "unresolved", None)
    verdict = "pass" if score > 0 else "fail"
    complete = not bool(unresolved)
    if engine in ("value_tier", "value_linear") and unresolved == "no_facts":
        # 包A 第 3 步：承诺值"抽取失败"不是"不符合"结论——不得按 fail/0 定格。
        # 交 fastpath_cell 走残差 LLM 抽值轮，仍抽不到则落暂定兜底
        # （kind=value_extraction_unresolved，未定分待人工）。
        zero_reason = "value_extraction_unresolved"
        verdict = "concern"
        complete = False
    return FastPathResult(
        score=score, detail=str(result.detail or "") + f"；合计 {score} 分",
        verdict=verdict,
        facts={"detail": result.detail},
        pages=[],
        zero_reason=zero_reason,
        confidence="medium",
        complete=complete,
    )


def score_objective(criterion: dict, inventory: MaterialInventory) -> FastPathResult | None:
    plan = build_objective_plan(criterion)
    if plan is None:
        return None
    if plan.kind == "contracts":
        return _score_contracts(criterion, inventory)
    if plan.kind == "leader_experience":
        return _leader_experience_score(criterion, inventory)
    if plan.kind == "person_experience":
        return _person_experience_score(criterion, inventory)
    if plan.kind == "special_certs":
        return _person_special_certs(criterion, inventory)
    if plan.kind == "title_tier":
        return _person_title_score(criterion, inventory)
    if plan.kind == "equipment_certs":
        return _person_equipment_score(criterion, inventory)
    if plan.kind == "extra_resident_commitment":
        return _extra_resident_commitment_score(criterion, inventory)
    if plan.kind == "value_items":
        return _value_items_score(criterion, inventory)
    if plan.kind == "response_commitment":
        return _response_commitment_score(criterion, inventory)
    if plan.kind == "person_certs":
        return _person_cert_score(criterion, inventory, plan.params)
    if plan.kind == "person_cloud_tier":
        return _person_cloud_score(criterion, inventory, plan.params)
    if plan.kind == "resident_person_tier":
        return _resident_person_score(criterion, inventory)
    if plan.kind == "cert_count_tier":
        return _cert_count_tier_score(criterion, inventory)
    if plan.kind == "cert_level_sum":
        return _cert_level_sum_score(criterion, inventory)
    if plan.kind == "cert_level_tier":
        return _cert_level_tier_score(criterion, inventory)
    if plan.kind == "attribute_tier":
        return _generic_engine_score(criterion, inventory, plan.params)
    if plan.kind == "engine":
        return _generic_engine_score(criterion, inventory, plan.params)
    return None
