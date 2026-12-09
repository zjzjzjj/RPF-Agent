"""资格/符合性检查原语与三态判定：纯代码，绝不自动否决。

三态语义：
- pass              → 通过
- recommend_reject  → **建议**否决 + 依据（必须人工确认才生效）
- need_human        → 无法自动判定（human_only / 事实缺失），进入复核队列
- conflict_flagged  → 冲突（大小写金额不一致、分项合计≠总价、声称与证书不符），不选边

「机器看不见」≠「不符合」（2026-10-14 浙江中烟项目实证）：证照/凭证/承诺书多为
扫描件，OCR 文本通道看不见或看不见全，一律不得据此直接否决——document_present
未定位到时返回 unknown + need_human（人工核查原件 / auto 模式交 LLM 带上下文裁决）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from app import config
from app.engine.facts import BidFacts
from app.engine.models import PrimitiveResult
from app.parsing.normalize import normalize_no_ws

# 材料名按标点拆词组：「营业执照、法人证书或其他组织登记证明文件的复印件」
# → [营业执照, 法人证书, 其他组织登记证明文件, 复印件]。招标文件该句是「或」列举，
# 任一词组在投标文本/章节标题中命中即视为已提供。过滤 <3 字碎片。
_PHRASE_SPLIT = re.compile(r"[、，,；;（）()：:\s]+")


def _document_phrases(name: str) -> list[str]:
    return [p for p in (s.strip() for s in _PHRASE_SPLIT.split(name or "")) if len(p) >= 3]


def _phrase_hit(phrases: list[str], facts: BidFacts) -> str | None:
    """任一词组（归一化后）命中正文或章节标题 → 返回命中的词组。"""
    text_n = normalize_no_ws(facts.text)
    titles_n = [normalize_no_ws(d) for d in facts.documents]
    for p in phrases:
        p_n = normalize_no_ws(p)
        if not p_n:
            continue
        if p_n in text_n or any(p_n in t for t in titles_n if t):
            return p
    return None


# 否定/禁止标记：承诺类声明的语义核心是「内容词 + 否定语境」
_RE_NEG_MARK = re.compile(r"(?:不|无|禁|杜绝|严禁|禁止|不允许|不得|不再)")
# 声明短语里的非实词前缀（「不得转包」→「转包」）
_RE_MODAL_PREFIX = re.compile(
    r"^(?:不得不|不得|不能|不应|不允许|严禁|禁止|杜绝|进行|违法|违规|发生|出现|不|未|无)+"
)


def _commitment_hit(phrase: str, text: str) -> str | None:
    """承诺/禁止类声明的语义检索（contains_phrase 匹配核）。

    精确子串对措辞变体毫无鲁棒性：「不转包、不分包」检索不到「不进行转包」
    「不得转包或违法分包」——2026-10-26 run 54 实证 c13 7/7 全员误否决。
    语义：① 归一化全串命中（快路径）；② 短语按顿号/逗号拆内容词（剥否定/情态
    前缀），内容词在正文出现且**前 8 字内有否定标记**→ 声明成立（"存在转包行为"
    这类肯定语境不算）。多段短语任一段成立即命中（声明条款通常一句涵盖）。
    """
    if not phrase:
        return None
    text_n = normalize_no_ws(text or "")
    if not text_n:
        return None
    phrase_n = normalize_no_ws(phrase)
    if phrase_n and phrase_n in text_n:
        return phrase
    for part in re.split(r"[、，,；;和及与或/]", phrase):
        core = _RE_MODAL_PREFIX.sub("", normalize_no_ws(part))
        core = re.sub(r"(?:行为|现象|情况|的承诺|承诺)$", "", core)
        if len(core) < 2:
            continue
        for m in re.finditer(re.escape(core), text_n):
            window = text_n[max(0, m.start() - 8): m.start()]
            if _RE_NEG_MARK.search(window):
                return f"{core}（否定语境）"
    return None


def run_check(
    check_type: str, params: dict, facts: BidFacts, *, criterion: dict | None = None
) -> PrimitiveResult:
    """单一检查原语。params 来自规则包的 criterion_checks。

    criterion（R45-B）：完整条款 dict，math_relation 据其原文推断检查范围
    （见 price_limit.infer_math_scope）；None 时退化为只按 params 推断。
    """
    if check_type == "human_only":
        return PrimitiveResult("unknown", "该项需人工判定（如密封、签字、盖章）", need_human=True)

    if check_type == "document_present":
        name = str(params.get("document") or "")
        phrases = _document_phrases(name)
        if "保证金" in name:
            if facts.has_guarantee:
                return PrimitiveResult("pass", "已找到投标保证金缴纳凭证")
            hit = _phrase_hit(phrases, facts)
            if hit:
                return PrimitiveResult(
                    "pass", f"已找到投标保证金相关内容（依据「{hit}」；缴纳凭证请人工复核原件）")
            return PrimitiveResult(
                "unknown",
                "未在投标文本中定位到投标保证金缴纳凭证（可能为扫描件或 OCR 未识别），须人工核查原件",
                need_human=True,
            )
        if "分项报价表" in name:
            text = facts.text or ""
            hits = list(re.finditer(r"投标分项报价表|分项报价表", text))
            content_hits = []
            for hit in hits:
                segment = text[hit.end(): hit.end() + 2500]
                if re.search(r"合计|总计|投标总价|单价|数量|金额", segment):
                    content_hits.append(hit)
            if content_hits:
                return PrimitiveResult("pass", "已定位到分项报价表内容")
            if text.strip():
                return PrimitiveResult(
                    "fail",
                    "未定位到分项报价表内容（仅见要求/目录或无表格数据）",
                )
            return PrimitiveResult(
                "unknown",
                "分项报价表文本不可读，须人工核查原页",
                need_human=True,
            )
        if "投标函" in name or "授权" in name:
            # 按正文判断（章节标题在正文里）；文件名不含章节名，不能拿文件名当依据
            if "投标函" in facts.text:
                return PrimitiveResult("pass", "已找到投标函及授权委托书内容")
            return PrimitiveResult(
                "unknown",
                "未在投标文本中定位到投标函及授权委托书（可能为扫描件或 OCR 未识别），须人工核查原件",
                need_human=True,
            )
        if "资质" in name:
            if facts.has_qualification_cert:
                return PrimitiveResult("pass", "已找到资质证书信息")
            hit = _phrase_hit(phrases, facts)
            if hit:
                return PrimitiveResult(
                    "pass", f"已找到资质证书相关内容（依据「{hit}」）")
            return PrimitiveResult(
                "unknown",
                "未在投标文本中定位到资质证书（可能为扫描件或 OCR 未识别），须人工核查原件",
                need_human=True,
            )
        # 兜底：材料名拆词组，任一命中正文/章节标题即 pass
        hit = _phrase_hit(phrases, facts)
        if hit:
            return PrimitiveResult("pass", f"已找到「{name}」相关内容（依据「{hit}」）")
        return PrimitiveResult(
            "unknown",
            f"未在投标文本中定位到「{name}」（可能为扫描件或 OCR 未识别），须人工核查原件",
            need_human=True,
        )

    if check_type == "value_in_range":
        field = params.get("field") or ""
        if field == "registered_capital":
            value = facts.registered_capital
            if value is None:
                return PrimitiveResult("unknown", "未提取到注册资本（需人工核查营业执照）", need_human=True)
            minimum = Decimal(str(params.get("min") or 0))
            if value >= minimum:
                return PrimitiveResult(
                    "pass", f"注册资本 {_money(value)} ≥ 要求 {_money(minimum)}")
            return PrimitiveResult(
                "fail",
                f"注册资本 {_money(value)} 低于要求 {_money(minimum)}",
            )
        return PrimitiveResult("unknown", f"未知数值字段：{field}", need_human=True)

    if check_type == "count_at_least":
        field = params.get("field") or ""
        minimum = int(params.get("min_count") or 0)
        min_amount = Decimal(str(params.get("min_amount_yuan") or 0))
        if minimum <= 0:
            # 门槛缺失 = 不知道要数够几个，不能按 0 个当作"永远满足"。
            # 与 document_present 同一哲学：机器看不见 ≠ 满足，转人工/LLM 裁决。
            return PrimitiveResult(
                "unknown",
                "未提供数量门槛（params.min_count 缺失，需人工核查原文要求）",
                need_human=True,
            )
        if field == "performance":
            qualified = [a for a in facts.performance_amounts if a.is_finite() and a >= min_amount]
            if len(facts.performance_amounts) == 0:
                return PrimitiveResult("unknown", "未提取到业绩清单（需人工核查）", need_human=True)
            if len(qualified) >= minimum:
                return PrimitiveResult(
                    "pass",
                    f"满足金额要求的业绩 {len(qualified)} 个 ≥ 要求 {minimum} 个",
                )
            return PrimitiveResult(
                "fail", f"满足金额要求的业绩 {len(qualified)} 个 < 要求 {minimum} 个"
            )
        if field == "certificates":
            count = len(facts.certificates)
            if count >= minimum:
                return PrimitiveResult("pass", f"证书 {count} 项 ≥ 要求 {minimum} 项")
            return PrimitiveResult("fail", f"证书 {count} 项 < 要求 {minimum} 项")
        return PrimitiveResult("unknown", f"未知计数字段：{field}", need_human=True)

    if check_type == "date_valid":
        # 确定性日期核查（2026-10-27 无效标识别）：params {document, not_before?,
        # not_after?}——定位文件段落中的落款/签署日期与有效期窗口比对。
        # 找不到日期/文件 → unknown（不可判定）；日期在窗口外 → fail（文本事实，
        # 逐字可核验，如授权书落款晚于投标截止）。
        doc_name = str(params.get("document") or "")
        text = facts.text or ""
        window = text
        if doc_name:
            positions = [m.start() for m in re.finditer(re.escape(doc_name), text)]
            if "授权委托书" in doc_name:
                core_positions = []
                for pos in positions:
                    sample = text[pos:pos + 2200]
                    if re.search(r"现授权(?:委托)?[^。；\n]{0,40}为(?:我单位)?代理人|授权委托[^。；\n]{0,30}代理人|授权[^。；\n]{0,30}为(?:我单位)?代理人", sample):
                        core_positions.append(pos)
                if positions and not core_positions:
                    sample_all = " ".join(text[pos:pos + 2200] for pos in positions)
                    if re.search(r"复印件[^。；\n]{0,12}无日期|无日期|无落款日期|未载[^。；\n]{0,8}(?:落款)?日期", sample_all):
                        return PrimitiveResult(
                            "unknown", "授权委托书复印件未载可核对落款日期", need_human=True)
                    return PrimitiveResult(
                        "fail",
                        "未见有效授权委托书正文/授权代理关系及落款，仅有索引或附件说明",
                    )
                if core_positions:
                    positions = core_positions
            if positions:
                def _auth_context_score(pos: int) -> int:
                    sample = text[max(0, pos - 250): min(len(text), pos + 1800)]
                    score = 0
                    score += 3 * len(re.findall(r"法定代表人授权书|授权委托人|代理人|授权范围", sample))
                    score += 2 * len(re.findall(r"身份证复印件|签字或盖章|盖章", sample))
                    if re.search(r"\.{8,}|第\s*\d+\s*页到|目录", sample):
                        score -= 4
                    return score
                pos = max(positions, key=_auth_context_score)
                window = text[pos: pos + 2000]
            else:
                hit = _phrase_hit(_document_phrases(doc_name), facts)
                if hit is None:
                    return PrimitiveResult(
                        "unknown", f"未定位到「{doc_name}」（可能为扫描件），无法核查日期",
                        need_human=True)
        from datetime import date as _date

        dates = []
        labeled_dates = []
        for m in re.finditer(
                r"(?:落款日期|签署日期|出具日期|签发日期)\s*[:：]?\s*"
                r"(20\d{2})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})", window):
            try:
                labeled_dates.append(_date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
            except ValueError:
                continue
        if labeled_dates:
            dates.extend(labeled_dates)
        else:
            for m in re.finditer(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})", window):
                prefix = window[max(0, m.start() - 12):m.start()]
                if re.search(r"有效期|合同期限|服务期|项目时间", prefix):
                    continue
                try:
                    dates.append(_date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
                except ValueError:
                    continue
        if not dates:
            return PrimitiveResult(
                "unknown", f"「{doc_name or '文件'}」中未识别到日期（需人工核查落款）",
                need_human=True)
        signed = min(dates) if params.get("use_earliest") else max(dates)

        def _parse_bound(v):  # noqa: ANN001
            try:
                y, mo, d = str(v).split("-")
                return _date(int(y), int(mo), int(d))
            except Exception:  # noqa: BLE001
                return None

        lo = _parse_bound(params.get("not_before"))
        hi = _parse_bound(params.get("not_after"))
        if hi is not None and signed > hi:
            return PrimitiveResult(
                "fail", f"「{doc_name or '文件'}」落款日期 {signed.isoformat()} 晚于截止 {hi.isoformat()}")
        if lo is not None and signed < lo:
            return PrimitiveResult(
                "fail", f"「{doc_name or '文件'}」落款日期 {signed.isoformat()} 早于起始 {lo.isoformat()}")
        return PrimitiveResult(
            "pass", f"「{doc_name or '文件'}」落款日期 {signed.isoformat()} 在有效窗口内")

    if check_type == "contains_phrase":
        phrase = str(params.get("phrase") or "")
        if not phrase:
            return PrimitiveResult("unknown", "未提供检索短语（检查定义缺失）", need_human=True)
        hit = _commitment_hit(phrase, facts.text)
        if hit:
            return PrimitiveResult("pass", f"已找到声明「{hit}」")
        # 检索未命中**不能**证明声明不存在：措辞变体、OCR 断行、扫描件都会漏检。
        # 硬 fail→recommend_reject 是误否决的制造机（2026-10-26 run 54 实证：
        # c13「不得转包」7/7 全员误否决）。未命中一律转人工/auto 模式 LLM 语义裁决。
        return PrimitiveResult(
            "unknown",
            f"未检索到声明「{phrase}」（措辞变体/扫描件可能导致漏检，不作为否决依据）",
            need_human=True,
        )

    if check_type == "math_relation":
        return _check_math(params, facts, criterion)

    # 存量冻结包里可能残留已下线的 check_type（如 collusion_check）——
    # fallthrough 走 unknown+need_human 优雅降级，不崩、不误判。
    return PrimitiveResult("unknown", f"未知检查类型：{check_type}", need_human=True)


def _check_math(
    params: dict, facts: BidFacts, criterion: dict | None = None
) -> PrimitiveResult:
    """报价相关算术检查（R45-B 范围过滤版）。

    按条款原文范围（price_limit.infer_math_scope）选择检查项：
    - scope={"limit"}：只比限价——分项合计/大小写冲突不得挂到"不得超过
      最高限价"条款下（测试2/6 误否决的归因根因）；
    - scope={"arith"}：只比大小写/分项合计（0.01 财务舍入容差）；
    - scope 空：unknown（保守，交 LLM/quick 裁决，不硬查）；
    - 范围内检查因缺输入没跑 → skipped：pass+need_human 如实文案，
      **不虚称"未超限价"**（旧版限价缺失直接 pass+该文案的漏洞）。
    冲突（fail）仍带 need_human：旧路径 verdict_for→conflict_flagged、
    轻量路径 concern→fail 建议否决，语义均不变。
    BID_EVAL_MATH_SCOPE_FILTER=0 回退旧无条件三查。
    """
    from app.engine.price_limit import infer_math_scope

    scope = infer_math_scope(criterion, params)
    if not scope:
        if not config.math_scope_filter_enabled():
            return _check_math_legacy(params, facts)
        return PrimitiveResult(
            "unknown", "无法从条款原文确定该算术条款的检查范围", need_human=True
        )
    if not config.math_scope_filter_enabled():
        # 开关关闭：范围推断让位于旧行为（无条件三查），但保留 limit 键解析归一
        return _check_math_legacy(params, facts)

    problems: list[str] = []
    skipped: list[str] = []
    executed: list[str] = []

    if "limit" in scope:
        from app.engine.price_limit import compare_bid_to_limit

        blob = ""
        if criterion:
            blob = "\n".join(
                str(criterion.get(k) or "") for k in ("name", "description", "source_quote")
            )
        cmp = compare_bid_to_limit(
            facts.bid_price, facts.bid_price_includes_tax,
            facts.bid_price_tax_rate, params, blob,
        )
        if cmp.state == "no_bid":
            return PrimitiveResult("unknown", "未提取到投标报价", need_human=True)
        if cmp.state == "exceeded":
            problems.append(cmp.message)
        elif cmp.state == "within":
            executed.append(cmp.message)
        else:
            skipped.append(cmp.message)

    if "arith" in scope:
        if facts.bid_price is None:
            return PrimitiveResult("unknown", "未提取到投标报价", need_human=True)
        if facts.bid_price_upper_value is None:
            skipped.append("未提取到大写金额，未比对大小写")
        elif abs(facts.bid_price - facts.bid_price_upper_value) > Decimal("0.01"):
            problems.append(
                f"大写金额（{facts.bid_price_upper}＝{_money(facts.bid_price_upper_value)}）"
                f"与小写金额（{_money(facts.bid_price)}）不一致"
            )
        else:
            executed.append("大小写金额一致")
        if facts.price_items_total is None:
            skipped.append("未提取到分项合计，未比对分项与总价")
        elif abs(facts.bid_price - facts.price_items_total) > Decimal("0.01"):
            problems.append(
                f"分项报价合计（{_money(facts.price_items_total)}）"
                f"与投标总价（{_money(facts.bid_price)}）不一致"
            )
        else:
            executed.append("分项合计与投标总价一致")

    if problems:
        return PrimitiveResult("fail", "；".join(problems), need_human=True)  # 冲突交人工
    if skipped:
        # pass+need_human：已比对项通过 + 未执行项如实注记（light 映射
        # needs_human_check，不进 pending → quick 缓存键稳定）
        return PrimitiveResult("pass", "；".join(executed + skipped), need_human=True)
    if not executed:
        return PrimitiveResult("unknown", "算术检查未能执行", need_human=True)
    return PrimitiveResult("pass", "；".join(executed))


def _check_math_legacy(params: dict, facts: BidFacts) -> PrimitiveResult:
    """旧无条件三查（限价/大小写/分项合计全跑），仅 BID_EVAL_MATH_SCOPE_FILTER=0 回退。"""
    problems: list[str] = []
    from app.engine.price_limit import resolve_limit_keys

    total, yearly, _incl, _rate, _kind = resolve_limit_keys(params)
    max_price = total or (sum(yearly) if yearly else None)
    if max_price is not None and facts.bid_price is not None:
        if facts.bid_price > max_price:
            problems.append(
                f"投标报价 {_money(facts.bid_price)} 超过最高限价 {_money(max_price)}"
            )
    if facts.bid_price is not None and facts.bid_price_upper_value is not None:
        if facts.bid_price != facts.bid_price_upper_value:
            problems.append(
                f"大写金额（{facts.bid_price_upper}＝{_money(facts.bid_price_upper_value)}）"
                f"与小写金额（{_money(facts.bid_price)}）不一致"
            )
    if facts.bid_price is not None and facts.price_items_total is not None:
        if facts.bid_price != facts.price_items_total:
            problems.append(
                f"分项报价合计（{_money(facts.price_items_total)}）"
                f"与投标总价（{_money(facts.bid_price)}）不一致"
            )
    if problems:
        return PrimitiveResult("fail", "；".join(problems), need_human=True)  # 冲突交人工
    if facts.bid_price is None:
        return PrimitiveResult("unknown", "未提取到投标报价", need_human=True)
    if max_price is None:
        return PrimitiveResult(
            "pass", "报价算术关系一致（未提供限价参数，未作限价比对）", need_human=True
        )
    return PrimitiveResult("pass", "报价算术关系一致且未超限价")


def _money(value: Decimal) -> str:
    from app.engine.price_limit import fmt_yuan

    return fmt_yuan(value)


# ---------------------------------------------------------------------------
# 判定映射
# ---------------------------------------------------------------------------
def verdict_for(
    criterion_code: str,
    criterion_name: str,
    result: PrimitiveResult,
    on_fail: str = "recommend_reject",
) -> str:
    """PrimitiveResult → 三态。绝不产生"rejected"——否决必须人工确认。"""
    if result.status == "pass":
        return "pass"
    if result.status == "fail":
        if result.need_human:
            return "conflict_flagged"  # 算术/一致性冲突 → 人工裁决
        return "recommend_reject" if on_fail == "recommend_reject" else "need_human"
    return "need_human"


# ---------------------------------------------------------------------------
# 计数类评分（商务分）：确定性
# ---------------------------------------------------------------------------
@dataclass
class CountResult:
    """计数类评分结果。

    ``unresolved`` 是**机器可读**的"算不出来"原因，供下游（报告疑问清单）直接判读：
    靠匹配 detail 里的中文措辞会让两处代码静默漂移——该耦合已经断过一次
    （score_count 说"满足金额要求的业绩 0 个"，而下游在找"未提取到业绩清单"）。
    """

    score: Decimal
    detail: str
    conflict: bool
    # None=正常算出 | "field_missing"=未给出计数口径 | "no_facts"=未抽取到事实
    unresolved: str | None = None
    # 零分理由（W1-C；2026-12-01 宽口径换词表）：score=0 时必须给理由，
    # 0 分不得伪装成确定性评审结论。取值：
    # - "no_evidence"          未见相关材料与描述（终态 0，R4 允许的唯一 0）
    # - "type_gate"            类型门槛剔空（明确非同类，规则结论）
    # - "date_gate"            时间窗剔空（明确窗外，规则结论）
    # - "rule_zero"            档位不命中/规则未给分值（计数有依据的 0）
    # - "technical_no_evidence" 管线故障（LLM 批失败/引文定位失败）且无描述
    # 退役：material_unverified / cases_unverified / gate_named_missing
    #（挂起/待人工语义已随 R4 移除，一切格子出终态）。
    zero_reason: str | None = None
    # 已退役（宽口径不再剔除案例，双分值无意义）：保留字段防 dataclass 破裂，
    # 恒为 None；score 即结论。
    score_verified_only: Decimal | None = None
    # 审计计数：计入案例中材料有缺口（partial_material/description_only）的个数。
    # 只驱动「材料完整度/描述兜底清单」展示，不再驱动 need_human/暂定。
    unverified_counted: int = 0


def _unverified_reason_of(case: dict, required_keys) -> str:
    """案例材料 None 的三因归一（audit 用）：unreadable / scan_unverified / unlinked。

    classify_materials 的 reasons（CaseBlock.reasons）记录每个材料键的来源原因，
    取 required_flags 对应键中最严重者；信息缺失回退 unlinked（最保守）。
    """
    reasons = case.get("material_reasons") or {}
    seen: list[str] = []
    for k in required_keys:
        if case.get(k) is None:
            r = str(reasons.get(k) or "")
            if r and r not in seen:
                seen.append(r)
    if not seen:
        # LLM 路径案例无 material_reasons：引文定位失败型已标 unverified
        v = str(case.get("unverified") or "")
        return v if v in ("unreadable", "scan_unverified", "unlinked") else "unlinked"
    # 优先级：unreadable（页面不可读）> scan_unverified（扫描无特征）> unlinked
    for pref in ("unreadable", "scan_unverified", "unlinked"):
        if pref in seen:
            return pref
    return seen[0]


def _infer_count_field(criterion: dict) -> str | None:
    """field 缺失时按评分项名称推断"数什么"。

    抽取契约长期没有 field 字段（提示词也没写），真实模型路径下 count 项因此恒 0 分。

    推断必须保守，只认**明确属于投标人主体**的两类，且只看名称（描述里常出现
    "验收证书""认证"等无关词，用它判断会把业绩项误判成证书项）：
    - 名称须同时含主体词（投标人/公司/企业）与口径词（业绩/案例 → performance，
      认证/资质/证书 → certificates）
    - 人员级（项目负责人、工程师、团队…）一律不推断：facts 模型里没有个人业绩桶，
      猜错会产出静默错误的数字，比可见的 0 分更危险。
    """
    name = str(criterion.get("name") or "")
    if any(k in name for k in ("项目负责人", "工程师", "人员", "团队", "项目经理", "拟派")):
        return None  # 人员级：不猜
    if not any(k in name for k in ("投标人", "公司", "企业", "供应商")):
        return None  # 主体不明确：不猜
    # 业绩优先于证书：业绩项的名称里也可能出现"证书"（如"业绩证明材料"），
    # 先判业绩可避免把业绩误算成证书。
    if any(k in name for k in ("业绩", "案例", "合同")):
        return "performance"
    # CMMI/CSMM 是具体证书名（cmmi 专属计数分支），优先于通用"认证"词——
    # "CMMI/CSMM 认证"落到 certificates 会给任何证书计分（2026-11-25 c45 实证）
    if any(k in name for k in ("CMMI", "CSMM", "能力成熟度")):
        return "cmmi"
    if any(k in name for k in ("认证", "资质", "证书", "体系")):
        return "certificates"
    return None


def parse_required_artifacts(source_quote: str) -> list[str]:
    """从评分因素原文提取证明材料要求清单（真实评委的第一道闸门）。

    「投标人业绩…【证明材料】（1）须提供合同复印件、发票复印件和业主证明（或验收
    材料），并加盖投标人公章；（2）不提供或提供不全的不得分」→ ["合同复印件",
    "发票复印件", "业主证明", "验收材料"]。

    无【证明材料】标记时把全文当要求段解析——`required_evidence`（合并/折叠写入）
    本身就是要求文本，不再依赖那个标记。
    """
    if not source_quote:
        return []
    m = re.search(r"【证明材料】(.+)", source_quote, re.S)
    return _parse_artifact_segment(m.group(1) if m else source_quote)


# 常见材料名词直查（覆盖固定搭配，先于通用后缀规则）
_ARTIFACT_WORDS = (
    "合同复印件", "发票复印件", "验收材料", "验收报告", "业主证明", "用户证明",
    "查询结果截图", "查询截图", "社保证明", "社保缴纳证明", "业绩证明文件",
    "证书复印件", "营业执照复印件", "中标通知书", "验收证明", "用户报告",
)
# 通用后缀：以这些词结尾的 2-12 字片段视为材料名词
_ARTIFACT_SUFFIX_RE = re.compile(r"(复印件|证明|材料|截图|报告|清单|凭证|扫描件)$")
# 混进要求段的非名词片段
_ARTIFACT_NOISE = ("不得分", "提供不全", "公章", "否则", "原件")


def _parse_artifact_segment(seg: str) -> list[str]:
    """要求文本 → 材料名词清单（去序号/动词/句式噪声）。

    旧实现调用了一个不存在的 `_parse_artifact_segment`（调用即 NameError），
    整条材料清单解析因此是死代码，`required_evidence` 只能整句当 artifacts 用。
    """
    out: list[str] = []
    text = re.sub(r"[（(]\s*\d+\s*[)）]", "", seg or "")  # （1）（2）
    for word in _ARTIFACT_WORDS:
        if word in text and word not in out:
            out.append(word)
    for part in re.split(r"[、，,；;。：:\n（）()\s]", text):
        p = part.strip()
        if not (2 <= len(p) <= 12) or not _ARTIFACT_SUFFIX_RE.search(p):
            continue
        if any(k in p for k in _ARTIFACT_NOISE):
            continue
        if p not in out:
            out.append(p)
    return out


# ---------------------------------------------------------------------------
# 认证"查询截图"证据判定（2026-10-21 重做）
# ---------------------------------------------------------------------------
# 通道 A：文本层标题行。旧实现只认整行"查询结果截图"且跳过 >300 字的页——
# 致成写"查询网址/查询截图："（所在页约 1000 字）被整页跳过，ISO 三项被清零。
#
# 2026-10-22 修复：旧正则 `查询(?:结果)?截图|查询网址` 太宽泛，"行贿犯罪记录
# 查询结果截图"也命中 → cert_section_present=True 对四家都成立 → ISO 全满分。
# 修复：保留原始正则（裸标签"查询截图"仍需匹配），但加两层过滤：
#   ① 排除非认证查询（行贿/犯罪记录/信用中国/无犯罪）
#   ② 排除证书免责声明（"可在官方网站查询"）
#   ③ 平台 URL（cx.cnca.cn）强信号，在行长度检查之前命中
_CERT_TITLE_RE = re.compile(r"查询(?:结果)?截图|查询网址|查询地址|证书查询|认证结果查询")
_CERT_DETAIL_RE = re.compile(r"当前位置\s*[：:]\s*认证结果|证书详情|认证结果\s+证书详情")
_CERT_DETAIL_FIELDS = (
    "证书信息", "证书编号", "认证项目", "机构批准号", "有效期",
)
_CERT_EXCLUDE = re.compile(r"行贿|犯罪记录|信用中国|无犯罪")
_CERT_DISCLAIMER = re.compile(r"官方网站上?查询|可查询")
_CERT_PLATFORM_URL = re.compile(r"cx\.cnca\.cn|cnca\.cn")
# 通道 B：OCR 正文的**平台专有**指纹。"证书编号"这类词证书扫描件也有，不能单独用。
_CERT_STRONG_FINGERPRINTS = ("认证认可信息公共服务平台", "认证行政监管", "证书查询结果")
_CERT_WEAK_FINGERPRINTS = (
    "国家市场监督管理总局", "国家市场监管总局", "认证结果", "公共服务平台", "证书状态",
)


@dataclass
class CertSectionDetection:
    """认证"查询截图"节三态检测（2026-11-18 确定性事实源接入）。

    state: True=命中；False=文本层可读确认未见；None=存在不可读/空文本页（盲态，
    机器看不见≠不存在，不猜）。hits 带命中页锚（供事实供给层合成原页证据）。
    """
    state: bool | None
    basis: str
    hits: list[dict] = field(default_factory=list)


def _cert_line_basis(s: str) -> str | None:
    """单行命中判定 → 依据前缀（None=不命中）。行过滤口径与历史逐条一致。"""
    if not s or s.count("....") >= 2:
        return None
    # 平台 URL 强信号（在行长度检查之前——URL 行可能很长）。
    # 但要求文本也含 cx.cnca.cn（"查询结果截图并加盖公章，未按要求提供不得分"），
    # 需排除要求特征词，只匹配投标人自己的标签/标题行。
    if _CERT_PLATFORM_URL.search(s) and not any(
        k in s for k in ("不得分", "加盖公章", "未按要求", "须提供", "应提供")
    ):
        return f"平台 URL：{s[:40]}"
    if len(s) > 60:
        return None
    # 要求复述行（招标文件索引表常整页复述"须提供…截图，未提供不得分"）
    # 不算投标人提供了截图：同时出现"须/应/需"与"提供/不得分"即视为要求句。
    if any(k in s for k in ("须", "应", "需", "加盖公章", "未按要求")) and (
        "提供" in s or "不得分" in s or "公章" in s or "要求" in s
    ):
        return None
    # 纯要求句（无"须/应/需"但含"不得分"——如"…并加盖公章，未按要求提供不得分"）
    if "不得分" in s or "加盖公章" in s:
        return None
    # 证书上的免责声明（"可在官方网站查询"）不是截图证据
    if _CERT_DISCLAIMER.search(s):
        return None
    # 排除非认证查询截图（行贿犯罪记录/信用中国等——这些是其他资质要求）
    if _CERT_EXCLUDE.search(s):
        return None
    if _CERT_TITLE_RE.search(s):
        return f"文本标题：{s[:40]}"
    return None


def _cert_detail_basis(text: str) -> str | None:
    """认证详情页专用信号，避免把普通证书或要求句当查询截图。"""
    normalized = re.sub(r"\s+", "", text or "")
    if not _CERT_DETAIL_RE.search(normalized):
        return None
    fields = [field for field in _CERT_DETAIL_FIELDS if field in normalized]
    if len(fields) < 2:
        return None
    if re.search(r"须提供|应提供|需提供|未按要求提供|不得分", normalized):
        return None
    return f"认证详情页：{'、'.join(fields[:4])}"


def _anchor_window(text: str, pos: int, width: int = 60) -> dict:
    """命中位置 → 页文本逐字窗口（quote 供原页证据合成；宿主侧再逐字复核）。"""
    t = text or ""
    start = max(0, pos - width // 3)
    end = min(len(t), pos + width)
    return {"quote": t[start:end].strip()}


def detect_cert_section(
    pages: list[dict], locator_windows: list[tuple[int, int]] | None = None,
) -> CertSectionDetection:
    """认证"查询截图"证据双通道三态判定（带命中页锚）。

    pages 是 [{document_id, page_no, source, text, ...}]。通道 A 对全部页文本层
    生效；通道 B 只对 OCR 页生效（防证书扫描件"证书编号"误触发）。
    实证校准（浙江中烟 4 家）：龙即/致成文本标题→真；诚道 OCR 平台指纹→真；
    先数只有证书扫描件（OCR 可读、无截图信号）→假（真实评审按"无截图"计 1 分）。
    盲态（None）仅当**无命中且存在零文本页**（纯图无 OCR 结果——截图可能在上面）。
    """
    hits: list[dict] = []
    for p in pages or []:
        text = p.get("text") or ""
        detail_basis = _cert_detail_basis(text)
        if detail_basis:
            positions = [text.find(field) for field in _CERT_DETAIL_FIELDS if text.find(field) >= 0]
            pos = min(positions) if positions else 0
            win = _anchor_window(text, pos)
            hits.append({"document_id": p.get("document_id"), "page_no": p.get("page_no"),
                         "quote": win["quote"], "basis": detail_basis, "source": p.get("source")})
            continue
        for line in text.split("\n"):
            s = line.strip()
            basis = _cert_line_basis(s)
            if basis is None:
                continue
            pos = text.find(s) if s else -1
            win = _anchor_window(text, pos if pos >= 0 else 0)
            hits.append({"document_id": p.get("document_id"), "page_no": p.get("page_no"),
                         "quote": win["quote"], "basis": basis, "source": p.get("source")})
            break  # 每页取首个命中即可
    if not hits:
        for p in pages or []:
            if p.get("source") not in ("ocr", "ocr_img"):
                continue
            t = p.get("text") or ""
            for fp in _CERT_STRONG_FINGERPRINTS:
                if fp in t:
                    pos = t.find(fp)
                    win = _anchor_window(t, pos)
                    hits.append({"document_id": p.get("document_id"), "page_no": p.get("page_no"),
                                 "quote": win["quote"],
                                 "basis": f"OCR 正文命中平台指纹：{fp}", "source": p.get("source")})
                    break
            else:
                weak = [k for k in _CERT_WEAK_FINGERPRINTS if k in t]
                if len(weak) >= 2:
                    pos = t.find(weak[0])
                    win = _anchor_window(t, pos)
                    hits.append({"document_id": p.get("document_id"), "page_no": p.get("page_no"),
                                 "quote": win["quote"],
                                 "basis": f"OCR 正文命中平台特征：{'、'.join(weak)}",
                                 "source": p.get("source")})
            if hits:
                break
    if hits:
        return CertSectionDetection(state=True, basis=hits[0]["basis"], hits=hits)
    # PR3（2026-11-24）：目录/索引列示"查询截图"窗口 = 节存在的第三信号
    # （与标题/平台指纹双通道并列）——TOC 声明截图节存在而文本层看不见时，
    # 依"不允许漏评分"口径按存在计，不盲态也不判缺。
    if locator_windows:
        _lo, _hi = locator_windows[0]
        return CertSectionDetection(
            state=True,
            basis=f"目录/索引列示'查询截图'窗口 p{_lo}-{_hi}（存在性信号，内容未核验）")
    # 无命中：存在零文本/低文本高图页 → 盲态不猜。run155 咏数实证：截图页
    # 是扫描图但带 OCR 噪声文本 → 旧口径（只认完全空文本）判"确认无"→ 清零
    # ISO——机器看不见 ≠ 不存在（2026-11-24）。
    def _blind_page(p):  # noqa: ANN001
        t = (p.get("text") or "").strip()
        if not t and not p.get("known_blank"):
            return True
        return len(t) < 300 and (
            float(p.get("embedded_image_ratio") or 0.0) >= 0.10
            or p.get("source") in ("ocr", "ocr_img")
        )

    blind = any(_blind_page(p) for p in (pages or []))
    if blind:
        return CertSectionDetection(state=None, basis="存在不可读页，截图节不可确认（盲态）")
    return CertSectionDetection(state=False, basis="未见查询截图标题或认证平台指纹")


def cert_evidence_present(pages: list[tuple[str, str]]) -> tuple[bool, str]:
    """兼容包装（历史 2 元组契约）：[(source, 页文本)] → (是否存在, 命中依据)。

    三态映射：True→True；None/False→False（历史调用点只消费布尔，盲态语义
    由 detect_cert_section 供给层使用）。
    """
    dicts = [{"document_id": 0, "page_no": i + 1, "source": src, "text": text}
             for i, (src, text) in enumerate(pages or [])]
    det = detect_cert_section(dicts)
    return (det.state is True), det.basis



# 证书 backing 三态（2026-11-02 P0-5）：count_tier/attribute_tier 的证据闸门。
# True=计数证书有可读复印件/截图页背书；None=候选页不可读/截图页 OCR 只剩标题
# （c38 实证：p39 只有标题、证书是扫描图）——**计入并标疑问**（防"截图文本层
# 看不见→误杀"，历史实证）；False=可读文本确认无背书页。
# 2026-11-03 R3-4（run78 云平台证书 5/5 全计满实证）：section 级一票让全部证书
# 共享同一判定 → 升级逐本定位 find_cert_copy_pages；section 信号只作先验。

# 复印件页特征（证书名/编号之外的背书指纹）
_RE_CERT_COPY_FP = re.compile(r"复印件|证书编号|发证|有效期|认证日期|颁证")
# P2-2-A/B 共用：证书标题行（「2.7.4 XXX资质证书」小节标题/短证书行，分隔符
# 可省、行尾证书族后缀、容忍收尾标点）——标题式认证页的形态判据。
RE_CERT_HEAD_LINE = re.compile(
    r"^(?:\s*\d+(?:\.\d+)*\s*[、.．]?\s+)?"
    r"([^\n。；]{2,60}?(?:认证证?[书]?|资质证?[书]?|证书))\s*[；;]?\s*$")


def _cert_match_patterns(cert_name: str) -> list:
    """证书名 → 容错匹配模式组（2026-11-24 ISO20000 实证：归一化尾 6 字
    "O20000" 对页文本"ISO/IEC 20000-1:2018"零命中 → 复印件页绑不上）。

    ① 数字核容错（ISO/IEC 20000-1:2018、GB/T24405）② 中文别名（_CERT_ZH_MAP
    反查：信息技术服务管理体系/能力成熟度…）③ 原名去分隔符宽松匹配；
    尾 6 字匹配降级为最后兜底（调用方保留）。
    """
    out: list = []
    raw = str(cert_name or "").strip()
    norm = normalize_cert(raw)
    m = re.search(r"(ISO|GB/?T)(\d{4,5})", norm)
    if m:
        digits = m.group(2)
        if m.group(1).startswith("ISO"):
            out.append(re.compile(r"ISO\s*/?\s*(?:IEC\s*)?[-–—:]?\s*" + digits))
        else:
            out.append(re.compile(r"GB\s*/?\s*T\s*" + digits))
    for zh, key in (_CERT_ZH_MAP + _CERT_GB_MAP):
        if key == norm and zh:
            out.append(re.compile(re.escape(zh)))
    frag = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", raw)
    if len(frag) >= 6:
        out.append(re.compile(re.escape(frag)))
    return out


def find_cert_copy_pages(
    pages: list[tuple[str, str]], cert_name: str
) -> list[tuple[str, int]]:
    """按证书名搜复印件页，返回 [(kind, 页下标)]。

    kind: "copy"=材料页特征命中（复印件/证书编号/发证/OCR 源）；
    "low"=命中但页文本过少（扫描图）；"claim"=仅清单声称/标题行。
    名称取归一化尾段（≥6 字）匹配，防全名跨行/空格漂移。
    """
    from app.parsing.normalize import normalize_no_ws

    name_raw = str(cert_name or "").strip()
    if not name_raw:
        return []
    norm_name = normalize_no_ws(normalize_cert(name_raw))
    tail = norm_name[-6:] if len(norm_name) >= 6 else norm_name
    if not tail:
        return []
    pats = _cert_match_patterns(name_raw)
    out: list[tuple[str, int]] = []
    for idx, (src, text) in enumerate(pages or []):
        t = text or ""
        nt = normalize_no_ws(t)
        if not any(p.search(nt) for p in pats) and tail not in nt and norm_name not in nt:
            continue
        if len(t.strip()) < 30:
            out.append(("low", idx))
        elif _RE_CERT_COPY_FP.search(t) or src in ("ocr", "ocr_img"):
            out.append(("copy", idx))
        elif any(RE_CERT_HEAD_LINE.match(ln.strip()) for ln in t.splitlines()[:6]):
            # P2-2-B：标题式认证页（小节标题+扫描图）不是「声称行」——标题即
            # 出示，与 _certs_from_pages 标题分支同判据；落 low（backing=None），
            # 不再被「claim+全文可读→False」（德勤防线）误杀。清单声称行
            # （「证书清单表：…（声称）」）不匹配标题行正则 → 维持 claim。
            out.append(("low", idx))
        else:
            out.append(("claim", idx))
    return out


def find_cert_copy_pages_anchored(
    pages: list[dict], cert_name: str
) -> list[tuple[str, dict]]:
    """逐本证书复印件页定位（带页锚，2026-11-18 确定性事实源）。

    pages 是 [{document_id, page_no, source, text}]；返回 [(kind, anchor)]，
    anchor={document_id, page_no, quote}（命中名附近的页文本逐字窗口）。
    kind 语义同 find_cert_copy_pages（copy/low/claim）。
    """
    from app.parsing.normalize import normalize_no_ws as _nnw

    name_raw = str(cert_name or "").strip()
    if not name_raw:
        return []
    norm_name = _nnw(normalize_cert(name_raw))
    tail = norm_name[-6:] if len(norm_name) >= 6 else norm_name
    if not tail:
        return []
    pats = _cert_match_patterns(name_raw)
    out: list[tuple[str, dict]] = []
    for p in pages or []:
        t = p.get("text") or ""
        nt = _nnw(t)
        if not any(pat.search(nt) for pat in pats) and tail not in nt and norm_name not in nt:
            continue
        # 索引/评审表页里的是评分要求原文（"ISO9001…认证等，否则不得分"），
        # 不是证书复印件——不得作为证书锚（2026-12-02 测试8 c22 复核）。
        if re.search(r"详细评审索引表|评审索引|索引目录|投标文件目录|"
                     r"证明文件（如有）|见投标文件（\d+", t[:800]):
            continue
        pos = t.find(name_raw.strip())
        if pos < 0:
            # 归一化命中：退化取页首窗口（宿主合成期会再逐字复核）
            pos = 0
        quote = t[max(0, pos - 20): pos + 60].strip()
        anchor = {"document_id": p.get("document_id"), "page_no": p.get("page_no"),
                  "quote": quote}
        if len(t.strip()) < 30:
            out.append(("low", anchor))
        elif _RE_CERT_COPY_FP.search(t) or p.get("source") in ("ocr", "ocr_img"):
            out.append(("copy", anchor))
        else:
            out.append(("claim", anchor))
    return out


def classify_cert_backing(
    facts, pages: list[tuple[str, str]] | None, cert_section: tuple[bool, str] | None = None
) -> dict[str, bool | None]:
    """每本计数证书的背书三态：{归一化证书键: True/None/False}。

    逐本模式（默认，BID_EVAL_CERT_BACKING_PER_CERT=0 回退 section 级一票）：
    - 复印件页（材料特征/OCR 源）可读 → True；
    - 命中候选页但低证据（扫描图看不清）→ None；
    - 仅声称行命中、且文档有扫描/低证据页 → None（复印件可能在没进文本层的
      图里——看不见≠没有，用友防线）；
    - 仅声称行命中、全文层可读 → False（可读确认无复印件，"须提供有效证书
      复印件，未提供不得分"硬口径，德勤防线）；
    - 完全无命中（名称抽取异常）→ section 级先验兜底，不猜。
    section 级（旧口径）：cert_section_present 双通道一票通/一票否。
    """
    out: dict[str, bool | None] = {}
    certs = list(getattr(facts, "certificates", None) or [])
    if not certs:
        return out
    section_ok, section_why = cert_section if cert_section else (None, "")
    low_evidence = False
    has_scan = False
    if pages:
        for _src, t in pages:
            # 低证据页判定（与 case_evidence._low_evidence 同口径精神）：OCR 只
            # 输出极少字（截图页常见）→ 看不见≠没有
            if len((t or "").strip()) < 30:
                low_evidence = True
                has_scan = True
            if _src in ("ocr", "ocr_img"):
                has_scan = True
    per_cert = config.cert_backing_per_cert_enabled() and bool(pages)
    for name in certs:
        key = normalize_cert(str(name))
        if per_cert:
            hits = find_cert_copy_pages(pages or [], str(name))
            kinds = [k for k, _i in hits]
            if "copy" in kinds:
                out[key] = True
                continue
            if "low" in kinds:
                out[key] = None
                continue
            if "claim" in kinds and not has_scan:
                out[key] = False  # 全文可读、只有声称行 → 确认无复印件
                continue
            if "claim" in kinds:
                out[key] = None  # 扫描页可能藏复印件 → 计入+疑问
                continue
            # 零命中（名称抽取异常）→ 落 section 先验兜底，不猜
        if section_ok is True:
            out[key] = True  # 查询截图/平台指纹确认存在背书
        elif low_evidence:
            out[key] = None  # 有候选页但不可读 → 计入+疑问
        elif section_ok is False and "未见" in (section_why or ""):
            out[key] = False  # 可读文本确认无背书页
        else:
            out[key] = None  # 信息不足 → 不猜
    return out


def recover_artifacts_from_tender(
    criterion: dict, tender_pages: list[tuple[int, str]]
) -> str:
    """从招标文件原文恢复评分项的【证明材料】要求段（原文文本）。

    编译 quote 常漏掉证明材料段（LLM 只抽打分规则），而该段在招标原文中
    紧跟因素原文之后（或由相邻项共享）。用因素原文前缀（空白不敏感，长度
    阶梯回退应对表格布局插字）在招标页中定位，返回自【证明材料】起的原文段。
    找不到返回空串。

    **契约**：`tender_pages` 的页文本必须已归一化（调用方 scoring_service 用
    `normalize_no_ws` 预处理过）——本函数只归一化 quote，不归一化页文本。
    """
    from app.parsing.normalize import normalize_no_ws

    raw_quote = str(criterion.get("source_quote") or "")
    q_full = normalize_no_ws(raw_quote)
    if not q_full or not tender_pages:
        return ""
    prefixes = [q_full[:n] for n in (40, 28, 18, 12) if len(q_full) >= n]
    for _page_no, ptext in tender_pages:
        pos = -1
        for q in prefixes:
            pos = ptext.find(q)
            if pos >= 0:
                break
        if pos < 0:
            continue
        window = ptext[pos : pos + 1600]
        m = re.search(r"【证明材料】", window)
        if not m:
            continue
        seg = window[m.start() :]
        nxt = seg.find("【", 8)
        return seg[: nxt if nxt > 0 else len(seg)][:600]
    return ""


def _tier_score(tiers, n: Decimal) -> Decimal | None:
    """按 min_count 档表查 n 的分值（命中最高档）；无命中返回 None（不猜 0 档）。

    R0 客观路由的人员经验档（"2个及以上经验得1分；4个及以上得2分"）与
    score_count_tier 同语义，抽共用避免两处口径漂移。
    """
    best: Decimal | None = None
    for t in tiers or []:
        try:
            if n >= Decimal(str(t["min_count"])):
                sc = Decimal(str(t["score"]))
                if best is None or sc > best:
                    best = sc
        except Exception:  # noqa: BLE001
            continue
    return best


def _tier_shape(tiers) -> str:
    """档表形状判定（2026-11-04 run79 业绩回归实锤）：count_tier | amount_tier | mixed | none。

    「每提供一个得2分」类规则的 params 里可能带**金额档** tiers
    （min_amount_yuan/max_amount_yuan/per_item 形状）——它是按金额分段的
    每案例分值，不是"计几个得几分"的计数档。计数档查表（_tier_score 只认
    min_count）对金额档无命中 → 旧代码强制 0 分，可计 3-10 个案例照样 0
    （run79 四家「投标人业绩」4→0 回归）。
    """
    shapes: set[str] = set()
    for t in tiers or []:
        if not isinstance(t, dict):
            continue
        if "min_count" in t:
            shapes.add("count_tier")
        if "min_amount_yuan" in t or "max_amount_yuan" in t:
            shapes.add("amount_tier")
    if not shapes:
        return "none"
    return shapes.pop() if len(shapes) == 1 else "mixed"


def _cert_family_match(name: str, family: str) -> bool:
    """证书族过滤（2026-12-05）：cloud=云平台产品认证/培训证书；ITSS；ISO。"""
    text = str(name or "")
    if family == "cloud":
        return bool(re.search(
            r"云平台|阿里云|华为云|腾讯云|天翼云|移动云|ACP|ACA|ACE|HCIP|HCIE|HCIA|HCNA|HCCDP|"
            r"Apsara\s*Clouder|华为云认证|华为认证|天翼云高级开发工程师|"
            r"AWS|Azure|云计算", text, re.I))
    if family == "ITSS":
        return bool(re.search(r"ITSS|信息技术服务标准", text, re.I))
    if family == "ISO":
        return normalize_cert(text).startswith("ISO") or "体系" in text
    return True


def _managed_certificate_subset(criterion: dict, certificates: list[str]) -> list[str]:
    """Keep ISO families explicitly named by this frozen automatic rule.

    A verified certificate proves that certificate exists; it does not make an
    unrelated ISO family eligible for a rule naming a closed set of families.
    Historical evaluations retain their original interpretation.
    """
    if criterion.get("verified_facts") is None:
        return certificates
    rule = " ".join(str(criterion.get(key) or "") for key in (
        "name", "description", "source_quote", "required_evidence",
        "required_artifacts", "required_artifacts_raw",
    ))
    compact = re.sub(r"\s+", "", rule).upper()
    targets: set[str] = set()
    for match in re.finditer(
        r"ISO(?:/?IEC)?\d{4,5}(?:[、,，/](?:ISO(?:/?IEC)?)?\d{4,5})*", compact,
    ):
        targets.update("ISO" + number for number in re.findall(r"\d{4,5}", match.group()))
    for match in _RE_GB_STD.finditer(compact):
        key = normalize_cert(match.group())
        if key.startswith("ISO"):
            targets.add(key)
    for name, key in _CERT_ZH_MAP:
        if name in compact:
            targets.add(key)
    cmmi_named = "CMMI" in compact
    if not targets and not cmmi_named:
        return certificates
    generic_iso = bool(re.search(r"ISO(?:认证|体系|证书)", compact))
    restrict_iso = bool(targets) or not generic_iso
    return [cert for cert in certificates if (
        not normalize_cert(cert).startswith("ISO")
        or not restrict_iso or normalize_cert(cert) in targets
    ) and (normalize_cert(cert) != "CMMI" or cmmi_named)]


def _amount_tier_rate(tiers: list[dict], amount: Decimal) -> Decimal:
    """Exact rate for one verified case; amount bands default to [min, max)."""
    bands = []
    for tier in tiers:
        if not isinstance(tier, dict):
            raise ValueError("金额分档必须是结构化档位")
        lo = Decimal(str(tier.get("min_amount_yuan", 0)))
        hi = Decimal(str(tier["max_amount_yuan"])) if tier.get("max_amount_yuan") is not None else None
        rate = Decimal(str(tier.get("per_item")))
        boundaries = []
        for side, default in (("min", True), ("max", False)):
            values = [tier[key] for key in (
                f"{side}_inclusive", f"{side}_amount_inclusive", f"include_{side}",
            ) if key in tier]
            if any(not isinstance(value, bool) for value in values) or len(set(values)) > 1:
                raise ValueError("金额分档的边界包含条件无效")
            boundaries.append(values[0] if values else default)
        include_lo, include_hi = boundaries
        if (not lo.is_finite() or lo < 0 or not rate.is_finite() or rate < 0
                or (hi is not None and (not hi.is_finite() or hi < lo
                    or (hi == lo and not (include_lo and include_hi))))):
            raise ValueError("金额分档缺少合法边界或每项分值")
        bands.append((lo, hi, include_lo, include_hi, rate))
    if not bands:
        raise ValueError("金额分档没有完整档位")
    bands.sort(key=lambda band: band[0])
    for previous, current in zip(bands, bands[1:]):
        if (previous[1] is None or previous[1] > current[0]
                or (previous[1] == current[0] and previous[3] and current[2])):
            raise ValueError("冻结金额分档存在重叠，不能选取近似分值")
    if not amount.is_finite() or amount < 0:
        raise ValueError("案例金额必须是已核验的非负有限值")
    for lo, hi, include_lo, include_hi, rate in bands:
        lower_match = amount >= lo if include_lo else amount > lo
        upper_match = hi is None or (amount <= hi if include_hi else amount < hi)
        if lower_match and upper_match:
            return rate
    return Decimal(0)


# ---- 时间窗/类型三态闸（2026-11-24 抽共用：_score_contracts 与 score_count 共用）----

_RE_OPS_TYPE = re.compile(r"运维|维护|维保|技术服务|保障服务")
_RE_NON_OPS_TYPE = re.compile(
    r"设备维保|硬件维保|网络(?:系统)?建设|系统集成|"
    r"软件开发|系统开发|开发(?:项目|工程)"
)
_RE_DATE_START = re.compile(
    r"(?:自|从)?(20\d{2})年(\d{1,2})月(\d{1,2})日"
    r"[^。；]{0,16}(?:起|以来|以后|之后|为准|至今|至|后)")
_RE_DATE_END = re.compile(r"至(?:少)?(20\d{2})年(\d{1,2})月(\d{1,2})日")
_RE_SIGN_DATE = re.compile(
    r"(20\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})?")


def date_window_from_rule(text: str) -> tuple[str | None, str | None]:
    """从细则文本解析业绩时间窗（(start, end) ISO；解析不出→(None,None) 不启用）。

    "自2022年1月1日（合同签订时间为准）至今" → ("2022-01-01", None)；
    "2022年1月1日起签订" → 同上；"…至2024年12月31日" → 补终点。
    只认细则明示日期（不对项目答案拟合）。
    """
    text = re.sub(r"\s+", "", text or "")
    m = _RE_DATE_START.search(text)
    if not m:
        return None, None
    start = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m2 = _RE_DATE_END.search(text)
    end = (f"{int(m2.group(1)):04d}-{int(m2.group(2)):02d}-{int(m2.group(3)):02d}"
           if m2 else None)
    return start, end


def _norm_sign_date(value: str | None) -> str | None:
    """签订日期归一到 ISO（YYYY-MM→当月 1 日）；解析不出→None。"""
    if not value:
        return None
    m = _RE_SIGN_DATE.search(str(value))
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    day = int(m.group(3)) if m.group(3) else 1
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def date_gate_state(signed_date: str | None,
                    window: tuple[str | None, str | None]) -> bool | None:
    """时间窗三态闸：True=窗口内；False=明确窗外（剔除留痕，非否决）；
    None=日期缺失/解析失败/窗未启用→不判（疑问标注由调用方做）。"""
    start, end = window
    if not start and not end:
        return None
    ds = _norm_sign_date(signed_date)
    if ds is None:
        return None
    if start and ds < start:
        return False
    if end and ds > end:
        return False
    return True


def type_gate_state(type_text: str | None, rule_text: str) -> bool | None:
    """"类似运维项目"类型三态闸（2026-10-29 三态语义抽共用）。

    细则文本含"运维"类触发词才启用；True=运维词命中；False=明确非运维单一
    形态（细则点名排除的设备维保/网络建设/系统集成/软件开发）；None=无法确认
    → 保留+疑问（机器无法确认≠确认不符——run64"二维码综合管理平台项目"运维
    案例被名称正则系统性误杀的教训，7.10 实证）。
    """
    if "运维" not in (rule_text or ""):
        return None
    text = type_text or ""
    if not text.strip():
        return None
    if re.search(r"设备(?:运维|维保)|硬件维保|机房搬迁|网络建设|网络系统建设|系统集成", text):
        return False
    if _RE_OPS_TYPE.search(text):
        return True
    if _RE_NON_OPS_TYPE.search(text):
        return False
    return None


def documented_project_type_state(project_type: str | None, name: str, rule_text: str) -> bool | None:
    explicit = type_gate_state(project_type, rule_text)
    named = type_gate_state(name, rule_text)
    if (named is True and explicit is False
            and re.search(r"软件开发|系统开发|应用软件开发", project_type or "")
            and _RE_OPS_TYPE.search(name or "")):
        return True
    return explicit if explicit is not None else named


_RE_MATURITY_CERT_LEVEL = re.compile(
    r"^(?:(?:CMMI|CSMM)(?:认证)?)?(?:(?:MATURITY|评估)?(?:LEVEL|等级)|ML)?"
    r"[:：]?(?P<level>[1-9一二三四五六七八九ⅠⅡⅢⅣⅤ])级?$",
    re.I,
)
_MATURITY_ROMAN_LEVELS = {"Ⅰ": 1, "Ⅱ": 2, "Ⅲ": 3, "Ⅳ": 4, "Ⅴ": 5}
_RE_CERTIFICATE_DATE = re.compile(r"(\d{4})(?:-|/|\.|年)(\d{1,2})(?:-|/|\.|月)(\d{1,2})日?$")


def _certificate_date(value: object) -> date | None:
    match = _RE_CERTIFICATE_DATE.fullmatch(normalize_no_ws(str(value or "")))
    if match is None:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def _maturity_level(value: object) -> int | None:
    raw = normalize_no_ws(str(value or ""))
    match = _RE_MATURITY_CERT_LEVEL.fullmatch(raw)
    if match is not None:
        level = match["level"]
        return int(_MATURITY_ROMAN_LEVELS.get(level, _CN_NUM.get(level, level)))
    if not re.search(r"CMMI|CSMM|Maturity|ML", raw, re.I):
        return None
    match = re.search(r"(?:MaturityLevel|ML|Level|成熟度等级?)\s*([1-5一二三四五])", raw, re.I)
    if match is None:
        return None
    level = match.group(1)
    return int(_MATURITY_ROMAN_LEVELS.get(level, _CN_NUM.get(level, level)))


def _score_maturity_certificate(
    criterion: dict, params: dict, facts: BidFacts, per_item: Decimal, maximum: Decimal,
) -> CountResult:
    records = [
        record for record in criterion.get("certificate_details") or []
        if isinstance(record, dict) and normalize_cert(record.get("name", "")) == "CMMI"
    ]
    has_claim = any(normalize_cert(cert) == "CMMI" for cert in facts.certificates + facts.cert_claims)
    if not records and not has_claim:
        return CountResult(Decimal(0), "未检出CMMI或CSMM认证证书", False, "no_facts", "no_facts")

    minimum = _maturity_level(params.get("cert_min_level"))
    requires_current = params.get("cert_require_current") is True
    reference_date = _certificate_date(params.get("cert_reference_date"))
    unknown = []
    invalid = []
    missing_validity = []
    confirmed_missing_validity = []
    if not records:
        unknown.append("认证证书原件或复印件")
    for record in records:
        if record.get("backing") is not True:
            unknown.append("认证证书原件或复印件")
            continue
        if record.get("confirmed_invalid") is True:
            invalid.append("证书经核验不符合材料要求")
            continue
        level = _maturity_level(record.get("cert_level"))
        end = _certificate_date(record.get("valid_until"))
        start = _certificate_date(record.get("valid_from"))
        if minimum is not None and level is not None and level < minimum:
            invalid.append(f"认证等级{level}低于要求的{minimum}级")
            continue
        if requires_current and reference_date and end and end < reference_date:
            invalid.append(f"证书有效期至{end.isoformat()}，早于投标截止日")
            continue
        if requires_current and reference_date and start and start > reference_date:
            invalid.append(f"证书自{start.isoformat()}生效，晚于投标截止日")
            continue
        if minimum is not None and level is None:
            if record.get("confirmed_missing_validity") is True:
                confirmed_missing_validity.append("证书原件未载可核对认证等级")
            else:
                unknown.append("认证等级")
            continue
        if requires_current and not reference_date:
            unknown.append("招标文件中的投标截止日")
            continue
        if requires_current and not end:
            message = "证书原件未载可核对有效期且无匹配官方有效期查询"
            if record.get("confirmed_missing_validity") is True:
                confirmed_missing_validity.append(message)
            else:
                missing_validity.append(message)
            continue

        score = min(per_item, maximum) if maximum else per_item
        detail = f"核验到1项符合要求的{record['name']}认证证书"
        if level is not None:
            detail += f"，等级{level}级"
        if requires_current:
            detail += f"，截至投标截止日{reference_date.isoformat()}有效"
        return CountResult(score.quantize(Decimal("0.01")), detail, False)
    if unknown:
        detail = "仍需核验" + "、".join(dict.fromkeys(unknown))
        return CountResult(Decimal(0), detail, True, "certificate_unverified", "unreadable")
    if missing_validity:
        detail = "；".join(dict.fromkeys(missing_validity)) + "，有效期字段尚未核验"
        return CountResult(Decimal(0), detail, True, "certificate_unverified", "unreadable")
    if confirmed_missing_validity:
        detail = "；".join(dict.fromkeys(confirmed_missing_validity)) + "，按有效期内要求不计分"
        return CountResult(Decimal(0), detail, False, None, "confirmed_absent")
    return CountResult(Decimal(0), "；".join(dict.fromkeys(invalid)), False, zero_reason="insufficient_criteria")


def _dual_cert_level_score(criterion: dict, params: dict, facts: BidFacts) -> CountResult:
    """电子与智能化承包 + 音视频集成能力两族独立计分（贰级0.5、壹级1）。"""
    maximum = Decimal(str(criterion.get("max_score") or 0))
    records = [r for r in (criterion.get("certificate_details") or []) if isinstance(r, dict)]
    if not records:
        records = [
            {"name": name, "level": None, "backing": True}
            for name in (facts.certificates or [])
        ]
    scores: dict[str, Decimal] = {}
    seen_pages: set[int] = set()
    for record in records:
        name = str(record.get("name") or "")
        level = str(record.get("level") or "")
        family = None
        if "电子与智能化" in name:
            family = "电子与智能化工程专业承包"
        elif "音视频" in name and ("集成" in name or "系统" in name):
            family = "音视频集成工程能力"
        if family is None:
            continue
        if record.get("backing") is False:
            continue
        value = Decimal("1") if ("壹级" in level or "一级" in level) else Decimal("0.5") if ("贰级" in level or "二级" in level) else None
        if value is None:
            continue
        scores[family] = max(scores.get(family, Decimal(0)), value)
        seen_pages.update(int(p or 0) for p in (record.get("pages") or []))
    score = min(maximum, sum(scores.values(), Decimal(0))).quantize(Decimal("0.01"))
    detail = ("资质等级：" + "、".join(f"{k}={v}分" for k, v in scores.items())) if scores else "未检出电子与智能化/音视频集成资质证书等级"
    return CountResult(score, detail, False, zero_reason=None if score > 0 else "confirmed_absent")


def _certification_group_count(criterion: dict, certs: list[str]) -> int:
    """把质量/环境+职业健康/信息技术服务三类认证按规则的“项”合并计数。"""
    keys = {normalize_cert(str(c or "")) for c in certs}
    groups = 0
    if any(k in keys for k in ("ISO9001", "质量管理体系")):
        groups += 1
    if any(k in keys for k in ("ISO14001", "ISO45001", "环境管理体系", "职业健康安全管理体系", "GBT24001", "GBT45001")):
        groups += 1
    if any(
        "信息技术服务" in str(c or "") or normalize_cert(str(c)) in ("ITSERVICE", "ISO20000")
        for c in certs
    ):
        groups += 1
    return groups


def score_count(criterion: dict, params: dict, facts: BidFacts) -> CountResult:
    """count 类评分项。

    证书类：只计证书表内的（有复印件的）；正文声称但无证书的 → 冲突标记交人工。
    人员级（person_scope）：只用 LLM 逐案例核验结果，不退回公司级业绩桶。
    """
    tier_shape = _tier_shape(params.get("tiers"))
    if (criterion.get("verified_facts") is not None and params.get("tiers")
            and tier_shape not in ("count_tier", "amount_tier")):
        raise ValueError("冻结计数档位结构混杂或不完整，不能生成正式分数")
    managed_amount_tiers = criterion.get("verified_facts") is not None and tier_shape == "amount_tier"
    per_item = Decimal(0) if managed_amount_tiers else Decimal(str(params.get("per_item") or 0))
    max_items = int(params.get("max_items") or 0)
    max_score = Decimal(str(criterion.get("max_score") or 0))
    if params.get("field") == "dual_cert_levels":
        return _dual_cert_level_score(criterion, params, facts)
    field = params.get("field") or ""
    person_scope = str(params.get("person_scope") or "")
    inferred = ""
    unresolved: str | None = None
    zero_reason: str | None = None  # 0 分理由（见 CountResult.zero_reason）
    unverified_counted = 0  # 审计：计入案例中材料有缺口的个数（材料完整度清单）
    if person_scope:
        # 人员级项：facts.performance_amounts 是公司级业绩，按它计数会让人人封顶。
        # 强制走 verified_cases（LLM 按人核验）；无案例则 unresolved。
        field = ""
        unresolved = "field_missing"
    if not field:
        guessed = None if person_scope else _infer_count_field(criterion)
        if guessed:
            field = guessed
            inferred = ("（计数字段由冻结评分项名称解析）" if criterion.get("verified_facts") is not None
                        else "（计数字段由评分项名称推断，请核对）")
        elif not person_scope:
            unresolved = "field_missing"

    conflict = False
    _rule_all = str(criterion.get("name") or "") + "\n" + str(criterion.get("description") or "") + "\n" + str(criterion.get("source_quote") or "")
    _group_tier = bool(re.search(r"两项得\s*1\s*分.{0,20}三项得", _rule_all)) and "信息技术服务认证" in _rule_all
    if field == "certificates":
        # 声称了但证书表里没有 → 冲突（可能是引用造假）
        cert_keys = [normalize_cert(c) for c in facts.certificates]
        for claim in facts.cert_claims:
            if normalize_cert(claim) not in cert_keys:
                conflict = True
        # R3-4 证书背书三态（cert_backing 由 scoring_service 逐本定位注入，
        # 与 score_count_tier 同语义；2026-12-01 宽口径 R1）：证书清单/正文声称
        # 即「有描述」→ 计入；False（未见复印件）/None（复印件看不清/未绑上）
        # 只作材料完整度标注，不再剔除（细则「未提供不得分」按描述算已提供）。
        _backing = criterion.get("cert_backing") or {}
        _unbacked = 0
        _unverified_c = 0
        certs_for_count = _managed_certificate_subset(criterion, list(facts.certificates))
        if _backing:
            for cert in certs_for_count:
                state = _backing.get(normalize_cert(str(cert)))
                if state is False:
                    _unbacked += 1
                elif state is None:
                    _unverified_c += 1
            if _unbacked or _unverified_c:
                conflict = True  # 材料缺口 → 落材料完整度清单
                unverified_counted = _unbacked + _unverified_c
        # ISO 三体系与 CMMI 分开计数（ISO 型认证项的计分结构：
        # ISO9001/27001/20000 每项 1 分上限 3，CMMI 二级以上 1 分）。
        # 证书名必须先归一化：OCR 形态（ISO/IEC 20000-1:2018、中文证书名）与
        # 同一体系的两种写法（GB/T19001 与 质量管理体系）旧实现全部匹配不上。
        iso_set: set[str] = set()
        has_cmmi = False
        for cert in certs_for_count:
            key = normalize_cert(cert)
            if key.startswith("ISO") or key in ("GBT24001", "GBT45001"):
                iso_set.add(key)  # 任意 ISO 族（9001/14001/45001…）都计
            elif key == "CMMI":
                has_cmmi = True
        if _group_tier:
            count = _certification_group_count(criterion, [str(c) for c in certs_for_count])
            detail = f"按认证族合并计数 {count} 项（质量/环境+职业健康/信息技术服务）"
            score = (Decimal(count) * per_item).quantize(Decimal("0.01")) if per_item else Decimal(0)
            if params.get("tiers"):
                _ts = _tier_score(params.get("tiers"), Decimal(count))
                score = _ts if _ts is not None else Decimal(0)
            if max_score and score > max_score:
                score = max_score
            return CountResult(score, detail, False, zero_reason=None if score > 0 else "confirmed_absent")
    if field == "cmmi":
        if params.get("cert_min_level") is not None or params.get("cert_require_current") is True:
            return _score_maturity_certificate(criterion, params, facts, per_item, max_score)
        # CMMI 独立计分项（reconcile 生成的 field=cmmi）：「CMMI 二级以上 1 项
        # 得 N 分」，存在性计分、与 ISO 项互斥。LLM 曾把此条标 match 丢失满分，
        # 现按单一证书计数（remote_reconcile 2026-10-30）。
        iso_set = set()
        backing = criterion.get("cert_backing") or {}
        has_cmmi = any(normalize_cert(c) == "CMMI" and backing.get("CMMI", True) is not False
                       for c in facts.certificates)
        # PR1（2026-11-24 run155 c45 全 0 实证）：声称行（"已通过 CMMI…"）不是
        # 复印件，但是必须被看到的有据线索——计入并标疑问，绝不静默 0。
        from_claims = False
        if not has_cmmi and facts.cert_claims:
            from_claims = any(normalize_cert(c) == "CMMI" for c in facts.cert_claims)
        count = 1 if (has_cmmi or from_claims) else 0
        detail = f"提供 CMMI 认证 {count} 项（{('有' if count else '无')}有效期内 CMMI 证书）"
        if from_claims and not has_cmmi:
            conflict = True
            detail += "；证书复印件未绑上，按声称线索计入"
        if not facts.certificates and not facts.cert_claims:
            detail = "未提取到证书清单（未见相关材料与描述）"
            unresolved = "no_facts"
            zero_reason = "no_facts"
        effective = min(Decimal(count), Decimal(max_items)) if max_items else Decimal(count)
        score = (effective * per_item).quantize(Decimal("0.01"))
        if max_score and score > max_score:
            score = max_score
        if score == 0 and zero_reason is None:
            # 证书清单非空但无 CMMI → 机器确认其无 CMMI 项（确认未提供）
            zero_reason = "confirmed_absent"
        return CountResult(
            score=score, detail=detail, unresolved=unresolved, conflict=conflict,
            zero_reason=zero_reason,
        )
    if field == "certificates":
        # ISO 型判定看规则文本是否点名体系；未点名的证件计数项（资质证/操作证/
        # 职称证等）按证书清单总数计——旧实现无条件走 ISO/CMMI 口径，非 ISO
        # 证件项恒 0（2026-10-26 run 54 通用证件类实证）。
        # 裸数字（9001/27001/20000）不得进正则：「120000 元」「19001 元」会把
        # 非 ISO 项误判成 ISO 型（审查实锤），体系号必须带 ISO/GB/T 前缀。
        _cert_text = (
            str(criterion.get("name") or "")
            + str(criterion.get("description") or "")
            + str(criterion.get("required_artifacts_raw") or criterion.get("required_artifacts") or "")
        )
        if criterion.get("verified_facts") is not None:
            _cert_text = (_cert_text + str(criterion.get("source_quote") or "")
                          + str(criterion.get("required_evidence") or "")).upper()
        _iso_shaped = bool(re.search(
            r"ISO|CMMI|三体系|GB/?T\s*\d"
            r"|质量管理体系|信息安全管理体系|信息技术服务管理体系",
            _cert_text,
        ))
        _group_tier = bool(re.search(r"两项得\s*1\s*分.{0,20}三项得", _cert_text)) and "信息技术服务认证" in _cert_text
        # 合并项（ISO+CMMI 同一 count）：CMMI 有独立分值（"CMMI…得 2 分"），
        # 单 per_item 装不下两种规则——统一 per_item=1 会让 CMMI 只值 1 分
        # （真实 2 分，run 66 实证 c41 得 4 而人工 5）。从文本解析 CMMI 分值，
        # 解析不到则回退 per_item（保持旧行为，不猜默认值）。
        _cmmi_pts_m = re.search(r"CMMI[^。；]{0,40}?得\s*(\d+(?:\.\d+)?)\s*分", _cert_text)
        _cmmi_pts: Decimal | None = Decimal(_cmmi_pts_m.group(1)) if _cmmi_pts_m else None
        if _iso_shaped:
            # 仅当细则文本点名 CMMI 才与 ISO 合并计数——纯 ISO 项（"ISO9001/
            # 27001/20000 每项1分最高3分"）的 CMMI 由独立 field=cmmi 条目计，
            # 混算会被 max_items/cap 吞掉（2026-10-30 run 66 实证：四家 CMMI
            # 2 分全丢，c47 得 3.00 是 ISO3 被 cap 后 CMMI 挤不进去）。
            if "CMMI" in _cert_text:
                count = len(iso_set) + (1 if has_cmmi else 0)
            else:
                count = len(iso_set)
        else:
            count = len(certs_for_count)
        # 一条都没抽到 ≠ 一条都不合格：前者是抽取能力问题，必须与"确实 0 项"区分开，
        # 否则 0 分会被当成评分结论进入总分。
        if not facts.certificates and not facts.cert_claims:
            detail = "未提取到证书清单（未见相关材料与描述）"
            unresolved = "no_facts"
            zero_reason = "no_facts"
        elif _iso_shaped:
            detail = f"提供证书 {count} 项（ISO 三体系 {len(iso_set)} 项" + (
                "、CMMI 1 项）" if has_cmmi else "）"
            )
            if conflict:
                detail += "；正文声称的认证中有未附证书复印件的（按证书清单计入）"
        else:
            detail = f"提供证书 {count} 项（按证书清单计数）"
            if conflict:
                detail += "；正文声称的证书中有未附复印件的（按证书清单计入）"
        _bk_note = ""
        if _unbacked:
            _bk_note += f"（{_unbacked} 本未见复印件，按证书清单计入）"
        if _unverified_c:
            _bk_note += f"（{_unverified_c} 本复印件不可读/未绑上，按描述计入）"
        detail += _bk_note
    elif field == "performance":
        min_amount = Decimal(str(params.get("min_amount_yuan") or 0))
        count = len([a for a in facts.performance_amounts if a.is_finite() and a >= min_amount])
        if not facts.performance_amounts:
            detail = "未提取到业绩清单（未见相关材料与描述）"
            unresolved = "no_facts"
            zero_reason = "no_facts"
        else:
            detail = f"满足金额要求的业绩 {count} 个"
    else:
        count = 0
        if person_scope:
            # 人员级条目 field 被强制清空走 verified_cases；无案例时的正确文案是
            # 「核验未产出」而非「未知计数字段」（run 54 c59-c62 的误导性告警来源）
            detail = "人员级条目：逐案例核验未产出可计案例"
            unresolved = "no_facts"
            zero_reason = "no_facts"
        elif field:
            detail = f"逐条核验未产出可计条目（计数口径 {field}，未见相关材料与描述）"
            unresolved = "no_facts"
            zero_reason = "no_facts"
        else:
            detail = "未知计数字段（评分项未给出 field，且无法从名称安全推断）"
            unresolved = "field_missing"

    if field == "certificates" and _iso_shaped and _cmmi_pts is not None and "CMMI" in _cert_text:
        # 合并项（ISO+CMMI 同一 count）：ISO 按 per_item、CMMI 按文本分值分别计。
        # 单 per_item 装不下两种规则，统一 per_item=1 会让 CMMI 只值 1 分（真实 2 分）。
        _iso_n = min(len(iso_set), max_items) if max_items else len(iso_set)
        score = ((_iso_n * per_item) + (_cmmi_pts if has_cmmi else Decimal(0))).quantize(Decimal("0.01"))
    else:
        effective = min(Decimal(count), Decimal(max_items)) if max_items else Decimal(count)
        if params.get("tiers"):
            # R0 客观路由档表（"提供两项得1分，四项得2分"）：命中最高档
            _ts = _tier_score(params.get("tiers"), effective)
            score = _ts if _ts is not None else Decimal(0)
        else:
            score = (effective * per_item).quantize(Decimal("0.01"))
    if max_score and score > max_score:
        score = max_score

    # 认证项材料门槛（2026-10-16 用户授权 AI 按规则裁量）：因素要求"查询结果
    # 截图"，截图内容 OCR 不可得，改用**截图节存在性**判定（cert_section_present
    # 由 scoring_service 检测）。无截图节 → ISO 部分按"未按要求提供不得分"计 0，
    # CMMI 仅需证书复印件照计。实证：龙即有截en节（真实 ISO 3 分）、先数无（真实 1）。
    _artifact_text = str(criterion.get("required_artifacts") or "")
    _artifact_raw = str(criterion.get("required_artifacts_raw") or "")
    if (
        field == "certificates"
        # 材料清单解析可能只留下"证书复印件"这类实词，要求原文也要一起看
        and "截图" in (_artifact_text + _artifact_raw)
        # PR1：仅"可读确认未见截图"（False）才清零；盲态 None → 照计+疑问
        and criterion.get("cert_section_present") is False
    ):
        iso_count = len(iso_set)
        # 截图是点名材料：未按要求提供 → ISO 系全项计 0；CMMI 类仅需证书
        # 复印件照计（锚定口径）。通用证件同样归零（"否则不得分"规则执行）。
        count = 1 if has_cmmi else 0
        effective = min(Decimal(count), Decimal(max_items)) if max_items else Decimal(count)
        score = (effective * per_item).quantize(Decimal("0.01"))
        if max_score and score > max_score:
            score = max_score
        detail = (
            f"未见认证平台查询结果截图节：ISO 系 {iso_count} 项按"
            "「未按要求提供不得分」计 0"
            + ("；CMMI 1 项（仅需证书复印件）照计" if has_cmmi else "")
        )
        # 零分理由分离（W1-C）：截图节"看不见"≠"确认未提供"。本文档解析警告
        # 含 OCR 超限/不可用/识别失败 → 页面可能根本没进文本层 → "unreadable"
        # （机器不可见，非确认缺失）；否则维持规则硬口径 "confirmed_absent"。
        # doc_parse_warnings 由 scoring_service 从 Document.warnings_json 传入；
        # 拿不到（旧路径/键缺失）→ 退化 confirmed_absent（保守，不误标转人工）。
        # CMMI 照计时 score>0，不置零分理由（约定：score=0 才必须给理由）。
        if score == 0:
            _doc_warns = criterion.get("doc_parse_warnings") or []
            # warnings_json 条目形态：{"code":..., "message":...} 或裸字符串
            _warn_text = " ".join(
                str(w.get("message") if isinstance(w, dict) else w) for w in _doc_warns
            )
            # 关键词覆盖 pdf_pymupdf 实际文案：逐页「已超出 OCR 页数上限…跳过」、
            # 汇总「超限跳过 N 页」、「OCR 识别失败」「OCR 不可用」「无文字层」
            # （2026-10-29 审查 P2：只认"超限跳过"匹配不上逐页文案）
            _ocr_blind = any(
                k in _warn_text
                for k in ("OCR 页数上限", "超限跳过", "OCR 不可用", "识别失败", "无文字层")
            )
            if _ocr_blind:
                zero_reason = "unreadable"
            elif unresolved:
                # 证书本身没提取到（no_facts/field_missing）→ 不能宣称"确认未提供"
                #（2026-10-29 审查 P2：ISO 门曾把 no_facts 覆盖成 confirmed_absent）
                zero_reason = "no_facts"
            else:
                zero_reason = "confirmed_absent"

    # 证明材料链校验（LLM 逐案例核验版）：有 cases 明细时按"材料齐全的案例"计数；
    # 因素带证明材料要求但 LLM 核验未执行 → 分数照算并标冲突转人工
    #（材料齐全性本质需翻原件核对，AI 判定只作为疑问线索，不直接扣分）
    artifacts = str(criterion.get("required_artifacts") or "")
    cases = criterion.get("verified_cases") or []
    if managed_amount_tiers and not cases:
        return CountResult(Decimal(0), "金额分档缺少逐案例金额核验", True, unresolved="no_facts")
    if managed_amount_tiers:
        amount_verified = []
        _amount_fallback_n = 0
        for case in cases:
            amount = _case_amount_for_tier(params["tiers"], case) if isinstance(case, dict) else None
            if amount is None:
                # 宽口径 R1/R2（2026-12-01）：金额未载明不挂起——_case_amount_for_tier
                # 对有原页/描述证据的案例已按最高档兜底；返回 None = 材料与描述
                # 皆无（未见相关材料与描述）→ 该案例不计入（终态）。
                if isinstance(case, dict):
                    case["evidence_level"] = "none"
                    case["material_note"] = "未见相关材料与描述"
                continue
            if isinstance(case, dict):
                # 未载明/非法金额（NaN/负数）统一按最高档代表金额覆盖并标注——
                # 计分段回查 case["amount_yuan"]，必须落成可查档的合法值。
                _stored_ok = False
                _stored = case.get("amount_yuan")
                if _stored not in (None, ""):
                    try:
                        _pv = Decimal(str(_stored))
                        _stored_ok = _pv.is_finite() and _pv >= 0
                    except (InvalidOperation, TypeError, ValueError):
                        _stored_ok = False
                if not _stored_ok:
                    case["amount_yuan"] = str(amount)
                    case["amount_fallback"] = "highest_tier_from_visible_case"
                    case["amount_unverified"] = True
                    _amount_fallback_n += 1
            _amount_tier_rate(params["tiers"], amount)
            amount_verified.append(case)
        if _amount_fallback_n:
            conflict = True  # 金额未载明按最高档计入 → 落材料完整度清单
            detail += f"；{_amount_fallback_n} 个案例金额未载明，按最高档计入"
        cases = amount_verified
    if cases:
        # 引文全部被 sanitize 降级（照抄要求文本/过短且无实体）→ 案例无描述
        # 证据，不计入（R4 终态 0）；仍回退确定性业绩清单计数（事实优先于猜）。
        clean_cases = [c for c in cases if str(c.get("sanitized") or "ok") == "ok"]
        for c in cases:
            if str(c.get("sanitized") or "ok") != "ok":
                # 作弊/定位失败案例无描述证据 → 标注 none（清单可见，不静默消失）
                c.setdefault("evidence_level", "none")
                c.setdefault("material_note", "未见相关材料与描述")
        if not clean_cases:
            conflict = True
            from collections import Counter

            _reasons = Counter(
                str(c.get("sanitized") or "ok") for c in cases if str(c.get("sanitized") or "ok") != "ok"
            )
            _breakdown = "、".join(f"{k}={v}" for k, v in _reasons.items()) or "未知"
            # 级联：引文全不过 → 回退确定性业绩清单计数（事实优先于猜），避免
            # "引文核验全毙 → 0 分"。仍无事实 → 保持当前分数（通常 0）并说明。
            if field == "performance" and facts.performance_amounts:
                _fc = (
                    len([a for a in facts.performance_amounts if a.is_finite() and a >= min_amount])
                    if min_amount > 0
                    else len(facts.performance_amounts)
                )
                _eff = min(Decimal(_fc), Decimal(max_items)) if max_items else Decimal(_fc)
                score = (_eff * per_item).quantize(Decimal("0.01"))
                if max_score and score > max_score:
                    score = max_score
                detail = (
                    f"逐案例引文未通过核验（{_breakdown}），回退确定性业绩清单计数"
                    f"{_fc} 个"
                )
            else:
                detail += (
                    f"；{len(cases)} 个案例的引文均未通过核验（{_breakdown}），"
                    f"未见相关材料与描述"
                )
            # 分数仍为 0：作弊型（requirement_shadow 等）→ 未见相关材料与描述
            # （no_evidence）；**定位失败型**（quote_not_in_bid/quote_too_short，
            # OCR 串行噪声）→ 归 technical_no_evidence（解析故障所致，如实注明）。
            if score == 0:
                # 纯 quote_not_in_bid（OCR 噪声致引文定位失败）= 解析故障；
                # quote_too_short/作弊/混合 = 未见相关材料与描述（终态 0）。
                if _reasons and set(_reasons) == {"quote_not_in_bid"}:
                    zero_reason = "technical_no_evidence"
                else:
                    zero_reason = "no_evidence"
        else:
            cases = clean_cases
            # 已有逐案例核验结果 = 计数有依据；清掉"字段缺失/未抽到事实"的 unresolved
            # 及早前分支可能置的 no_facts 零分理由（材料闸门段会按实际 0 因重置）
            unresolved = None
            zero_reason = None
            _type_gate_note = ""
            _type_dropped = 0
            # 人员级：按负责人/成员过滤；模型完全没给 role 时退回全部案例并标疑问
            if person_scope:
                roles = [_normalize_role(c) for c in cases]
                has_role = any(r is not None for r in roles)
                scoped = [
                    c for c, r in zip(cases, roles) if r == person_scope
                ]
                if has_role:
                    cases = scoped
                    if not cases:
                        conflict = True
                        detail += "；未识别到人员范围内的案例"
                else:
                    conflict = True
                    detail += "；模型未标注案例人员归属，按全部案例计入"
                # 负责人经验"类似运维项目"类型确定性过滤（2026-10-29 三态重做，
                # 2026-12-01 宽口径 R3 收口）：运维类标记 → 保留；**明确**非运维
                # 单一形态（细则点名排除的设备维保/网络建设/系统集成/软件开发）
                # → 剔除（规则结论）；两者皆无 → 类型无法确认，**按类似运维项目
                # 计入**（R3：不确定时偏向给分，LLM 裁量注记）。
                if person_scope == "leader" and cases:
                    _factor_text = (
                        str(criterion.get("name") or "")
                        + str(criterion.get("description") or "")
                    )
                    if "运维" in _factor_text:
                        kept: list[dict] = []
                        _ntype = 0
                        _nsure = 0
                        for _c in cases:
                            if criterion.get("verified_facts") is not None:
                                # Managed automatic reviews resolve project type
                                # against the actual contract, not its short title.
                                eligible = _c.get("type_eligible")
                                if eligible is False:
                                    _ntype += 1
                                    continue
                                # True 或 None（无法确认）→ 计入；None 按 R3
                                # 偏向给分并落裁量注记。
                                if eligible is not True:
                                    _nsure += 1
                                    _c["discretion_note"] = (
                                        str(_c.get("discretion_note") or "")
                                        + "项目类型无法机器确认，按类似运维项目计入；"
                                    )
                                kept.append(_c)
                                continue
                            st = type_gate_state(str(_c.get("name") or ""), _factor_text)
                            if st is True:
                                kept.append(_c)
                            elif st is False:
                                _ntype += 1  # 明确非运维单一形态 → 剔除
                            else:
                                kept.append(_c)
                                _nsure += 1  # 类型无法确认 → 按类似运维项目计入
                                _c["discretion_note"] = (
                                    str(_c.get("discretion_note") or "")
                                    + "项目类型无法机器确认，按类似运维项目计入；"
                                )
                        if _ntype or _nsure:
                            cases = kept
                            _type_dropped = _ntype
                            conflict = True
                            _type_gate_note = (
                                (f"（按'类似运维项目'类型门槛剔除 {_ntype} 个"
                                 f"明确非运维类案例）" if _ntype else "")
                                + (f"（{_nsure} 个案例类型无法机器确认，"
                                   f"按类似运维项目计入）" if _nsure else "")
                            )
            # 金额门槛：明确低于门槛的不计；金额缺失的照计但标疑问
            min_amount = Decimal(str(params.get("min_amount_yuan") or 0))
            if min_amount > 0 and cases:
                qualified: list[dict] = []
                unknown_amount = 0
                for case in cases:
                    amt = case.get("amount_yuan")
                    if amt is None or amt == "":
                        unknown_amount += 1
                        qualified.append(case)
                        continue
                    try:
                        if Decimal(str(amt)) >= min_amount:
                            qualified.append(case)
                    except Exception:  # noqa: BLE001
                        unknown_amount += 1
                        qualified.append(case)
                cases = qualified
                if unknown_amount:
                    conflict = True
                    detail += f"；{unknown_amount} 个案例金额未载明，不作门槛剔除（照计）"
            required_flags = _required_flags(
                artifacts,
                person_scope=person_scope,
                criterion_name=str(criterion.get("name") or ""),
                rule_text=str(criterion.get("name") or "") + "\n" + str(criterion.get("description") or ""),
            )
            # 2026-11-30 run214（对齐人工评分）：细则明文「不提供或提供证明材料
            # 不全的不得分」且点名材料类型的公司级计数项按严格口径——缺任一
            # 材料的案例不计分（先进数通 c50=0、诚道 c50=4 人工实证）。人员级
            # 由 vl_rescore 的人员证明闸处理。置 BID_EVAL_STRICT_MATERIAL_PROOF=0
            # 回退宽口径（任一材料/描述即计）。
            _strict_rule = (str(criterion.get("description") or "")
                            + "\n" + str(criterion.get("source_quote") or ""))
            # B3（run261 c27/c28）：严格措辞触发语含「不能提供有效证明」变体
            # （细则原句"不提供或者不能提供有效证明的，不得分"）。
            # S-1（2026-12-09 用户拍板「读不全才宽，读全了就严」）：关联页全部
            # 读到时，细则点名的证明材料缺一即不计入——不再受「措辞触发语」与
            # person_scope 限制。run1 致成 c20 的 4 个「仅见描述未见原件」案例
            # 曾全计入得 6.00（模型自己判 0、人工 0），是测试1 排名翻转的最大单因。
            # 仍有未核验扫描/补读页时才走宽口径（按已见描述计入并标注「未读原件」）。
            _fully_read = bool(params.get("_pages_fully_read"))
            strict_proof = (bool(required_flags) and (
                _fully_read
                or (not person_scope and config.strict_material_proof_enabled()
                    and re.search(r"不得分|不全|不提供|不能提供", _strict_rule))))
            # 宽口径证据分级（2026-12-01 用户拍板 R1/R2）：三件套/人员材料布尔
            # 只作材料完整度标注，不再剔除案例——任一材料 True，或投标文件有该
            # 案例的文字描述（描述证据），即全额计入；只有「无材料且无描述」
            # （未见相关材料与描述）的案例不计入。细则「不提供/不全不得分」
            # 条款同样适用宽口径：描述算「已提供」，理由标注「仅见描述未见原件」。
            # 反作弊红线不变：requirement_shadow / project_header_not_person /
            # 伪造名回不到标书 → 无描述证据（落 none）。
            # evidence_level：full_material / partial_material / description_only / none
            complete: list[dict] = []
            dropped_no_evidence = 0
            dropped_incomplete_proof = 0
            _ZH_KEY = {
                "contract": "合同", "invoice": "发票", "acceptance": "验收/业主证明",
                "work_proof": "人员证明", "experience_proof": "经验证明",
                "social_security": "社保证明", "cert_proof": "证书",
                "name_reflected": "人员姓名体现",
            }

            def _zh_keys(keys):
                return "、".join(_ZH_KEY.get(k, k) for k in keys)

            for c in cases:
                vals = {k: c.get(k) for k in required_flags}
                true_keys = [k for k, v in vals.items() if v is True]
                gap_keys = [k for k in required_flags if k not in true_keys]
                has_desc = _case_description_evidence(c)
                if strict_proof and gap_keys:
                    # 证明材料不全 → 细则明文不得分（终态规则 0，不是技术挂起）
                    c["evidence_level"] = "partial_material" if true_keys else "none"
                    c["material_note"] = (
                        f"证明材料不全（仅见{_zh_keys(true_keys)}；未见{_zh_keys(gap_keys)}），按细则不计入")
                    dropped_incomplete_proof += 1
                    continue
                if not true_keys and not has_desc:
                    # 无材料且无描述 → 未见相关材料与描述（终态 0 理由，R4）
                    c["evidence_level"] = "none"
                    c["material_note"] = "未见相关材料与描述"
                    dropped_no_evidence += 1
                    continue
                if not required_flags:
                    c["evidence_level"] = "description_only"
                    c["material_note"] = "按描述计入（细则未点名证明材料）"
                elif not gap_keys:
                    c["evidence_level"] = "full_material"
                    c["material_note"] = f"证明材料齐全（{_zh_keys(true_keys)}）"
                elif true_keys:
                    c["evidence_level"] = "partial_material"
                    c["material_note"] = (
                        f"部分材料（仅见{_zh_keys(true_keys)}；未见{_zh_keys(gap_keys)}）"
                    )
                else:
                    c["evidence_level"] = "description_only"
                    c["material_note"] = (
                        "仅见描述未见原件"
                        + (f"（未见{_zh_keys(gap_keys)}）" if gap_keys else "")
                    )
                complete.append(c)
            # 排序（2026-12-01 收编旧 verified-first 口径）：材料完整度高者在前，
            # max_items 封顶先砍仅描述案例，锚定且材料确认的优先计满。
            _LVL_RANK = {"full_material": 0, "partial_material": 1, "description_only": 2}
            complete.sort(key=lambda c: _LVL_RANK.get(c.get("evidence_level"), 3))
            if managed_amount_tiers:
                # Amount bands define the value of each case. A generic top-level
                # per_item must never replace these frozen rates.
                complete.sort(key=lambda case: _amount_tier_rate(
                    params["tiers"], Decimal(str(case.get("amount_yuan"))),
                ), reverse=True)
            kept = complete[:max_items] if max_items else complete
            # 审计计数：计入案例中材料有缺口（partial/description）的个数——
            # 只驱动「材料完整度/描述兜底清单」展示，不再驱动 need_human/暂定。
            unverified_counted = sum(
                1 for c in kept
                if c.get("evidence_level") in ("partial_material", "description_only")
            )
            effective = Decimal(len(kept))
            # R0 客观路由档表（"2个经验得1分；4个得2分"）：命中最高档，非 per_item 线性。
            # 形状守卫（2026-11-04）：只对**计数档**（min_count 形状）查表；金额档
            # （min_amount_yuan 形状，"按金额分段的每案例分值"）不是计数档，回退
            # per_item 线性——查表无命中强制 0 分曾让可计案例全归零（run79 回归）。
            _tshape = _tier_shape(params.get("tiers"))
            _use_tiers = _tshape == "count_tier"
            if managed_amount_tiers:
                score = sum((_amount_tier_rate(params["tiers"], Decimal(str(case.get("amount_yuan"))))
                             for case in kept), Decimal(0)).quantize(Decimal("0.01"))
            elif _use_tiers:
                _ts = _tier_score(params.get("tiers"), effective)
                score = _ts if _ts is not None else Decimal(0)
            else:
                score = (effective * per_item).quantize(Decimal("0.01"))
            if max_score and score > max_score:  # 封顶：真实规则"最高得 M 分"
                score = max_score
            _lvl = {"full_material": 0, "partial_material": 0, "description_only": 0}
            for c in kept:
                _lvl[str(c.get("evidence_level"))] = _lvl.get(str(c.get("evidence_level")), 0) + 1
            # 保留闸门前追加的疑问注记（人员归属/金额未载明等），不整体覆盖。
            detail = ((detail + "；") if detail else "") + (
                f"逐案例核验：提供案例 {len(cases)} 个，计入 {len(kept)} 个"
                + (f"（{dropped_no_evidence} 个未见相关材料与描述，不计入）"
                   if dropped_no_evidence else "")
                + (f"（{dropped_incomplete_proof} 个证明材料不全，按细则不计入）"
                   if dropped_incomplete_proof else "")
                + (f"（材料完整度：{_lvl['full_material']} 个材料齐全、"
                   f"{_lvl['partial_material']} 个部分材料、"
                   f"{_lvl['description_only']} 个仅见描述未见原件）" if kept else "")
                + _type_gate_note
            )
            if managed_amount_tiers:
                detail += "；逐案例金额分档：" + "、".join(
                    f"{case.get('name', '?')} {case.get('amount_yuan')}元→"
                    f"{_amount_tier_rate(params['tiers'], Decimal(str(case.get('amount_yuan'))))}分"
                    for case in kept
                )
            # 零分理由（宽口径 2026-12-01）：一切 0 分均为终态并如实注明——
            # 「未见相关材料与描述」型记 no_evidence；规则剔除型记 type_gate/
            # rule_zero；管线故障型记 technical_no_evidence。不再有"待核验"0 分。
            if score == 0:
                if kept and zero_reason is None and not _use_tiers and not managed_amount_tiers and per_item <= 0:
                    zero_reason = "rule_zero"
                    conflict = True
                    detail += "；案例已计入但规则未给出分值（per_item=0，计分口径问题）"
                elif _type_dropped:
                    # 类型门槛剔空（"类似运维"过滤掉全部案例）：0 分是类型判断
                    # 结论（明确非同类），非"未提供材料"。
                    zero_reason = "type_gate"
                elif dropped_no_evidence:
                    zero_reason = "no_evidence"
                elif kept:
                    zero_reason = "rule_zero"  # 计数有依据但档位/金额未达给分条件
                else:
                    zero_reason = "no_evidence"
            # LLM 案例核验批失败（scoring_service 注入）：案例清单可能不完整——
            # 按已核验案例照常计分（终态），0 分时如实标 technical_no_evidence。
            _bf = int(criterion.get("case_batches_failed") or 0)
            _bt = int(criterion.get("case_batches_total") or 0)
            if _bf:
                conflict = True
                detail += (
                    f"；LLM 案例核验 {_bf}/{_bt or '?'} 批失败，案例清单可能不完整"
                    f"（按已核验 {len(kept)} 个计 {score} 分）"
                )
                if score == 0:
                    zero_reason = "technical_no_evidence"
    elif artifacts and criterion.get("verified_facts") is not None and field in ("certificates", "cmmi"):
        detail += "；证书及本条要求的证明材料已逐本核验"
    elif artifacts:
        conflict = True
        detail += "；该评分项含证明材料要求，AI 逐案例核验未执行，按已见材料/描述计分"
        if score == 0 and zero_reason is None:
            zero_reason = "no_evidence"

    # 约定：score=0 必须给零分理由；score>0 不携带（避免下游误读）。
    if score != 0:
        zero_reason = None
    else:
        # LLM 案例核验批失败优先：无论前面落到哪个分支（含空 cases 的 no_facts
        # 路径），机器故障都不得伪装"确认未提供/没抽到事实"。
        if int(criterion.get("case_batches_failed") or 0):
            zero_reason = "technical_no_evidence"
        elif zero_reason is None:
            # 兜底：计数有依据的 0（如金额门槛过滤后 0 个、分档不命中）→ rule_zero；
            # unresolved 机器侧故障（口径缺失/没抽到事实）→ no_facts。
            if unresolved in ("no_facts", "field_missing"):
                zero_reason = "no_facts"
            else:
                zero_reason = "rule_zero"

    # 截图节不可读（None）≠确认未提供——ISO 照计并标注（宽口径：缺截图只标注）。
    if (field == "certificates"
            and "截图" in (str(criterion.get("required_artifacts") or "")
                          + str(criterion.get("required_artifacts_raw") or ""))
            and criterion.get("cert_section_present") is None and score > 0):
        conflict = True
        detail += "；截图节不可读，按已见证书计入（未见平台查询截图）"

    return CountResult(
        score=score, detail=f"{detail}，得 {score} 分{inferred}", conflict=conflict,
        unresolved=unresolved,
        zero_reason=zero_reason,
        # 双分值已退役（宽口径不剔除案例，score 即结论）。
        score_verified_only=None,
        # 审计：计入案例中材料有缺口的个数（驱动材料完整度清单，不驱动暂定）。
        unverified_counted=unverified_counted,
    )


def _required_flags(
    artifacts: str, person_scope: str = "", criterion_name: str = "", rule_text: str = "",
) -> tuple[str, ...]:
    """材料要求段 → 案例核验布尔键（**只闸细则点名的材料**，规则文本驱动）。

    项目级：见"合同"查合同；见"发票"查发票；见"验收/业主证明"查验收；
    细则未点名任何材料 → 不设材料闸门（旧实现无条件恒查 contract + 人员级
    无条件恒查 social_security，是按旧项目假设的隐性拟合，换项目就误杀——
    2026-10-26 run 54 T5.1 19 案例仅计 1 的放大器之一）。
    人员级：work_proof（人在材料表行出现）恒查——人员证据的存在性锚；
    experience_proof/social_security/cert_proof 仅细则点名时查。
    2026-10-22 修复：旧实现对人员级硬编码 contract → 全部"缺证明材料"→ 0 分。
    2026-11-03 R3（run78 驻厂运维人员 12/12 假通过实证）：
    - experience_proof 触发补「N年以上…经验」措辞（旧只认"五年/负责人"，
      "3年以上经验"漏闸）；
    - cert_proof 新 flag：细则点名证书（认证/培训证书/职称/PMP）是**评分条件**
      （"具有…证书并有…经验的人员每1人得1分"），条件词常在主句而非【证明材料】，
      故 rule_text 一并扫；不做宽松 overlay（work/experience 的宽松是防误杀，
      证书是硬条件）。
    """
    if person_scope:
        flags: list[str] = ["work_proof"]
        # 细则要求"合同须体现评分人员信息"（否则需业主证明）→ 合同未体现人员
        # 的案例不得计分（run135 142 c29 实证：模型已判 name_reflected=false，
        # 旧闸门只看 work_proof=None 就按未核验计入，与模型结论相反）。
        if re.search(r"体现[^。；]{0,12}(?:人员|姓名)|(?:人员|姓名)[^。；]{0,12}体现",
                     artifacts + "\n" + rule_text):
            flags.append("name_reflected")
        # 项目负责人经验要求"五年及以上工作经验证明"（独立文档）
        _exp_re = re.compile(r"\d+\s*年(?:以上|及以上)?[^。；]{0,12}(?:工作)?经验|经验证明")
        if (
            "负责人" in criterion_name or "五年" in artifacts or "5年" in artifacts
            or _exp_re.search(artifacts) or _exp_re.search(rule_text)
        ):
            flags.append("experience_proof")
        if re.search(r"认证|培训证书|职称|PMP", artifacts + "\n" + rule_text):
            flags.append("cert_proof")
        if "社保" in artifacts or "社会保险" in artifacts or "缴纳" in artifacts:
            flags.append("social_security")
        return tuple(flags)
    flags: list[str] = []
    if "合同" in artifacts or "中标通知书" in artifacts:
        flags.append("contract")
    if "发票" in artifacts:
        flags.append("invoice")
    if any(k in artifacts for k in ("验收", "业主证明", "用户证明", "用户报告")):
        flags.append("acceptance")
    if not flags and artifacts:
        # 细则点名了材料但关键词映射不上（"提供用户证书/查询截图"等长尾）→
        # **不能空闸门放行**（空 vals 会把材料全 False 的案例也算成可计 = 假通过，
        # 审查实锤）。退回基线合同闸门并在 detail/conflict 暴露；只有细则完全
        # 没点名材料（artifacts 为空）才不设闸门。
        flags.append("contract")
    return tuple(flags)


# 中文名 → 体系键（OCR 出的证书常只有中文名，完全没有 ISO 字样）
_CERT_ZH_MAP: tuple[tuple[str, str], ...] = (
    ("质量管理体系", "ISO9001"),
    ("环境管理体系", "ISO14001"),
    ("职业健康安全管理体系", "ISO45001"),
    ("信息安全管理体系", "ISO27001"),
    ("信息技术服务管理体系", "ISO20000"),
    ("信息技术服务认证", "ITSERVICE"),
    ("能力成熟度", "CMMI"),
    ("CSMM", "CMMI"),
)
_CERT_GB_MAP: tuple[tuple[str, str], ...] = (
    ("GB/T19001", "ISO9001"), ("GB/T22080", "ISO27001"), ("GB/T24405", "ISO20000"),
    ("GB/T24001", "ISO14001"), ("GB/T45001", "ISO45001"),
)
_RE_ISO_NUM = re.compile(r"ISO(?:/?IEC)?(\d{4,5})")
_RE_GB_STD = re.compile(r"GB/?T(\d{4,5})")
_RE_CMMI = re.compile(r"CMMI|CSMM|能力成熟度")


def _case_visible_source(case: dict) -> bool:
    """案例已有原页/证据锚点时，材料绑定失败不等于确认缺件。"""
    if not isinstance(case, dict):
        return False
    for key in ("table_page", "page_hint", "block_pages", "material_pages", "evidence_pages"):
        value = case.get(key)
        if isinstance(value, int) and value > 0:
            return True
        if isinstance(value, (list, tuple, set)) and any(int(v or 0) > 0 for v in value):
            return True
        if isinstance(value, dict) and any(bool(v) for v in value.values()):
            return True
    for item in case.get("evidence") or []:
        if isinstance(item, dict) and int(item.get("page_no") or 0) > 0:
            return True
    return bool(str(case.get("quote_source") or "") in ("table_row", "page", "visual"))


def _case_description_evidence(case: dict) -> bool:
    """宽口径 R1/R2（2026-12-01 用户拍板）：案例描述证据 = 投标文件里对该案例的描述。

    计分最小证据不再限于材料原件——业绩表行、正文叙述、人员表项目经历等
    **描述文字**（quote 逐字摘录/案例名回标书锚）都算「已提供」。反作弊红线
    保留：requirement_shadow（照抄要求文本）/project_header_not_person（项目
    合同头冒充人员证据）/引文与案例名都回不到标书（quote_not_in_bid/
    quote_too_short 且无锚）→ 无描述证据，落 none（防「拿要求文本当证据」
    与凭空捏造案例）。
    """
    if not isinstance(case, dict):
        return False
    flag = case.get("description_evidence")
    if flag is not None:
        return bool(flag)
    if str(case.get("sanitized") or "ok") != "ok":
        return False
    return bool(str(case.get("quote") or "").strip() or str(case.get("name") or "").strip())


def _case_amount_for_tier(tiers: list[dict], case: dict) -> Decimal | None:
    value = case.get("amount_yuan")
    if value not in (None, ""):
        try:
            parsed = Decimal(str(value))
            # 非法数值（NaN/Infinity/负数）与未载明同等对待——按最高档兜底。
            if parsed.is_finite() and parsed >= 0:
                return parsed
        except (InvalidOperation, TypeError, ValueError):
            pass
    # 宽口径 R1/R2（2026-12-01）：有原页/描述证据但金额未绑定/非法 → 按最高
    # 金额档计分（取最高档下限作代表金额，_amount_tier_rate 回查命中最高档），
    # 保留 amount_unverified 审计标记（金额未知偏向给分）。
    if not (_case_visible_source(case) or _case_description_evidence(case)):
        return None
    floors = []
    for tier in tiers or []:
        if not isinstance(tier, dict):
            continue
        try:
            floors.append(Decimal(str(tier.get("min_amount_yuan") or 0)))
        except (InvalidOperation, TypeError, ValueError):
            continue
    return max(floors) if floors else None


def normalize_cert(name: str) -> str:
    """证书名归一到稳定键。

    `ISO/IEC 20000-1:2018`→ISO20000、`GB/T19001-2016/ISO9001:2015`→ISO9001、
    `质量管理体系认证证书`→ISO9001、`CMMI 五级`→CMMI。认不出体系时返回去符号的
    原名（供 cert_claims 与 certificates 的同一口径比对）。
    """
    raw = str(name or "")
    t = re.sub(r"\s+", "", raw).upper()
    if not t:
        return ""
    for zh, key in _CERT_ZH_MAP:
        if zh in raw:
            return key
    for gb, key in _CERT_GB_MAP:
        gb_n = gb.replace("/", "")
        if gb.replace("/", "") in t or gb_n in t:
            return key
    m = _RE_ISO_NUM.search(t)
    if m:
        return f"ISO{m.group(1)}"
    m = _RE_GB_STD.search(t)
    if m:
        gb = f"GB/T{m.group(1)}"
        for pat, key in _CERT_GB_MAP:
            if pat.replace("/", "") == gb.replace("/", ""):
                return key
    if _RE_CMMI.search(t):
        return "CMMI"
    return re.sub(r"[^0-9A-Z一-鿿]+", "", t)


def _cert_key(name: str) -> str:
    """兼容别名：旧调用点已全部迁移到 normalize_cert。"""
    return normalize_cert(name)


def _normalize_role(case: dict) -> str | None:
    """案例的人员归属归一：leader | member | None。

    模型输出形态多变（"Leader"/"项目负责人"/"leader（项目负责人）"），字符串
    精确比较 `"leader"` 会把合法案例整项清零（2026-10-21 实证：T1.2 四家全 0）。
    """
    role = str(case.get("role") or "").strip().lower()
    if not role:
        return None
    if ("lead" in role or "负责人" in role or "项目经理" in role
            or "项目总监" in role):
        return "leader"
    if ("member" in role or "成员" in role or "团队" in role
            or "现场运维" in role or "现场支持" in role or "运维人员" in role):
        return "member"
    return None


# ===========================================================================
# P1-E 新计分原语（21 份浙江中烟语料客观分类型学缺口，docs/评分规则库改进方案.md §4）
#
# 统一约定（与 score_count 同构）：
# - **阈值/档位/扣分率只来自项目规则文本**（params，编译期 check_infer 解析）；
# - 投标人侧事实从 facts 确定性抽取，抽取到的值带原文片段（可审计），
#   启发式抽取的值一律 conflict=True → review_status=conflict_flagged 供人工复核；
# - 抽不到事实 → unresolved="no_facts"（机器没抽到 ≠ 0 分结论，照 0 分记但标疑问）。
# ===========================================================================

# 响应时间承诺："2 小时内到达现场" / "响应时间：4 小时"（优先带标签的首匹配）。
# 包A（2026-11-19）现实写法补齐：分隔符形态（表格管道/全角冒号/"为"）、
# 单位换算（分钟/天 → 小时）、中文数字（半/两/二十…）、全角数字——全部是
# 结构性写法差异，不含任何项目级阈值。
_RE_VALUE_SEP = r"\s*(?:为|是|限|：|:|=|＝|、|,|，|\||｜|\t)*\s*"
_NUM_TOKEN = r"([0-9]+(?:\.[0-9]+)?|[零一二两三四五六七八九十百半]+)"
_RE_HOURS_LABELED = re.compile(
    r"(?:响应时间|故障响应|到场时间|到达时间|响应时限)"
    + _RE_VALUE_SEP + r"(?:不超过|不多于|不大于|小于等于)?"
    + _NUM_TOKEN + r"\s*(?:个)?\s*(小时|分钟|天)"
)
_RE_HOURS = re.compile(
    _NUM_TOKEN + r"\s*(?:个)?\s*(小时|分钟|天)(?:内|以内|之内)?"
    r"(?:到达|到现场|到场|响应)"
)
# 质保期承诺："免费保修 3 年" / "质保期：36 个月" / "质保期为 3 年" / "质保 3 年"
# 真实标书常见夹注（「质保期：验收合格后3年」「保修期买方验收合格之日起36个月」
# 「36个月（3年）的免费保修」），标签与数字间允许短插入语、数字后允许括注。
_RE_WARRANTY_LABELED = re.compile(
    r"(?:免费保修|质保期|保修期|质量保证期|质保|保修)"
    + r"[^。；\n]{0,16}?"
    + _NUM_TOKEN + r"\s*(?:个)?\s*(年|个月|月)"
)
_RE_WARRANTY = re.compile(
    _NUM_TOKEN + r"\s*(?:个)?\s*(年|个月|月)"
    r"(?:\s*[（(][^）)]{0,24}[）)])?"
    + r"\s*(?:的)?\s*(?:免费)?(?:保修|质保)"
)
# 基线+延长合计（测试8 c29 三家实证）：「在1年质保期基础上额外延长24个月」
# 「1年质保期以外再增加24个月」——规则本身就是"基线+额外"结构，总额=基线+延长。
# 只认质保/保修语境内的延长句，不猜其他"增加"。分组 (1,2)=(基线数值,单位)，
# (3,4)=(延长数值,单位)。
_RE_WARRANTY_EXTRA = re.compile(
    _NUM_TOKEN + r"\s*(?:个)?\s*(年|个月|月)"
    r"[^。；]{0,16}?(?:质保|保修)(?:期)?[^。；]{0,16}?"
    r"(?:额外)?(?:延长|增加)\s*" + _NUM_TOKEN + r"\s*(?:个)?\s*(年|个月|月)"
)
# 锚词预筛（包A）：全文扫描/残差 LLM 前先确认文本里确有承诺语境词。
# 上述正则命中的形式必然落在这些锚词内（标签词/单位词/承诺动词），预筛
# 只会跳过"完全不可能抽出值"的文本，不改变任何命中结果。
_RE_HOURS_ANCHOR = re.compile(r"响应|到场|到达|故障|小时|分钟|承诺|时限")
_RE_WARRANTY_ANCHOR = re.compile(r"质保|保修|质量保证|承诺")
# 全角数字/冒号等归一（"３０分钟""响应时间：" → 半角），与
# auto_review._numeric_values 的归一同口径。
_FULLWIDTH_TRANS = str.maketrans("０１２３４５６７８９．：；，（）｜＝", "0123456789.:;,()|=")
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_decimal(raw: str) -> Decimal | None:
    """数字 token → 数值：阿拉伯数字原样，中文数字（"半"=0.5、"二十"=20）换算。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return Decimal(raw)
    if raw == "半":
        return Decimal("0.5")
    if not re.fullmatch(r"[零一二两三四五六七八九十百]+", raw):
        return None
    total = digit = 0
    for ch in raw:
        if ch in ("十", "百"):
            total += (digit or 1) * (10 if ch == "十" else 100)
            digit = 0
        else:
            digit = _CN_DIGITS[ch]
    return Decimal(total + digit)


