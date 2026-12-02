"""投标事实抽取：从投标文件文本中确定性地提取评分所需事实。

MVP 用确定性正则（对结构化程度较高的标书命中率足够，且全程可复算）；
真实场景的长尾格式后续接 LLM 两段式抽取——抽取接口不变，只换实现。

设计约束：这里抽出的只是"事实"（报价是多少、业绩有几个），**判定**由
objective/primitives 做；事实与判定分离才能保证"客观分可复算一致"。
"""
from __future__ import annotations

import decimal
import re
from dataclasses import dataclass, field
from decimal import Decimal

_UPPER_DIGITS = {"零": 0, "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6, "柒": 7, "捌": 8, "玖": 9}
_RUN_UPPER = re.compile(r"[零壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元整角分]{4,}")
# 行首：前导分隔符* + 可选编号 + 后随分隔符*。
# 兼容 "1 某项目" / "1. 某项目" / "1、某项目" / "（1）某项目" / "| 1 | 某项目"。
_RE_PRICE_TOTAL_ROW = re.compile(
    r"投标总价\s*[：:（(]*(?:大写|小写)?[）)]?\s*[|｜]?\s*([\d,，]+(?:\.\d+)?)\s*(万\s*元)?"
)
# 尾缀"万"=万元缩写（¥179.67万 → 1796700）；"万套/万人/万台"等数量词不算
_RE_PRICE_SYMBOL = re.compile(r"[¥￥]\s*([\d,，]+(?:\.\d+)?)\s*(万(?![套人份次台件]))?")
_RE_PRICE_TOTAL_CN = re.compile(r"投标总价人民币([零壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元整]+)")
# 分项/报价表合计（2026-11-24 R45-A 锚定重做）：旧版取全文**第一个裸"合计"行**，
# 会命中标书里其它表格的合计——测试6 实证海晟抽到 698,010、小河流 4,896.28
# （真值≈179.67万/180万），测试2 安保 1.00（数量列）、集服 353,222.23（部分年度
# 不含税小计），假矛盾经 _check_math 挂到"最高限价"条款升为"建议否决"（误否决）。
# 现改为章节锚点窗口 + 行级匹配；歧义不猜 → None；无锚点退化为弱语境标签行。
# 正则全部行级 + 有界量词（沿 _RE_ITEM_LINE 的防灾难性回溯教训，勿改回 finditer 嵌套量词）。
_RE_ITEMS_ANCHOR = re.compile(r"分项报价表|投标分项报价表|开标一览表|报价一览表|价格一览表")
_RE_ITEMS_TOTAL_ROW = re.compile(
    r"^\s*[|｜]?\s*(?:合计|总计|投标总价)\s*[|｜]?\s*([\d,，]+(?:\.\d+)?)\s*(万\s*元)?"
)
# 弱语境标签（无锚点时的唯一退路）：标签词自带语境，不是裸"合计"
# 单位兼容"万元"（R47 单位纠察：分项表以万元计旧正则漏换算 → 假"分项合计不一致"）
_RE_ITEMS_TOTAL_LABEL = re.compile(
    r"^\s*[|｜]?\s*(?:分项合计|合计金额|总计金额)\s*[|｜]?\s*([\d,，]+(?:\.\d+)?)\s*(万\s*元)?", re.M
)
# 同行出现数量/单位列头词 → 该"合计"是数量合计不是金额合计
_RE_ITEMS_QTY_WORDS = re.compile(r"数量|单位|台|套|个")
# 业绩行（行级匹配）：占有量词消除灾难性回溯。
# 旧版 `[|｜、.．\s）)]* … \s*`（前缀字符类与相邻空白量词重叠）+ 全文本 finditer，
# 在 PaddleOCR-VL 输出的长表格行上产生指数级回溯（2026-10-15 实证：单次 scan
# 满载 CPU 20+ 分钟不返回）。修复：①字符类合并且用 *+ 占有（不回溯）；
# ②按行 re.match（行文本短，回溯空间受限）。
_RE_ITEM_LINE = re.compile(
    r"^[\s|｜、.．)）]*+(?:[（(]?\d{1,3}[）)]?)?[\s|｜、.．)）]*+"
    r"(.{2,60}?)[\s|｜]++([\d,，]+(?:\.\d+)?)[\s|｜]++(\d{4})\s*年"
)
# 注册资本（阶段 2 补强，2026-10-30）：
# - 标签与数字间允许连接字 为/计/系/共（真实营业执照/投标声明常见形态）；
# - 单位支持「元」（值即元，不乘 10000）与「万 元」空格变体（OCR 拆字）；
# - 允许数字后跟「整」（金额大写习惯）。
# 宁缺勿错：不做中文大写数字（壹仟万…），不从「营业执照」标题邻近推断。
# 首个 .search 命中语义不变（万元 ×10000；纯元不换算）。
_RE_CAPITAL = re.compile(
    r"注册资本[：:为计系共]*人民币?([\d,，]+(?:\.\d+)?)\s*(万\s*元|元)(整)?"
)
# 证书行（行级匹配）：与 _RE_ITEM_LINE 同理——占有量词消除回溯
# （原 _ROW_PREFIX 版本在诚道 25 万字符文本上满载 CPU 不返回，2026-10-15）。
# 2026-10-21 重做：OCR 后证书文本形态是"ISO/IEC 20000-1:2018""GB/T19001-2016/
# ISO9001:2015""信息技术服务管理体系认 证证书"（空格插进词中间），旧正则要求
# ISO/CMMI 出现在行首，全部匹配不上 → 有证书也计 0。改为"语境 + 词素"提取：
# 行内出现 ISO/CMMI 词素或中文证书名，且行（或相邻行）带证书语境才计入；
# 入库直接存归一键（ISO9001/ISO27001/ISO20000/CMMI），天然去重。
_CERT_ZH_KEYS: tuple[tuple[str, str], ...] = (
    ("质量管理体系认证证书", "ISO9001"),
    ("信息安全管理体系认证证书", "ISO27001"),
    ("信息技术服务管理体系认证证书", "ISO20000"),
    ("质量管理体系认证", "ISO9001"),
    ("信息安全管理体系认证", "ISO27001"),
    ("信息技术服务管理体系认证", "ISO20000"),
    ("质量管理体系符合", "ISO9001"),
    ("信息安全管理体系符合", "ISO27001"),
    ("信息技术服务管理体系符合", "ISO20000"),
    # B3: OCR 变体（空格插进词中间、简称）
    ("质量管理体系", "ISO9001"),
    ("信息安全管理体系", "ISO27001"),
    ("信息技术服务管理体系", "ISO20000"),
    ("IT服务管理体系", "ISO20000"),
    ("ITSS", "ISO20000"),
    # 环境/职业健康安全体系（2026-12-02 测试8 执锐 c22）：与
    # objective._CERT_ZH_MAP 同口径，旧表缺这两族致三体系只认出两项。
    ("环境管理体系", "ISO14001"),
    ("职业健康安全管理体系", "ISO45001"),
    ("职业健康安全管理", "ISO45001"),
    ("环境管理体系认证", "ISO14001"),
    ("职业健康安全管理体系认证", "ISO45001"),
)
_RE_CERT_CONTEXT = re.compile(r"证书|认证|体系|有效期|编号|CMMI|CSMM|能力成熟度|评估证书|成熟度|评估机构")
_RE_ISO_TOKEN = re.compile(r"ISO(?:\s?/?\s?IEC)?\s?(\d{4,5})")
_RE_CMMI_TOKEN = re.compile(r"CMMI\s?[1-5]?\s?级?|CSMM|能力成熟度", re.I)
# 证书行里的证书编号/有效期（用于把名称与编号切开）
_RE_CERT_TAIL = re.compile(r"\s+[A-Z][A-Za-z]{1,8}[-–]\d|\s+\d{4}\s*年")
_RE_CERT_CLAIM = re.compile(r"已通过\s*((?:ISO\s?\d+|CMMI\s?\d?|CSMM|能力成熟度)[^，。；；()（）]{0,30})")
_RE_QUAL_CERT = re.compile(r"信息系统集成及服务资质")
# 保证金：否定语境不算已缴纳（"未缴纳/无需缴纳"不得因含"缴纳"而命中）
_RE_GUARANTEE = re.compile(r"(?<![未无需不予])缴纳\s*投标\s*保证金")
_RE_WAN_UNIT = re.compile(r"万元")


def parse_upper_amount(text: str) -> Decimal | None:
    """大写金额 → Decimal。

    "柒佰陆拾万元整" → 7,600,000；"柒佰零伍万元整" → 7,050,000；
    "壹万贰仟叁佰肆拾伍元陆角柒分" → 12,345.67（角/分按小数处理，不丢精度）。
    """
    m = _RUN_UPPER.search(text)
    if not m:
        return None
    run = m.group(0)
    # 角/分单独处理（1 角 = 0.1 元，1 分 = 0.01 元），整数部分在 元/圆 处截断
    fraction = Decimal(0)
    fm = re.search(r"[圆元]?(?:([零壹贰叁肆伍陆柒捌玖])角)?(?:([零壹贰叁肆伍陆柒捌玖])分)?[整]?$", run)
    if fm and (fm.group(1) or fm.group(2)):
        if fm.group(1):
            fraction += Decimal(_UPPER_DIGITS.get(fm.group(1), 0)) / 10
        if fm.group(2):
            fraction += Decimal(_UPPER_DIGITS.get(fm.group(2), 0)) / 100
    integer_part = re.split(r"[圆元]", run)[0]
    run = integer_part
    total = 0
    section = 0
    number = 0
    saw_digit = False
    for ch in run:
        if ch in _UPPER_DIGITS:
            number = _UPPER_DIGITS[ch]
            saw_digit = True
        elif ch == "拾":
            section += (number or 1) * 10
            number = 0
        elif ch == "佰":
            section += (number or 1) * 100
            number = 0
        elif ch == "仟":
            section += (number or 1) * 1000
            number = 0
        elif ch == "万":
            section = (section + number) * 10_000
            total += section
            section = 0
            number = 0
        elif ch == "亿":
            total = (total + section + number) * 100_000_000
            section = 0
            number = 0
    value = total + section + number
    if not saw_digit:
        return None
    return Decimal(value) + fraction


# 全角数字/标点 → ASCII（OCR 常把金额读成"４４６２""．"）
_FW_NUM_TRANS = str.maketrans("０１２３４５６７８９．，－＋％", "0123456789.,-+%")


def _money(s: str) -> Decimal | None:
    """OCR 金额 → Decimal。全角归一；非法输入返回 None（调用方跳过/换策略）。

    2026-10-23 实证：人员救援 OCR 后新文本含全角数字行，`Decimal("４４６２")`
    抛 ConversionSyntax → 整场评分在 extract_bid_facts 崩掉。
    """
    t = (s or "").translate(_FW_NUM_TRANS).replace(",", "").replace("，", "")
    if not t or not any(ch.isdigit() for ch in t):
        return None
    try:
        return Decimal(t)
    except (decimal.InvalidOperation, ValueError):
        return None


def _contextual_price(text: str) -> Decimal | None:
    """¥ 回退必须带语境：优先取"投标总价/投标报价/报价"附近的金额。

    裸取全文第一个 ¥ 会把保证金（¥50,000）当成投标报价——那种错误
    会直接污染价格分这个最敏感的确定性输入。兜底顺序：
    ① 报价语境附近 → ② 非保证金/押金语境且非零的金额 → ③ 放弃（宁缺勿错，
    人工可在报价确认卡点手工录入）。
    """
    first_non_deposit: Decimal | None = None
    for m in _RE_PRICE_SYMBOL.finditer(text):
        value = _money(m.group(1))
        if value is None:
            continue
        if m.group(2):  # "¥179.67万" 型：万元缩写 → ×10000（R47 单位纠察）
            value *= Decimal(10_000)
        context = text[max(0, m.start() - 40) : m.start()]
        if any(k in context for k in ("投标总价", "投标报价", "总报价", "报价")):
            return value
        if first_non_deposit is None and value != 0 and not any(
            k in context for k in ("保证金", "押金", "税", "利息")
        ):
            first_non_deposit = value
    # 宁缺勿错：没有报价语境、且候选都被排除时返回 None（人工在确认卡点录入）
    return first_non_deposit


# ---------------------------------------------------------------------------
# 第 5 级兜底：开标一览表窗口扫描（真实标书的表头跨行断裂形态，2026-10-13）
# 实测《北京先进数通投标文件.pdf》p303：表头断成 3 行、数据行断成 2 行，
# 四级标签-金额邻近正则全灭。mwb 借鉴（xlsx_parser PRICE_KEYWORDS +
# signal_runners._AMOUNT_RE 的 ≥10000 元阈值）：
# "开标一览表"章节锚点 + 2000 字符窗口 + 语境词预筛 + 税率显式配对判含税价。
# ---------------------------------------------------------------------------
_RE_OPEN_BID_HEADING = re.compile(r"开标一览表|开标一览|报价一览表")
_PRICE_SECTION_WINDOW = 2000
_RE_MONEY_LIKE = re.compile(
    r"(?<![\d.a-zA-Z])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{5,}(?:\.\d+)?)(?![\d.]*%[^\d]|[\d.]*%\s)"
)
# 万元缩写金额（"179.67万元"）：裸数字不到 5 位不入 _RE_MONEY_LIKE，单独收；
# 只认「万元」不认裸「万」（防"万套/万人"数量词误伤）。R47 单位纠察。
_RE_MONEY_WAN = re.compile(
    r"(?<![\d.a-zA-Z])(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*万\s*元"
)
_PRICE_CONTEXT_WORDS = ("投标价", "投标报价", "报价", "总价", "含增值税", "含税")
_RE_TAX_RATE = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%")
_RE_DATE_CONTEXT = re.compile(r"\d{4}\s*年|\d{1,2}\s*月|\d{4}[-/]\d")
# R45-A 限价护栏：窗口里"最高限价：1872000"类规则值不是报价，混入候选后
# max() 必选限价（限价恒 ≥ 报价）→ 把限价当报价 → 与限价比对必超限 = 系统性误否决。
# 宁可误剔（漏抽走其它兜底级）也绝不放过（误否决）。
_RE_LIMIT_CONTEXT = re.compile(r"限价|控制价|最高投标价|最高价")


def _money_candidates(window: str) -> list[Decimal]:
    """窗口内金额形态候选（≥10000；排除税率/日期/小额序号/限价语境）。

    「N万元」缩写形态单独收集并 ×10000（R47）；同一数字两种形态都命中时
    只按万元形态计入（防 10000 倍双计）。
    """
    out: list[Decimal] = []
    wan_spans: list[tuple[int, int]] = []

    def _ctx_ok(start: int, end: int) -> bool:
        ctx = window[max(0, start - 6): end + 6]
        if _RE_DATE_CONTEXT.search(ctx):
            return False
        # 限价/控制价语境：只看数字**前侧**（限价词总是修饰其后的数字；
        # 后侧窗口会把"报价1796700 最高限价：1872000"里的真报价误剔）。
        near = window[max(0, start - 24): start]
        return not _RE_LIMIT_CONTEXT.search(near)

    for m in _RE_MONEY_WAN.finditer(window):
        wan_spans.append((m.start(1), m.end(1)))
        try:
            value = Decimal(m.group(1).replace(",", "")) * Decimal(10_000)
        except InvalidOperation:
            continue
        if not _ctx_ok(m.start(1), m.end(1)):
            continue
        out.append(value)
    for m in _RE_MONEY_LIKE.finditer(window):
        if any(s <= m.start(1) < e for s, e in wan_spans):
            continue
        raw = m.group(1).replace(",", "")
        try:
            value = Decimal(raw)
        except InvalidOperation:
            continue
        if value < 10_000:
            continue
        if not _ctx_ok(m.start(1), m.end(1)):
            continue
        out.append(value)
    return out


def _tax_paired_price(window: str, candidates: list[Decimal]) -> Decimal | None:
    """显式配对："(b - a) / a ≈ 税率%" → 返回含税价 b。p303 实测
    2545211.58 / 2401143 - 1 = 6.03%（6% 税率，0.5% 容差内命中）。"""
    head = window[:400]
    has_excl = ("不含增值税" in head or "不含税" in head)
    has_incl = ("含增值税" in head or "含税" in head)
    if not (has_excl and has_incl):
        return None
    rates = [Decimal(m.group(1)) for m in _RE_TAX_RATE.finditer(head)
             if Decimal(m.group(1)) < 50]
    if not rates:
        return None
    for b in candidates:
        for a in candidates:
            if a >= b:
                continue
            try:
                implied = (b - a) / a * 100
            except InvalidOperation:
                continue
            if any(abs(implied - r) <= Decimal("0.5") for r in rates):
                return b
    return None


def _price_from_open_bid_section(text: str) -> Decimal | None:
    """开标一览表章节锚点 + 2000 字符窗口扫描。多锚点择优
    （得分 = 语境词命中 + 显式配对×2；并列取更靠后锚点——真章节在目录之后）。"""
    best: tuple[int, Decimal] | None = None
    for m in _RE_OPEN_BID_HEADING.finditer(text):
        window = text[m.start(): m.start() + _PRICE_SECTION_WINDOW]
        if not any(w in window for w in _PRICE_CONTEXT_WORDS):
            continue  # 目录假锚点
        # 跨行断裂的表头拼接——行间必须插分隔符：行尾数字与下一行行首数字
        # 无缝相连会拼出假金额（实测 2000000.00\n10000 → 12000000.00）
        window_joined = " ".join(window.split("\n"))
        candidates = _money_candidates(window_joined) or _money_candidates(window)
        if not candidates:
            continue
        paired = _tax_paired_price(window_joined, candidates)
        score = sum(1 for w in _PRICE_CONTEXT_WORDS if w in window)
        chosen: Decimal
        if paired is not None:
            score += 2
            chosen = paired
        else:
            # 保守回退取最大（增值税恒正 → 含税 > 不含税；限价语境候选已由
            # _money_candidates 护栏剔除）。含税/不含税与限价的口径对齐由比较层
            # align_tax_basis 负责（R46-A），抽取层不假定口径一致。
            # 候选恰为整万且窗口含"保证金" → 软降权（保证金列与真报价并列时弃它）
            def _rank(v: Decimal) -> tuple:
                is_round_wan = v % 10_000 == 0
                return (1 if (is_round_wan and "保证金" in window) else 0, v)

            chosen = max(candidates, key=_rank)
        if best is None or score >= best[0]:
            best = (score, chosen)
    return best[1] if best else None


# 报价标签后跟金额的窗口长度。真实开标一览表把金额放在表头**下一行**
# （"投标总价（含税） 税率\n1 壹佰柒拾肆万玖仟元整 6% …"），同行正则够不着，
# 必须向后看一小段；窗口取窄值以免越过表格读到别的金额（如投标保证金）。
_PRICE_LABEL_WINDOW = 160
# "小写：￥1,526,400.00 元" —— 真实标书常在标签与数字之间夹货币符号，必须容忍；
# 末尾可选捕获"万元"单位（"投标总价：179.67万元"型，命中须 ×10000）
_RE_PRICE_LOWER_LABEL = re.compile(
    r"小写[：:\s]*[¥￥]?\s*([\d,，]+(?:\.\d+)?)\s*(万\s*元)?"
)
# "投标价（含增值税,人民币元） 1749000.00" —— 分项报价表的含税合计行。
# (?!\s*不) 必需："不含增值税"含"含增值税"子串，少了它会把不含税价当成投标报价。
_RE_PRICE_INCL_VAT = re.compile(
    r"投标价\s*[（(](?!\s*不)[^）)\n]{0,30}含增值税[^）)\n]{0,30}[）)]\s*[|｜]?\s*([\d,，]+(?:\.\d+)?)"
)
_RE_TOTAL_LABEL = re.compile(r"投标总价")
# 标签紧邻声明单位："投标总价（万元）120" → 数字裸露但单位在标签上（×10000）
_RE_TOTAL_LABEL_WAN = re.compile(r"投标总价\s*[：:]?\s*[（(]\s*万\s*元\s*[）)]")
_RE_WAN_NUM_AFTER = re.compile(r"[）)]\s*[|｜]?\s*([\d,，]+(?:\.\d+)?)")


def _price_near_total_label_ex(text: str) -> tuple[Decimal | None, bool | None, Decimal | None]:
    """_price_near_total_label 的带口径版：返回 (报价, 含税口径, 税率)。

    口径必须跟随**实际取数的 label 位置**（R46-A 修正：取全文第一个
    "投标总价"的 zone 会与实际取数错位——海晟实证被主 PDF 里的另一个
    label 的"不含税"污染，含税 179.67 万被 ×1.06 换算成 190.45 万误判超限）。
    """
    for m in _RE_TOTAL_LABEL.finditer(text):
        zone_wan = bool(_RE_TOTAL_LABEL_WAN.match(text, m.start()))
        tail = text[m.end() : m.end() + _PRICE_LABEL_WINDOW]
        basis = _tax_zone(text, m.start(), _PRICE_LABEL_WINDOW + 20)
        if lm := _RE_PRICE_LOWER_LABEL.search(tail):
            v = _money(lm.group(1))
            if v is not None:
                if ((lm.lastindex or 0) >= 2 and lm.group(2)) or zone_wan:
                    v *= Decimal(10_000)
                return v, basis[0], basis[1]
        if zone_wan:
            # "投标总价（万元）120" —— 单位在标签、数字裸露紧随
            if wm := _RE_WAN_NUM_AFTER.search(tail[:40]):
                v = _money(wm.group(1))
                if v is not None:
                    return v * Decimal(10_000), basis[0], basis[1]
        for line in tail.split("\n")[:3]:
            if lm := _RE_PRICE_LOWER_LABEL.search(line):
                v = _money(lm.group(1))
                if v is not None:
                    if ((lm.lastindex or 0) >= 2 and lm.group(2)) or zone_wan:
                        v *= Decimal(10_000)
                    return v, basis[0], basis[1]
            if um := _RUN_UPPER.search(line):
                if value := parse_upper_amount(um.group(0)):
                    return value, basis[0], basis[1]
    return None, None, None


def _price_near_total_label(text: str) -> Decimal | None:
    """在"投标总价"标签之后的窗口里找金额（先小写、再大写）。

    真实标书里报价有三种写法，同行正则都够不着，这里统一兜住：
    ① 独立开标一览表：``大写:壹佰柒拾玖万陆仟柒佰元`` / ``小写：1796700``
    ② 正文表格：``投标总价（含税） 税率`` 换行后 ``1 壹佰柒拾肆万玖仟元整 6%``
    ③ 分项报价表：``投标价（含增值税,人民币元） 1749000.00``

    单位换算（R45-A）：数字后显式"万元"、或标签紧邻"（万元）"声明 → ×10000；
    大写金额天然按元，不换算。

    大写只认 4 字以上的连续大写金额。取数只看表头**之后的前几行**并取该行首个大写：
    "投标保证金"是表头列名，出现在报价之前，按邻近字样排除会把真报价误杀、
    反而取到后面那列的保证金金额。
    """
    return _price_near_total_label_ex(text)[0]


def _extract_items_total(text: str) -> Decimal | None:
    """分项/报价表合计（锚定版，宁缺勿错）。

    ① 章节锚点（分项报价表/开标一览表等）→ 窗口（至下一锚点或 4000 字符）内
       行级匹配 合计/总计/投标总价 金额行；窗口内多值不等 → None（歧义不猜）；
    ② 无锚点或锚点窗口无合计行 → 弱语境标签行（分项合计/合计金额/总计金额，
       标签自带语境），多值不等同样 → None；
    ③ 都没有 → None（抽不到就不比，绝不拿别的表的合计冒充）。
    """
    anchors = list(_RE_ITEMS_ANCHOR.finditer(text))
    if anchors:
        candidates: list[Decimal] = []
        for i, m in enumerate(anchors):
            end = (
                anchors[i + 1].start()
                if i + 1 < len(anchors)
                else min(len(text), m.start() + 4000)
            )
            for line in text[m.start() : end].split("\n"):
                lm = _RE_ITEMS_TOTAL_ROW.match(line)
                if lm is None:
                    continue
                if _RE_ITEMS_QTY_WORDS.search(line):
                    continue  # 数量合计不是金额合计（测试2「1.00」实证）
                v = _money(lm.group(1))
                if v is not None:
                    if lm.group(2):
                        v *= Decimal(10_000)  # 表内万元 → 元（R47）
                    candidates.append(v)
        if candidates:
            if all(c == candidates[0] for c in candidates):
                return candidates[0]
            return None  # 锚点窗口内多值不等（含后续无关表污染）→ 歧义不猜
    # 弱语境退路：标签词稀有，但多值不等仍不猜
    weak: list[Decimal] = []
    for m in _RE_ITEMS_TOTAL_LABEL.finditer(text):
        line = text[m.start() : text.find("\n", m.start()) if text.find("\n", m.start()) != -1 else len(text)]
        if _RE_ITEMS_QTY_WORDS.search(line):
            continue
        v = _money(m.group(1))
        if v is not None:
            if m.group(2):
                v *= Decimal(10_000)  # 表内万元 → 元（R47）
            weak.append(v)
    if weak:
        if all(v == weak[0] for v in weak):
            return weak[0]
        return None
    return None


@dataclass
class BidFacts:
    text: str
    bid_price: Decimal | None = None
    bid_price_upper: str | None = None
    bid_price_upper_value: Decimal | None = None
    # R46-A 税口径（None=原文未声明，盲态）：限价比较的对齐决策表用
    bid_price_includes_tax: bool | None = None
    bid_price_tax_rate: Decimal | None = None
    price_items_total: Decimal | None = None
    registered_capital: Decimal | None = None
    performance_amounts: list[Decimal] = field(default_factory=list)
    certificates: list[str] = field(default_factory=list)  # 证书表内的（有复印件）
    cert_claims: list[str] = field(default_factory=list)  # 正文声称的（可能无证书）
    has_qualification_cert: bool = False
    has_guarantee: bool = False
    credit_statement: bool = False
    placeholders: list[str] = field(default_factory=list)
    documents: list[str] = field(default_factory=list)  # 章节标题
    # P1-E 事实扩展（人员属性表：[{name, years, title, ...}]；由表解析/LLM 填充，
    # 缺失时 attribute_tier 的 years/title 口径走 unresolved=no_facts 不猜测）
    person_attributes: list[dict] = field(default_factory=list)


# 口径 label 强声明（_tax_zone 用 match 锚定取数 label，勿改 search）
_RE_TAX_LABEL_EXCL = re.compile(r"投标总价\s*[（(][^）)\n]{0,12}不含(?:增值)?税")
_RE_TAX_LABEL_INCL = re.compile(r"投标总价\s*[（(][^）)\n]{0,12}含(?:增值)?税")


def _tax_zone(text: str, pos: int, span: int = 60) -> tuple[bool | None, Decimal | None]:
    """pos 邻域的含税口径与税率（None=盲态，宁可停比不误标）。

    R46-A 修正（海晟实证）：
    ① label 括号强声明"投标总价（含税）/（不含税）"优先——它是表格列头的
      直接口径，比邻近字样可信（"含税"是"不含税"的子串，先查不含税）；
    ② 勾选框 ☑ 含税/☑ 不含税 次之；
    ③ 独占词信号才判；含税与不含税**并存**（双列表头/正文提及）→ None 不猜
      ——错标口径会被 align_tax_basis 换算放大（×1.06 误判超限=误否决）。
    """
    zone = text[max(0, pos - 10) : pos + span]
    incl: bool | None
    # ① label 括号强声明：锚定 pos 处的 label 本身（match，不扫邻域——
    #   zone 内可能还有其它"投标总价（不含税）"，search 会错位命中）
    if _RE_TAX_LABEL_EXCL.match(text, pos):
        incl = False
    elif _RE_TAX_LABEL_INCL.match(text, pos):
        incl = True
    elif re.search(r"[☑✓√]\s*不含(?:增值)?税", zone):
        incl = False
    elif re.search(r"[☑✓√]\s*含(?:增值)?税", zone):
        incl = True
    else:
        has_excl = bool(re.search(r"不含(?:增值)?税", zone))
        has_incl = bool(re.search(r"(?<!不)含(?:增值)?税", zone))
        if has_excl and has_incl:
            incl = None  # 并存不猜
        elif has_excl:
            incl = False
        elif has_incl:
            incl = True
        else:
            incl = None
    rate: Decimal | None = None
    if rm := re.search(r"税率?\s*[：:]?\s*(\d{1,2}(?:\.\d+)?)\s*%", zone):
        try:
            v = Decimal(rm.group(1))
            if v < 50:
                rate = v
        except InvalidOperation:
            rate = None
    return incl, rate


def extract_bid_facts(text: str, documents: list[str] | None = None) -> BidFacts:
    facts = BidFacts(text=text, documents=documents or [])

    # 报价：多级策略（宁缺勿错，都取不到就留 None，由人工在报价确认卡点录入）：
    # ① "投标总价：金额" 同行 → ② 标签后窗口内的小写/大写金额（真实标书的换行表格）
    # → ③ "投标价（含增值税…）" 合计行 → ④ 带语境的 ¥。
    price: Decimal | None = None
    price_incl: bool | None = None
    price_rate: Decimal | None = None
    if m := _RE_PRICE_TOTAL_ROW.search(text):
        price = _money(m.group(1))
        if price is not None and m.group(2):
            price *= Decimal(10_000)  # "投标总价：179.67万元" → 元（单位显式捕获）
        if price is not None:
            price_incl, price_rate = _tax_zone(text, m.start(), 60)
    if price is None and (near := _price_near_total_label_ex(text))[0] is not None:
        price, price_incl, price_rate = near  # 口径跟随实际取数 label（R46-A）
    if price is None and (m := _RE_PRICE_INCL_VAT.search(text)):
        price = _money(m.group(1))
        price_incl, price_rate = True, None  # "投标价（含增值税…）"明确含税
    if price is None and (ob := _price_from_open_bid_section(text)) is not None:
        # ⑤ 结构锚点兜底（强于④的全局弱启发）：开标一览表跨行断裂表单。
        # 口径盲态（None）：窗口取数位置不外传，近似 zone 不如不猜（停比安全）
        price = ob
    if price is None:
        price = _contextual_price(text)
        # 弱语境回退：口径盲态（None），交决策表按"单边不对称→停比"处理
    facts.bid_price = price
    facts.bid_price_includes_tax = price_incl
    facts.bid_price_tax_rate = price_rate
    # 大写金额
    if m := _RE_PRICE_TOTAL_CN.search(text):
        facts.bid_price_upper = m.group(1)
        facts.bid_price_upper_value = parse_upper_amount(m.group(1))
    # 分项合计（锚定版；抽不到 → None，宁缺勿错）
    facts.price_items_total = _extract_items_total(text)

    # 注册资本（阶段 2 补强，2026-10-30）：单位「元」→ 值即元不换算；
    # 「万元/万 元」→ ×10000（首个 .search 命中语义与旧版一致）
    if m := _RE_CAPITAL.search(text):
        cap = _money(m.group(1))
        if cap is not None:
            unit = (m.group(2) or "").replace(" ", "").replace("　", "")
            facts.registered_capital = cap if unit == "元" else cap * Decimal(10_000)

    # 业绩（表格行：编号 名称 金额 年份；管道或空格分隔）
    # 表头若声明"万元"单位，金额要做 ×10000 换算，否则出现 10000 倍低估。
    # 行级匹配（_RE_ITEM_LINE，见定义处说明）；等价于原 re.M finditer 的行内语义。
    lines = text.split("\n")
    for line_no, line in enumerate(lines):
        m = _RE_ITEM_LINE.match(line)
        if m is None:
            continue
        name, amount, year = m.group(1).strip(" |｜"), m.group(2), m.group(3)
        if "项目名称" in name or "合同金额" in name:
            continue
        value = _money(amount)
        if value is None:
            continue  # 全角/非法金额（OCR 噪声）→ 跳过该行，不崩整场
        for back in range(line_no - 1, max(-1, line_no - 12), -1):
            header = lines[back] if 0 <= back < len(lines) else ""
            if "合同金额" in header or "金额" in header:
                if _RE_WAN_UNIT.search(header):
                    value *= Decimal(10_000)
                break
        facts.performance_amounts.append(value)

    # 体系认证：表内（有证书）与正文声称（可能无证书）分开记。
    # 行级 + 语境判定，词素提取后直接存归一键（见 _CERT_ZH_KEYS 处说明）。
    for line_no, line in enumerate(lines):
        if _RE_CERT_CLAIM.search(line):
            continue  # 正文声称由 _RE_CERT_CLAIM 单独记，不冒充证书复印件
        compact = line.replace(" ", "")
        if not _RE_CERT_CONTEXT.search(line):
            # OCR 常把"证书/认证"语境拆到相邻行：±1 行带语境即算
            if not any(
                0 <= j < len(lines) and _RE_CERT_CONTEXT.search(lines[j])
                for j in (line_no - 1, line_no + 1)
            ):
                continue
        key: str | None = None
        for zh, mapped in _CERT_ZH_KEYS:
            if zh in compact:
                key = mapped
                break
        if key is None:
            m_iso = _RE_ISO_TOKEN.search(line)
            if m_iso:
                key = f"ISO{m_iso.group(1)}"
            elif _RE_CMMI_TOKEN.search(line):
                key = "CMMI"
        if key and key not in facts.certificates:
            facts.certificates.append(key)
    for m in _RE_CERT_CLAIM.finditer(text):
        name = re.sub(r"\s+", "", m.group(1))
        if name and name not in facts.cert_claims:
            facts.cert_claims.append(name)

    facts.has_qualification_cert = bool(_RE_QUAL_CERT.search(text))
    facts.has_guarantee = bool(_RE_GUARANTEE.search(text))
    facts.credit_statement = bool(re.search(r"未被列入失信被执行人名单", text))

    for pattern, label in ((r"[X×]{2}项目", "XX项目占位符"), (r"待定|待补充", "待定/待补充")):
        for m in re.finditer(pattern, text):
            fragment = text[max(0, m.start() - 10) : m.end() + 10].replace("\n", " ")
            facts.placeholders.append(f"{label}：…{fragment}…")

    return facts