def _hours_from_match(m: re.Match) -> Decimal | None:
    """响应时间 token → 小时（分钟 ÷60、天 ×24、小时原样）。"""
    number = _cn_decimal(m.group(1))
    if number is None or number < 0:
        return None
    unit = (m.group(2) or "小时").lower()
    if unit in ("小时", "h"):
        return number
    if unit == "分钟":
        return number / 60
    if unit == "天":
        return number * 24
    return None


def _months_from_match(m: re.Match) -> Decimal | None:
    """质保 token → 月（"3 年"=36、"24 个月"=24；不含天/周——细则档位是年/月）。"""
    number = _cn_decimal(m.group(1))
    if number is None or number < 0:
        return None
    return _units_to_months(number, m.group(2))


def _months_from_extra_match(m: re.Match) -> Decimal | None:
    """「基线 N 年质保期…额外延长 M 个月」→ 合计月数（N×12+M，测试8 c29）。"""
    base = _cn_decimal(m.group(1))
    extra = _cn_decimal(m.group(3))
    if base is None or extra is None or base < 0 or extra < 0:
        return None
    total = _units_to_months(base, m.group(2)) + _units_to_months(extra, m.group(4))
    return total if total > 0 else None


def _norm_value_text(text: str | None) -> str:
    return (text or "").translate(_FULLWIDTH_TRANS)


# 技术偏离表定位与行状态
_RE_DEV_SECTION = re.compile(r"技术偏离表|技术响应偏离表|偏离表")
_RE_DEV_NEG = re.compile(r"负偏离|低于(?:要求|招标)|不满足")
_RE_DEV_MISSING = re.compile(r"未提供|无响应|未响应|未填写")
# 行状态列词（真实偏离表每行"偏离说明"列恰好一个词）与说明/规则行判定
_RE_DEV_STATUS_TOKEN = re.compile(r"无偏离|正偏离|负偏离")
_RE_DEV_INSTRUCTION = re.compile(r"每.{0,8}扣|视为|即为|不得分|无效标|填写本表|注\s*[:：]|不加分")
_RE_DEV_STOP_NOTE = re.compile(r"^\s*注\s*[:：]")


def _units_to_months(value: Decimal, unit: str) -> Decimal:
    return value * 12 if unit == "年" else value


# 承诺语境/偏离表语境判定（值抽取的语境分用，通用结构性判据非项目拟合）
_RE_COMMIT_CTX = re.compile(r"承诺|保证|书面承诺")
_RE_CLAUSE_SPLIT = re.compile(r"[。；;！!？?\n]")

# 规则句排除（B1，run261 c30 实证）：细则档位句「4小时内到达现场得4分」被
# 投标文件（索引表/响应表）整段抄回，语境分还带「承诺」+2，压过真正的
# 承诺函值（带内取最短时 5 小时规则句挤掉 7 小时真承诺）。判据=匹配后
# 16 字内出现「得N分」（排除最高/最低封顶句，同 check_infer._RE_SCORE_CLAUSE
# 口径）——细则引文而非投标人承诺。E2 补：评标表列打断「得 2   服务承诺   分」
# 分字被列文本隔开——只认「得+数字」（run262→run263 德勤 6 小时档位句实证）。
_RE_SCORE_MENTION = re.compile(r"(?<![高低])得\s*\d+(?:\.\d+)?(?:\s*分)?")
# 细则「其他不得分/否则不得分/超出不得分」零分款（档位不命中时引此款确定性 0）
_RE_OTHER_NO_SCORE = re.compile(r"(?:其他|其它|其余|否则|超出)[^。；\n]{0,10}不得分")


def _rule_subject_terms(rule_text: str | None) -> tuple[str, ...]:
    """从细则原文提取主语词（结构性：规则里出现才启用加权，非项目拟合）。

    细则「当系统发生驻厂人员不能解决的重大故障时，承诺远程服务团队在X小时
    内到达现场得N分」——被评分的事实是**该主语**的到达承诺；投标人承诺函
    照抄主语（重大故障/远程服务团队），一般服务条款（节假日2小时到达）不带。
    无规则文本（直接调用抽取）时不启用，保持既有语义。

    E2（run262 云锦 15 分钟实证）：「驻厂/驻场」是**触发语境**词不是承诺
    主语词——「驻厂工程师15 分钟内到达现场」这类应急流程句只带触发词，旧
    池把它抬成主语承诺压过真承诺函（7 小时）。主语池只留承诺主语族。"""
    if not rule_text:
        return ()
    pool = ("远程", "服务团队", "重大故障", "不能解决", "用户现场")
    return tuple(t for t in pool if t in rule_text)


_RE_CJK_IDEO = re.compile(r"[一-鿿]")


def _is_soft_break(text: str, pos: int) -> bool:
    """pos 处的 \\n 是排版折行（前后皆汉字）而非段落/表行换行。"""
    return (0 < pos < len(text) - 1 and text[pos] == "\n"
            and bool(_RE_CJK_IDEO.match(text[pos - 1]))
            and bool(_RE_CJK_IDEO.match(text[pos + 1])))


def _clause_window(text: str, end: int) -> str:
    """匹配尾端 end 所在句的语境窗口（E2，run262 云锦 c30 实证）。

    旧实现按 [。；;！!?？\\n] 切句：PDF 折行「承诺远\\n程服务团队」被 \\n 断成
    两句，窗口从「程服务团队」起算、丢「承诺/远程」语境。软换行不作句界，
    且窗口内折行拼回。"""
    prev = 0
    for mm in _RE_CLAUSE_SPLIT.finditer(text[:end]):
        if mm.group() == "\n" and _is_soft_break(text, mm.start()):
            continue
        prev = mm.end()
    return re.sub(r"(?<=[一-鿿])\n(?=[一-鿿])", "", text[prev:end])



def _deviation_regions(text: str) -> list[tuple[int, int]]:
    """偏离表/偏差表所在区间（表题起 4000 字符内到下一章节标题），同
    _extract_deviation_counts 的窗口口径。区间内出现的通用条款值要降序。"""
    regions: list[tuple[int, int]] = []
    for m in _RE_DEV_SECTION.finditer(text):
        tail = text[m.end(): m.end() + 4000]
        stop = re.search(r"\n\s*(?:表\s*\d|[一二三四五六]、|第[一二三四五六][章节部分])", tail)
        window = tail[: stop.start()] if stop else tail
        regions.append((m.end(), m.end() + len(window)))
    return regions


def _value_candidates(
    text: str, labeled: re.Pattern, plain: re.Pattern, to_value,
    extra: tuple[re.Pattern, object] | None = None,
    rule_text: str | None = None,
) -> list[tuple[Decimal, str, int, int]]:
    """全量收集候选值：(值, 原文片段, 位置, 语境分)。

    2026-11-02 run77 实证：**全文首匹配**会被商务技术偏离表的通用条款
    （"派遣高级技术人员8 小时到达现场"）抢走，而正文服务承诺章节的正式承诺
    （"承诺远程服务团队在4 小时到达现场"）被无视 → 0 分误判。改为全量收集 +
    语境分排序：带标签 +3；与"承诺/保证"同句（句读切分）+2；落在偏离表
    区间内 −5（偏离表行是逐条响应格式文本，不是承诺函）。

    B1（run261 c30 实证）追加两级：①**规则句排除**——匹配后 16 字内出现
    「得N分」是细则档位句引文（投标文件常整段抄回评分办法），−10 沉底不参与
    取值；②**规则主语加权**——同句命中细则主语词（远程/服务团队/重大故障等，
    从规则文本提取）+3，同句「到达/到现场」+2。
    """
    out: list[tuple[Decimal, str, int, int]] = []
    regions = _deviation_regions(text)
    subject_terms = _rule_subject_terms(rule_text)
    arrival_boost = bool(rule_text and re.search(r"到达|到现场|到场", rule_text))
    seen: set[tuple[Decimal, int]] = set()
    pairs = [(labeled, to_value, 3), (plain, to_value, 0)]
    if extra is not None:
        pairs.append((extra[0], extra[1], 3))
    for regex, converter, base in pairs:
        for m in regex.finditer(text):
            try:
                value = converter(m)
            except Exception:  # noqa: BLE001
                continue
            if value is None:
                continue
            key = (value, m.start())
            if key in seen:
                continue
            seen.add(key)
            # ① 规则句排除：细则档位句引文（"…在4 小时内到达现场得4 分"）
            # 是评分办法被投标文件抄回，不是投标人承诺——不进候选。
            tail = text[m.end(): m.end() + 16]
            if _RE_SCORE_MENTION.search(tail):
                continue
            score = base
            # 承诺同句：从上一个句读到本匹配的区间含"承诺/保证"
            # （E2：软换行不作句界、窗口内折行拼回——见 _clause_window）
            clause = _clause_window(text, m.start() + len(m.group(0)))
            if _RE_COMMIT_CTX.search(clause):
                score += 2
            # ② 规则主语加权：同句命中细则主语词（真承诺照抄细则主语，
            # 一般服务条款不带）；细则为到达类时同句「到达/到现场」再 +2。
            if subject_terms and any(t in clause for t in subject_terms):
                score += 3
            if arrival_boost and re.search(r"到达|到现场|到场", clause):
                score += 2
            if any(lo <= m.start() < hi for lo, hi in regions):
                score -= 5
            out.append((value, m.group(0), m.start(), score))
    return out


def _pick_value(cands: list[tuple[Decimal, str, int, int]]) -> tuple[Decimal | None, str]:
    """按语境分取最优候选；同分取文本序最前。多值分歧并列进片段（conflict
    由调用方恒置 True，此处只保证分歧可见、可复算）。"""
    if not cands:
        return None, ""
    best_score = max(c[3] for c in cands)
    top = [c for c in cands if c[3] == best_score]
    value, snippet = top[0][0], top[0][1]
    distinct = sorted({c[0] for c in cands})
    if len(distinct) > 1:
        alts = "、".join(f"{v}（{s[:16]}）" for v, s, _p, _sc in cands[:4])
        snippet = f"{snippet}｜多值分歧：{alts}，取语境最优 {value}"
    return value, snippet


def _scan_value(
    src: str, labeled: re.Pattern, plain: re.Pattern, to_value, anchor: re.Pattern,
    extra: tuple[re.Pattern, object] | None = None,
    rule_text: str | None = None,
) -> list[tuple[Decimal, str, int, int]]:
    """锚词预筛后再跑候选正则（包A 性能闸）：无承诺语境词的文本直接跳过。"""
    if not src or not anchor.search(src):
        return []
    return _value_candidates(src, labeled, plain, to_value, extra=extra, rule_text=rule_text)


def _pick_response_value(cands: list[tuple[Decimal, str, int, int]]) -> tuple[Decimal | None, str]:
    """响应时间承诺取值：语境分优先，**带内最短仅作最终平手裁决**（B1）。

    响应小时数是“越短越优”的承诺；同一投标文件常并存承诺函承诺、一般服务
    条款（节假日 2 小时）与抄回的细则档位句。取值先按语境分（承诺同句/规则
    主语/标签），同分才取最短——旧"带内最短优先"曾让细则档位句的 5 小时挤掉
    承诺函的 7 小时真承诺（run261 c30）。带外低分候选不参与。多值分歧留痕。
    """
    if not cands:
        return None, ""
    best_score = max(c[3] for c in cands)
    band = [c for c in cands if c[3] >= best_score - 1]
    best = min(band, key=lambda c: (-c[3], c[0]))
    value, snippet = best[0], best[1]
    distinct = sorted({c[0] for c in cands})
    if len(distinct) > 1:
        alts = "、".join(f"{v}（{s[:16]}）" for v, s, _p, _sc in cands[:4])
        snippet = f"{snippet}｜多值分歧：{alts}，取语境最优承诺 {value}"
    return value, snippet


def _extract_response_hours(
    text: str, window: str | None = None, fulltext: str | None = None,
    rule_text: str | None = None,
) -> tuple[Decimal | None, str]:
    """投标人响应时间承诺（小时）。

    ``window``（索引指针/承诺章节解析出的文本）非空时只在窗口内收集——投标人的
    索引表自报"服务承诺…见投标文件（N-M）页"，窗口是材料自声明位置，权威且零拟合；
    窗口无匹配回退全文；``fulltext``（服务层注入的该家全文文本层语料，包A）是
    第三级兜底，前两级都抽不到且锚词命中时才扫。返回 (值, 原文片段)。
    ``rule_text``（细则原文）非空时启用规则句排除与规则主语加权（B1）。
    """
    text_n = _norm_value_text(text)
    window_n = _norm_value_text(window)
    full_n = _norm_value_text(fulltext)
    src = window_n if window_n.strip() else text_n
    cands = _scan_value(src, _RE_HOURS_LABELED, _RE_HOURS, _hours_from_match,
                        _RE_HOURS_ANCHOR, rule_text=rule_text)
    if not cands and window_n.strip() and text_n:
        cands = _scan_value(text_n, _RE_HOURS_LABELED, _RE_HOURS, _hours_from_match,
                            _RE_HOURS_ANCHOR, rule_text=rule_text)
    if not cands and full_n and full_n not in (src, text_n):
        cands = _scan_value(full_n, _RE_HOURS_LABELED, _RE_HOURS, _hours_from_match,
                            _RE_HOURS_ANCHOR, rule_text=rule_text)
    return _pick_response_value(cands)


def _pick_warranty_value(cands: list[tuple[Decimal, str, int, int]]) -> tuple[Decimal | None, str]:
    """质保承诺取值：语境最优带内取**最长**承诺（测试8 c29 五家实证）。

    质保月数是单调事实——细则按"每额外增加12个月加1分"线性计分，投标人对本
    项目的承诺是其应答里最长的免费保修期；同页并存基础期限（"满足招标要求的
    1年"）、部件期限（"激光头质保2年"）与合计口径（"总计36个月"/"基线+延长"）时，
    承诺带（语境分不劣于最优 2 分内）取最长。带外低分值（偏离表/旧合同通用
    条款）不参与，防历史条款抢值。多值分歧整段留痕（可审计、可复算）。
    """
    if not cands:
        return None, ""
    best_score = max(c[3] for c in cands)
    band = [c for c in cands if c[3] >= best_score - 2]
    best = max(band, key=lambda c: (c[0], c[3]))
    value, snippet = best[0], best[1]
    distinct = sorted({c[0] for c in cands}, reverse=True)
    if len(distinct) > 1:
        alts = "、".join(f"{v}（{s[:16]}）" for v, s, _p, _sc in cands[:4])
        snippet = f"{snippet}｜多值分歧：{alts}，取承诺带内最长 {value}"
    return value, snippet


def _extract_warranty_months(
    text: str, window: str | None = None, fulltext: str | None = None
) -> tuple[Decimal | None, str]:
    """投标人质保期承诺（统一换算月）。窗口/全文/语料三级语义同 _extract_response_hours。

    取值按 _pick_warranty_value：语境最优带内取最长承诺（应答章节是投标人对本
    项的正式承诺，短期限多是基线/部件期限）。基线+延长句（"1年质保期基础上额外
    延长24个月"）合计为总额后参与比较。
    """
    text_n = _norm_value_text(text)
    window_n = _norm_value_text(window)
    full_n = _norm_value_text(fulltext)
    extra = (_RE_WARRANTY_EXTRA, _months_from_extra_match)
    window_cands = _scan_value(window_n, _RE_WARRANTY_LABELED, _RE_WARRANTY,
                               _months_from_match, _RE_WARRANTY_ANCHOR,
                               extra=extra) if window_n.strip() else []
    if window_cands:
        return _pick_warranty_value(window_cands)
    cands = _scan_value(text_n, _RE_WARRANTY_LABELED, _RE_WARRANTY, _months_from_match,
                        _RE_WARRANTY_ANCHOR, extra=extra)
    if not cands and full_n and full_n != text_n:
        cands = _scan_value(full_n, _RE_WARRANTY_LABELED, _RE_WARRANTY, _months_from_match,
                            _RE_WARRANTY_ANCHOR, extra=extra)
    return _pick_warranty_value(cands)


def value_anchor_snippets(
    field: str, text: str, *, radius: int = 160, limit: int = 6
) -> list[str]:
    """锚词预筛出的候选段（包A 残差 LLM 输入）：纯文本切片，零 OCR/零读页图。

    以承诺锚词命中点为中心取 ±radius 字符并合并重叠区间，最多 limit 段——
    供 LLM 在"正则解析不出但语境确实存在"的格子里抽值（调用方另做逐字引文
    与数值复算校验）。
    """
    if not text:
        return []
    anchor = _RE_HOURS_ANCHOR if field == "response_hours" else _RE_WARRANTY_ANCHOR
    spans: list[list[int]] = []
    for m in anchor.finditer(text):
        start = max(0, m.start() - radius)
        end = min(len(text), m.end() + radius)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            if len(spans) >= limit:
                break
            spans.append([start, end])
    return [text[lo:hi].strip() for lo, hi in spans if text[lo:hi].strip()]


def _deviation_table_region(text: str) -> tuple[str, str] | None:
    """定位真实技术偏离表区间（表标题之后到注脚/下一章节），防目录页中毒。

    2026-11-16 run 119 实证：旧实现取"偏离表"**首个**标题命中（常落在目录
    "2.4 …… 25"或规则引文《2.4 技术偏离表》）+ 4000 字数字行启发式，窗口里
    全是目录/引文行 → 缺失0/负偏离0 → 满分误判（人工对纳德实扣 11 条负偏离）。
    现按**状态词密度**选区间：真实表的行状态列每行恰有一个
    无偏离/正偏离/负偏离，目录与规则引文区域密度为 0。
    """
    best: tuple[tuple[int, int], str, str] | None = None
    for m in _RE_DEV_SECTION.finditer(text):
        region = _bounded_deviation_region(text, m.end())
        if not region.strip():
            continue
        tokens = len(_RE_DEV_STATUS_TOKEN.findall(
            "\n".join(ln for ln in region.splitlines() if not _RE_DEV_INSTRUCTION.search(ln))
        ))
        # 标题带"技术"的候选优先（规则原文指向《技术偏离表》，不是商务偏离表）；
        # 同级按状态词密度取最大——目录/规则引文候选密度为 0。注意不要按
        # "下一标题"截断：真实表每页页眉重复"2.4 商务技术偏离表"，会把区域
        # 砍到首页（run 119 实证 24 行/0 负偏离的假象）。
        rank = (2 if "技术偏离表" in m.group() else 1, tokens)
        if best is None or rank > best[0]:
            best = (rank, region, region[:160])
    if best is None or best[0][1] <= 0:
        return None
    return best[1], best[2]


def _bounded_deviation_region(text: str, start: int) -> str:
    """表标题之后到"注："表尾脚注为止（上限 120000 字符）。

    只认"注："脚注为边界——表格单元格的换行文本会伪装成章节标题（"3.1 验收前
    需要获得…"、"2.3 性能指标"），行形/节号启发式都会被撞（run 119 实证）；
    真实偏离表以"注：…填写本表…"类脚注收尾，后段逐产品响应表靠该边界排除。
    无注脚的表退化为截到上限，由多候选取最大密度与说明行过滤兜底。
    """
    out: list[str] = []
    used = 0
    for ln in text[start:].splitlines(keepends=True):
        if used > 120_000:
            break
        if ln.strip() and _RE_DEV_STOP_NOTE.match(ln):
            break
        out.append(ln)
        used += len(ln)
    return "".join(out)


def _extract_deviation_counts(text: str) -> tuple[dict | None, str]:
    """技术偏离表行状态计数（G9 扣分制）。定位不到可判读的表 → (None, "")。

    行状态按"偏离说明"列词判读（无偏离/正偏离/负偏离，每行恰一词）；
    说明/规则行（"每缺失一条扣两分"、"注：…"、"…视为负偏离"）不计；
    响应列写明未提供/未响应/未填写且无状态词的行按缺失计（每条扣缺失率）。
    同行同时命中缺失词与负偏离按负偏离计（扣率取小者，与人工口径一致）。
    """
    located = _deviation_table_region(text)
    if located is None:
        return None, ""
    region, snippet = located
    kept = [ln for ln in region.splitlines() if not _RE_DEV_INSTRUCTION.search(ln)]
    status_lines = [ln for ln in kept if _RE_DEV_STATUS_TOKEN.search(ln)]
    # 形态分流：状态词带管道符=单行表格（一行一格）；否则=多行抽取（一格一行）
    pipe_mode = any(re.search(r"[|｜]", ln) for ln in status_lines)
    total = neg = missing = 0
    if pipe_mode:
        for ln in kept:
            if _RE_DEV_STATUS_TOKEN.search(ln):
                total += 1
                if "负偏离" in ln:
                    neg += 1
            elif _RE_DEV_MISSING.search(ln):
                total += 1
                missing += 1
    else:
        # 多行抽取：以"序号独行"与"状态词行"双锚点切行块，防止缺失行并入下一块；
        # 行块分类仍以状态词行为主导（同一行块的缺失词按状态词行的口径不重复计）
        chunks: list[str] = []
        cur: list[str] = []
        for ln in kept:
            if re.match(r"^\s*\d+\s*$", ln) and cur:
                chunks.append("\n".join(cur))
                cur = []
            cur.append(ln)
            if _RE_DEV_STATUS_TOKEN.search(ln):
                chunks.append("\n".join(cur))
                cur = []
        if cur:
            chunks.append("\n".join(cur))
        for chunk in chunks:
            if _RE_DEV_STATUS_TOKEN.search(chunk):
                total += 1
                if "负偏离" in chunk:
                    neg += 1
            elif _RE_DEV_MISSING.search(chunk):
                total += 1
                missing += 1
    if total == 0:
        return None, ""
    return {"total": total, "negative": neg, "missing": missing}, snippet


def _extract_deviation_counts_from_pages(
    pages: list[tuple[int, str]],
) -> tuple[dict | None, str, list[int]]:
    """按页版偏离计数（2026-11-18 确定性事实源）：(counts|None, snippet, 区间页码)。

    页码锚 = snippet 跨越的页（供事实供给层合成原页证据）；定位不到表时页码为空。
    """
    offsets: list[tuple[int, int, int]] = []
    segs: list[str] = []
    pos = 0
    for pno, text in pages or []:
        t = text or ""
        offsets.append((pos, pos + len(t), int(pno)))
        segs.append(t)
        pos += len(t) + 1
    full = "\n".join(segs)
    counts, snippet = _extract_deviation_counts(full)
    if counts is None:
        return None, "", []
    region_pages: list[int] = []
    if snippet:
        start = full.find(snippet)
        end = start + len(snippet) if start >= 0 else -1
        if start >= 0:
            for lo, hi, pno in offsets:
                if hi > start and lo < end:
                    region_pages.append(pno)
    return counts, snippet, region_pages


def _q2(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"))


def score_deviation_deduct_table(
    criterion: dict, params: dict, facts: BidFacts
) -> CountResult:
    """偏离表/清单逐条扣分（G9：缺失每条扣 N、负偏离每条扣 M，单项 0-20）。"""
    try:
        per_missing = Decimal(str(params.get("per_missing") or 0))
        per_negative = Decimal(str(params.get("per_negative") or 0))
    except Exception:  # noqa: BLE001
        return CountResult(
            Decimal(0), "偏离扣分参数非法（非数字）", True, unresolved="field_missing"
        )
    max_score = criterion.get("max_score")
    verified = criterion.get("verified_facts") or {}
    if str(params.get("field") or "") == "certificates":
        # "缺一个扣 N 分，最高 M 分"（第三方计量检校证书等）：按**有效证书份数**
        # 计分 = min(满分, N × 份数)，与偏离表行数无关。证书为扫描件/未检出时
        # 不冒充满分也不冒充 0 结论——unresolved 显式记 0 分并注明依据
        # （run 119 c31 实证：旧口径套偏离表行数全员满分误判，人工 0/4/1.5/0）。
        supplied_certs = verified.get("certificates") if isinstance(verified, dict) else None
        cert_count = (len(supplied_certs) if supplied_certs is not None
                      else len(getattr(facts, "certificates", None) or []))
        if cert_count <= 0:
            return CountResult(
                Decimal(0),
                f"未检出有效证书（未见相关材料与描述），按 0 分计入"
                f"（缺一个扣 {per_missing} 分，最高 {max_score} 分）",
                True, unresolved="no_facts",
            )
        score = min(Decimal(str(max_score or 0)), per_missing * cert_count)
        return CountResult(
            score,
            f"有效证书 {cert_count} 份 × 每份 {_q2(per_missing)} 分 = {_q2(score)}"
            f"（缺一个扣 {_q2(per_missing)} 分口径，最高 {max_score} 分）",
            conflict=True,
        )
    supplied = verified.get("deviation_counts") if isinstance(verified, dict) else None
    if isinstance(supplied, dict):
        # LLM 逐页核验的偏离表事实优先（托管路径）。
        try:
            values = {key: Decimal(str(supplied[key])) for key in ("total", "missing", "negative")}
            if any(not value.is_finite() or value != value.to_integral_value() for value in values.values()):
                raise ValueError("deviation counts must be integers")
            counts = {key: int(value) for key, value in values.items()}
            if any(value < 0 for value in counts.values()) or counts["missing"] + counts["negative"] > counts["total"]:
                raise ValueError("invalid deviation counts")
            snippet = "AI 已逐页核验的偏离表事实"
        except (KeyError, ValueError, TypeError, ArithmeticError):
            return CountResult(Decimal(0), "已核验偏离表事实结构非法", True, unresolved="no_facts")
    else:
        # P0-4（测试10 run113）：托管路径 verified_facts 存在但未供 deviation_counts
        # 时不得清空确定性计数——旧短路（verified_facts 非 None 即整表作废）把
        # 技术指标符合性（20 分扣分制）整格打成 no_facts→0。确定性偏离表计数
        # （_extract_deviation_counts）兜底，LLM 供了核验值才让位。
        counts, snippet = _extract_deviation_counts(facts.text or "")
    if counts is None:
        return CountResult(
            Decimal(0),
            "未在投标文件中定位到技术偏离表，无法逐条扣分（未见相关材料与描述，按 0 分计入）",
            True, unresolved="no_facts",
        )
    deduct = per_missing * counts["missing"] + per_negative * counts["negative"]
    if max_score is not None:
        deduct = min(deduct, Decimal(str(max_score)))
    score = max(Decimal(0), Decimal(str(max_score or 0)) - deduct)
    return CountResult(
        score,
        f"偏离表 {counts['total']} 行：缺失 {counts['missing']}×{per_missing} + "
        f"负偏离 {counts['negative']}×{per_negative} = 扣 {_q2(deduct)} → {score}；"
        f"窗口片段：{snippet[:60]}",
        conflict=True,  # 行状态是启发式判读 → conflict_flagged 供人工复核
    )


def score_value_tier(
    criterion: dict, params: dict, facts: BidFacts
) -> CountResult:
    """连续值→分值档位（G10：响应时间档 10 文件、质保年限档）。"""
    field = str(params.get("field") or "")
    try:
        tiers = list(params.get("tiers") or [])
    except Exception:  # noqa: BLE001
        tiers = []
    if not tiers or field not in ("response_hours", "warranty_months"):
        return CountResult(
            Decimal(0), f"值档位参数不完备（field={field!r}）", True,
            unresolved="field_missing",
        )
    # 窗口文本（索引指针/承诺章节解析）优先——criterion 由 scoring_service 注入
    # value_window_text（2026-11-02 run77：偏离表"8小时"首匹配抢掉承诺函"4小时"）
    _window = criterion.get("value_window_text") if isinstance(criterion, dict) else None
    # 全文语料（包A）：服务层注入的该家全文文本层（source=='text' 页），第三级兜底
    _corpus = criterion.get("fulltext_corpus") if isinstance(criterion, dict) else None
    # 细则原文（B1）：驱动规则句排除与规则主语加权；档位不命中时引「其他不得分」款
    _rule = None
    if isinstance(criterion, dict):
        _rule = str(criterion.get("description") or criterion.get("source_quote") or "") or None
    verified = criterion.get("verified_facts") or {}
    value, snippet = None, ""
    if verified.get(field) is not None:
        # 模型已核验的值优先（证据契约不变）；核验值缺席/非法时**必须**落到
        # 确定性抽取——旧实现 "verified_facts 非 None 即整段跳过抽取" 把快路径
        # 托管 dict（{"inventory": …}，永远没有该字段）短路成恒 no_facts→0
        # （2026-11-19 测试4/5/7/9 response_hours 全列落零的根因，包A 修复；
        # 与 P0-4 偏离表计数"核验值缺席时确定性兜底"同款语义）。
        try:
            value = Decimal(str(verified.get(field)))
            if not value.is_finite() or value < 0:
                raise ValueError("invalid verified value")
            snippet = "AI 已逐页核验的承诺值"
        except (ValueError, TypeError, ArithmeticError):
            value, snippet = None, ""
    if value is None:
        if field == "response_hours":
            value, snippet = _extract_response_hours(
                facts.text or "", window=_window, fulltext=_corpus, rule_text=_rule)
        else:
            value, snippet = _extract_warranty_months(
                facts.text or "", window=_window, fulltext=_corpus)
    if value is None:
        return CountResult(
            Decimal(0),
            f"未在投标文件中抽取到 {field} 的承诺值"
            f"（抽取未果，按 0 分计入，不构成不符合结论）",
            True, unresolved="no_facts",
        )
    best: Decimal | None = None
    for t in tiers:
        try:
            score_t = Decimal(str(t.get("score")))
            lo = t.get("min_value")
            hi = t.get("max_value")
            if lo is not None and value < Decimal(str(lo)):
                continue
            if hi is not None and value > Decimal(str(hi)):
                continue
        except Exception:  # noqa: BLE001
            continue
        if best is None or score_t > best:
            best = score_t
    if best is None:
        # B1：档位不命中且细则明示「其他不得分」→ 确定性 0 引该款
        #（免 conflict 转人工；run261 恒朴/德勤 8 小时承诺实证）。
        m_zero = _RE_OTHER_NO_SCORE.search(_rule or "")
        if m_zero:
            return CountResult(
                Decimal(0),
                f"抽取到 {field}={value}（依据：{snippet[:40]}），不落入任何档位"
                f"；按细则「{m_zero.group(0).strip()}」计 0 分",
                False, zero_reason="rule_zero",
            )
        return CountResult(
            Decimal(0),
            f"抽取到 {field}={value}（依据：{snippet[:40]}），但不落入任何档位 → 0 分",
            conflict=True,
        )
    return CountResult(
        best,
        f"{field}={value}（依据：{snippet[:40]}）命中档位 → {best} 分",
        conflict=True,  # 承诺值为文本启发式抽取 → 人工复核
    )


def score_value_linear(
    criterion: dict, params: dict, facts: BidFacts
) -> CountResult:
    """线性步进计分（G10 质保档："满足 1 年以外每增 12 个月 +1 分，封顶 2"）。

    params: {field, base, step, per, cap}——base/step/per/cap 全部来自项目细则原文。
    """
    field = str(params.get("field") or "")
    try:
        base = Decimal(str(params.get("base") or 0))
        step = Decimal(str(params.get("step") or 0))
        per = Decimal(str(params.get("per") or 0))
        cap = (
            Decimal(str(params.get("cap")))
            if params.get("cap") is not None else None
        )
    except Exception:  # noqa: BLE001
        return CountResult(
            Decimal(0), "线性计分参数非法（非数字）", True, unresolved="field_missing"
        )
    if step <= 0 or per <= 0 or field not in ("response_hours", "warranty_months"):
        return CountResult(
            Decimal(0), f"线性计分参数不完备（field={field!r}）", True,
            unresolved="field_missing",
        )
    _window = criterion.get("value_window_text") if isinstance(criterion, dict) else None
    _corpus = criterion.get("fulltext_corpus") if isinstance(criterion, dict) else None
    verified = criterion.get("verified_facts") or {}
    value, snippet = None, ""
    if verified.get(field) is not None:
        # 核验值优先、缺席时确定性抽取兜底（包A，语义同 score_value_tier）
        try:
            value = Decimal(str(verified.get(field)))
            if not value.is_finite() or value < 0:
                raise ValueError("invalid verified value")
            snippet = "AI 已逐页核验的承诺值"
        except (ValueError, TypeError, ArithmeticError):
            value, snippet = None, ""
    if value is None:
        if field == "warranty_months":
            value, snippet = _extract_warranty_months(
                facts.text or "", window=_window, fulltext=_corpus)
        else:
            value, snippet = _extract_response_hours(
                facts.text or "", window=_window, fulltext=_corpus)
    if value is None:
        return CountResult(
            Decimal(0),
            f"未在投标文件中抽取到 {field} 的承诺值"
            f"（抽取未果，按 0 分计入，不构成不符合结论）",
            True, unresolved="no_facts",
        )
    steps = max(Decimal(0), (value - base) / step)
    score = (steps * per).to_integral_value(rounding="ROUND_FLOOR")
    if cap is not None:
        score = min(score, cap)
    score = max(Decimal(0), score)
    return CountResult(
        score,
        f"{field}={value}（依据：{snippet[:40]}），基线 {base} 每 {step} 计 {per} 分"
        f"封顶 {cap} → {score}",
        conflict=True,
    )


def score_attribute_tier(
    criterion: dict, params: dict, facts: BidFacts
) -> CountResult:
    """属性分档计数（G7/G8：16 文件 22 条）——每个对象命中满足的最高档，Σ 封顶。

    params: {attr: years|title|cert_name|count, tiers: [{min|level|match, score}]}
    事实源：cert_name/count → facts.certificates（现网可用）；
    years/title → facts.person_attributes（结构化人员表抽取，缺则 no_facts 不猜测）。
    """
    attr = str(params.get("attr") or "years")
    try:
        tiers = list(params.get("tiers") or [])
    except Exception:  # noqa: BLE001
        tiers = []
    if not tiers:
        return CountResult(
            Decimal(0), "属性分档参数缺 tiers", True, unresolved="field_missing"
        )
    max_score = criterion.get("max_score")

    if attr in ("cert_name", "count", "cert_level"):
        objects: list[str] = list(facts.certificates or [])
        if not objects:
            return CountResult(
                Decimal(0), "未在证书表/正文中抽取到证书清单（未见相关材料与描述，按 0 分计入）",
                True, unresolved="no_facts",
            )
        objects = _managed_certificate_subset(criterion, objects)
        # 证书背书三态（2026-12-01 宽口径 R1）：证书清单/声称即「有描述」→ 计入；
        # False（未见背书页）/None（背书页不可读/未绑上）只作材料完整度标注。
        _backing = criterion.get("cert_backing") or {}
        _unbacked = 0
        _unverified = 0
        if _backing:
            for obj in objects:
                state = _backing.get(normalize_cert(str(obj)))
                if state is False:
                    _unbacked += 1
                elif state is None:
                    _unverified += 1
        total = Decimal(0)
        detail_parts: list[str] = []
        for obj in objects:
            best: Decimal | None = None
            for t in tiers:
                try:
                    score_t = Decimal(str(t.get("score")))
                except Exception:  # noqa: BLE001
                    continue
                # match_any（R0 cert_level 档："三级及以上"→["一级","二级","三级"]）
                # 等级词是中文专名，对原始名与归一名双向包含匹配；match 单键语义不变。
                cands = [str(t.get("match") or "")] + [
                    str(x) for x in (t.get("match_any") or [])
                ]
                hit = False
                for m in cands:
                    if not m:
                        continue
                    nm = normalize_cert(m)
                    if (nm and nm in normalize_cert(obj)) or (m in str(obj)):
                        hit = True
                        break
                if hit:
                    if best is None or score_t > best:
                        best = score_t
                elif attr == "count" and not any(cands):
                    if best is None or score_t > best:
                        best = score_t
            if best is not None:
                total += best
                detail_parts.append(f"{obj}→{best}")
        if max_score is not None:
            total = min(total, Decimal(str(max_score)))
        if not detail_parts:
            return CountResult(
                Decimal(0),
                f"证书 {len(objects)} 项均不命中任何分档（tiers 按名称匹配），0 分",
                True,
            )
        _note = ""
        if _unbacked:
            _note += f"（{_unbacked} 本未见背书页，按证书清单计入）"
        if _unverified:
            _note += f"（{_unverified} 本背书页不可读，按描述计入）"
        return CountResult(
            total, "；".join(detail_parts) + f"，合计 {total}{_note}", True,
            unverified_counted=_unbacked + _unverified,
        )

    # years / title：人员属性表（facts.person_attributes，表解析/LLM 填充）
    attrs = list(getattr(facts, "person_attributes", None) or [])
    if not attrs:
        return CountResult(
            Decimal(0),
            "人员属性表未抽取到（年限/职称未见相关材料与描述），按 0 分计入",
            True, unresolved="no_facts",
        )
    total = Decimal(0)
    detail_parts = []
    _all_scores = []
    for t in tiers:
        try:
            _all_scores.append(Decimal(str(t.get("score"))))
        except Exception:  # noqa: BLE001
            continue
    _low = min(_all_scores) if _all_scores else None
    for person in attrs:
        best = None
        for t in tiers:
            try:
                score_t = Decimal(str(t.get("score")))
            except Exception:  # noqa: BLE001
                continue
            ok = False
            if attr == "years" and t.get("min") is not None:
                try:
                    years = person.get("years")
                    if years is not None and Decimal(str(years)) >= Decimal(str(t["min"])):
                        ok = True
                except Exception:  # noqa: BLE001
                    ok = False
            elif attr == "title" and t.get("level"):
                if str(t["level"]) in str(person.get("title") or ""):
                    ok = True
            if ok and (best is None or score_t > best):
                best = score_t
        if best is not None:
            total += best
            detail_parts.append(f"{person.get('name', '?')}→{best}")
        else:
            # 宽口径 R3（2026-12-01）：年限/职称**未载明**（无法确认）→ 按最低档
            # 计入（沿用 _leader_experience_score 先例，不确定时偏向给分）；载明了
            # 但不命中任何档 → 规则结论 0（未命中档位）。
            _unknown = (
                (attr == "years" and person.get("years") is None)
                or (attr == "title" and not str(person.get("title") or "").strip())
            )
            if _unknown and _low is not None:
                total += _low
                detail_parts.append(
                    f"{person.get('name', '?')}→"
                    f"{'年限' if attr == 'years' else '职称'}未载明，按最低档计入 {_low}"
                )
            else:
                detail_parts.append(f"{person.get('name', '?')}→未命中档位")
    if max_score is not None:
        total = min(total, Decimal(str(max_score)))
    return CountResult(total, "；".join(detail_parts) + f"，合计 {total}", False)


# 中文基数词（分档计数"两项得1分"句式用）
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
# 分档计数："（ISO三体系）两项得1分，三项得2分" / "提供2项得1分，3项得2分"
# 容忍"三项得得2分"（原文/OCR 双得，run 59 T5.2 实证）——得(得)* 允许重复与断行。
# 量词含 条/台/套/人/份/种（利群 p123"一条自动化生产线得2分、两条得3分"实证：
# 旧量词表漏"条"→多档形态整档蒸发）
_RE_COUNT_TIER = re.compile(
    r"(一|二|两|三|四|五|六|七|八|九|十|\d+)\s*(?:项|个|本|张|类|条|台|套|人|份|种)"
    r"[^得。；]{0,16}?得(?:\s*得)*\s*(\d+(?:\.\d+)?)\s*分"
)


def score_count_tier(criterion: dict, params: dict, facts: BidFacts) -> CountResult:
    """分档计数（P3："ISO体系认证两项得1分，三项得2分"）——按对象计数命中最高档。

    params: {field: certificates|performance, tiers: [{min_count, score}]}
    与 score_count 的 per_item×count 不同：分数不是线性，而是"计数落在哪个区间"。
    只认编译期已结构化的 tiers（来自规则原文），不猜档位。
    """
    field = str(params.get("field") or "certificates")
    try:
        tiers = list(params.get("tiers") or [])
    except Exception:  # noqa: BLE001
        tiers = []
    if not tiers:
        return CountResult(
            Decimal(0), "分档计数参数缺 tiers", True, unresolved="field_missing"
        )
    max_score = criterion.get("max_score")
    _unbacked = 0
    conflict_unverified = False
    verified_cases = criterion.get("verified_cases")
    person_scope = str(params.get("person_scope") or "")

    if person_scope or (field == "performance" and verified_cases is not None):
        # 人员级/逐案例分档：数的是经验案例，不是公司合同金额条数
        # （测试4 c24：2/4 个信息系统项目实施经验 → 1/2 分）。
        cases = list(verified_cases or [])
        if person_scope and verified_cases is None:
            return CountResult(
                Decimal(0), "人员级分档缺少逐案例核验结果", True,
                unresolved="no_facts",
            )
        if not cases and person_scope:
            return CountResult(
                Decimal(0), "人员经验案例为 0（未见相关材料与描述，分档计数按 0 分计入）",
                True, unresolved="no_facts",
            )
        n = len(cases)
    elif field == "performance":
        amounts = list(getattr(facts, "performance_amounts", None) or [])
        if not amounts:
            return CountResult(
                Decimal(0), "未抽取到业绩清单（未见相关材料与描述，分档计数按 0 分计入）",
                True, unresolved="no_facts",
            )
        n = len(amounts)
    else:
        certs = list(facts.certificates or [])
        _rule = " ".join(str(criterion.get(k) or "") for k in (
            "name", "description", "source_quote", "required_evidence"))
        # 云平台证书常登记在人员表（运维团队成员的 ACP/HCIP 等），公司证书清单
        # 里没有；规则点名云平台时合并 person_attributes.certs（测试4 c16）。
        if re.search(r"云平台", _rule):
            for person in getattr(facts, "person_attributes", None) or []:
                for cert in person.get("certs") or []:
                    if cert not in certs:
                        certs.append(cert)
        if not certs:
            return CountResult(
                Decimal(0), "未抽取到证书清单（未见相关材料与描述，分档计数按 0 分计入）",
                True, unresolved="no_facts",
            )
        certs = _managed_certificate_subset(criterion, certs)
        family = str(params.get("cert_family") or "")
        if not family:
            if re.search(r"云平台[^。；]{0,30}(?:产品)?(?:认证|证书)|云平台开发或运维经验",
                         _rule):
                family = "cloud"
        if family:
            certs = [c for c in certs if _cert_family_match(str(c), family)]
        # 证书背书三态（2026-12-01 宽口径 R1）：证书清单/声称即「有描述」→ 计入；
        # False（未见背书页）/None（背书页不可读/未绑上）只作材料完整度标注，
        # 不再剔除（细则「未提供不得分」按描述算已提供）。
        _backing = criterion.get("cert_backing") or {}
        if _backing:
            _unbacked = 0
            _unverified = 0
            for name in certs:
                state = _backing.get(normalize_cert(str(name)))
                if state is False:
                    _unbacked += 1
                elif state is None:
                    _unverified += 1
            conflict_unverified = bool(_unbacked or _unverified)
        else:
            _unbacked = 0
            _unverified = 0
            conflict_unverified = False
        n = len(certs)

    best: Decimal | None = None
    best_min = None
    for t in tiers:
        try:
            min_c = int(t.get("min_count"))
            score_t = Decimal(str(t.get("score")))
        except Exception:  # noqa: BLE001
            continue
        if n >= min_c and (best is None or score_t > best):
            best = score_t
            best_min = min_c
    if best is None:
        return CountResult(
            Decimal(0), f"计数 {n} 项不满足任何分档（tiers 按 min_count 匹配），0 分",
            conflict=True,
        )
    if max_score is not None:
        best = min(best, Decimal(str(max_score)))
    _note = ""
    if _unbacked:
        _note += f"（{_unbacked} 本未见背书页，按证书清单计入）"
    if _unverified:
        _note += f"（{_unverified} 本背书页不可读，按描述计入）"
    return CountResult(
        best,
        f"计数 {n} 项命中「≥{best_min} 项」档 → {best} 分{_note}",
        conflict=True,  # 计数来自 facts 抽取 → 落材料完整度清单
        unverified_counted=_unbacked + _unverified,
    )
