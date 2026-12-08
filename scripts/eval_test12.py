"""测试1/测试2 逐格差距表：score-summary API vs 人工基线（_对比工作 测试N.json）。

用法：
    python scripts/eval_test12.py --runs 240,241            # 修前/任意两个 run（测试1,测试2 顺序）
    python scripts/eval_test12.py --runs 242,243 --tag post # 修后验收

输出：E:\\ZJUBJ\\数据001\\评分对比\\_对比工作\\_gap\\run{N}_{tag}_gap.{json,md}
目标值一律由 测试N.json manual 字段经 MAPPING 算出，不写死数字。
"""
from __future__ import annotations

import argparse
import json
import statistics
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "http://100.100.30.150:18200/api"
WORK = Path(r"E:\ZJUBJ\数据001\评分对比\_对比工作")
OUT_DIR = WORK / "_gap"

# 码表映射（包70/71 冻结码 ↔ 测试N.json 旧条目）。manual 为人工条目前缀（多条=合计）；
# kind: objective=客观格逐格全等 | subjective=|Δ|≤1 且不翻档 | price=|Δ|≤0.1 | price_na=记录不设门槛。
# bands（仅主观、细则明示分档处）：区间 [lo,hi]，落间隙归较低档；无 bands 只查 Δ。
MAPPING = {
    1: {
        "project": "PRJ-20261205-DX2C",
        "cells": [
            {"code": "c11", "kind": "objective", "manual": ["投标人业绩"]},
            {"code": "c12", "kind": "objective", "manual": ["投标人认证及资质情况"]},
            {"code": "c19", "kind": "objective", "manual": ["项目团队（1）"]},
            {"code": "c20", "kind": "objective", "manual": ["项目团队（2）"]},
            {"code": "c21", "kind": "price", "manual_price": True},
            {"code": "c13", "kind": "subjective", "manual": ["需求理解（1）-协同办公", "需求理解（1）-行政管理", "需求理解（1）-党建工团", "需求理解（1）-移动企务应用", "需求理解（1）-管控中心"]},
            {"code": "c14", "kind": "subjective", "manual": ["需求理解（2）"]},
            {"code": "c15", "kind": "subjective", "manual": ["运维方案（1）-运维服务目标", "运维方案（1）-运维服务计划", "运维方案（1）-日常运维方案", "运维方案（1）-系统优化完善方案", "运维方案（1）-系统安全维护方案", "运维方案（1）-系统备份还原方案", "运维方案（1）-系统培训方案"]},
            {"code": "c16", "kind": "subjective", "manual": ["运维方案（2）"]},
            {"code": "c17", "kind": "subjective", "manual": ["质量保证方案和措施（1）"]},
            {"code": "c18", "kind": "subjective", "manual": ["质量保证方案和措施（2）"]},
        ],
    },
    3: {
        "project": "PRJ-20261205-07EI",
        "cells": [
            {"code": "c20", "kind": "objective", "manual": ["投标人自2022年1月1日"]},
            {"code": "c21", "kind": "objective", "manual": ["投标人具有有效期内的ISO9001"]},
            {"code": "c27", "kind": "objective", "manual": ["项目负责人具有五年"]},
            {"code": "c28", "kind": "objective", "manual": ["项目团队成员（除项目负责人外）"]},
            {"code": "c29", "kind": "objective", "manual": ["根据投标人提供的其它增值服务"]},
            {"code": "c30", "kind": "price", "manual_price": True},
            {"code": "c22", "kind": "subjective", "manual": [
                "根据投标人对本项目重点功能模块运维服务需求的理解，根据分析情况是否详实、全面等进行综合评分"]},
            {"code": "c23", "kind": "subjective", "manual": [
                "根据投标人对本项目系统运行环境"]},
            {"code": "c24", "kind": "subjective", "manual": [
                "根据投标人对本项目重点功能模块运维服务需求的理解，提供详细完整"]},
            {"code": "c25", "kind": "subjective", "manual": [
                "投标人制定故障响应流程、应急预案情况"]},
            {"code": "c26", "kind": "subjective", "manual": [
                "投标人针对本项目制定明确的质量保障方案"]},
        ],
    },
    4: {
        "project": "PRJ-20261030-1KJP",
        # 2026-12-07：12-05 项目（PRJ-20261205-0TBG）已随重导入换代删除，现存
        # 1KJP 挂包 39——同名条款、不同编号（v1 包 c40-c61 体系）。码表重映射
        # 以条款名为准（ITSS/ISO/云平台/业绩/驻厂…逐一对上）。
        "cells": [
            {"code": "c40", "kind": "objective", "manual": ["投标人综合实力（ITSS"]},
            {"code": "c41", "kind": "objective", "manual": ["投标人综合实力（ISO"]},
            {"code": "c42", "kind": "objective", "manual": ["投标人综合实力（云平台"]},
            {"code": "c43", "kind": "objective", "manual": ["投标人业绩"]},
            {"code": "c54", "kind": "objective", "manual": ["维护服务机构的运维团队及人员配置情况（项目负责人）"]},
            {"code": "c57", "kind": "objective", "manual": ["维护服务机构的运维团队及人员配置情况（驻厂运维人员）"]},
            {"code": "c61", "kind": "price", "manual_price": True},
            {"code": "c48", "kind": "subjective", "manual": ["需求理解"]},
            {"code": "c49", "kind": "subjective", "manual": ["系统维护服务方案（运维管理理论"]},
            {"code": "c50", "kind": "subjective", "manual": ["系统维护服务方案（业务场景"]},
            {"code": "c51", "kind": "subjective", "manual": ["系统维护服务方案（数据上云"]},
            {"code": "c52", "kind": "subjective", "manual": ["系统维护服务方案（故障处理"]},
            {"code": "c53", "kind": "subjective", "manual": ["系统维护服务方案（服务计划"]},
            {"code": "c55", "kind": "subjective", "manual": ["维护服务机构的运维团队及人员配置情况（项目技术负责人）"]},
            {"code": "c56", "kind": "subjective", "manual": ["维护服务机构的运维团队及人员配置情况（驻厂负责人）"]},
            {"code": "c58", "kind": "subjective", "manual": ["维护服务机构的运维团队及人员配置情况（远程运维技术支撑团队）"]},
            {"code": "c59", "kind": "subjective", "manual": ["质量保障措施"]},
            {"code": "c60", "kind": "subjective", "manual": ["服务承诺"]},
        ],
    },
    2: {
        "project": "PRJ-20261205-TKYF",
        "cells": [
            {"code": "c15", "kind": "objective", "manual": ["投标人资质实力：（1）", "投标人资质实力：（2）"]},
            {"code": "c16", "kind": "objective", "manual": ["投标人业绩实力："]},
            {"code": "c21", "kind": "objective", "manual": ["服务团队技术力量：（2）"]},
            {"code": "c22", "kind": "objective", "manual": ["服务团队技术力量：（3）"]},
            {"code": "c23", "kind": "objective", "manual": ["服务团队技术力量：（4）"]},
            {"code": "c24", "kind": "objective", "manual": ["服务团队技术力量：（5）"]},
            {"code": "c25", "kind": "objective", "manual": ["服务团队技术力量：（6）"]},
            {"code": "c26", "kind": "objective", "manual": ["服务团队技术力量：（7）"]},
            {"code": "c27", "kind": "objective", "manual": ["服务保障情况：（1）"]},
            {"code": "c28", "kind": "objective", "manual": ["服务保障情况：（2）"]},
            {"code": "c31", "kind": "price_na", "manual_price": True},
            {"code": "c17", "kind": "subjective", "manual": ["投标方案评析：对招标人运维需求"]},
            {"code": "c18", "kind": "subjective", "manual": ["投标方案评析：有全面完整的服务质量管理体系"],
             "bands": [[0, 1], [1, 3], [3, 4]]},
            {"code": "c19", "kind": "subjective", "manual": ["投标方案评析：提供应急预案"]},
            {"code": "c20", "kind": "subjective", "manual": ["服务团队技术力量：（1）"],
             "bands": [[0, 0], [1, 1], [2, 3], [4, 5]]},
            {"code": "c29", "kind": "subjective", "manual": ["服务保障情况：（3）"],
             "bands": [[0, 0], [1, 2], [3, 3]]},
            {"code": "c30", "kind": "subjective", "manual": ["服务保障情况：（4）"],
             "bands": [[0, 0], [1, 1], [2, 2]]},
        ],
    },
    5: {
        # 测试5（PRJ-20261207-WMAK 卷包系统维护，4 家）：现包 79 冻结码 c14-c31。
        # 人工 24 行（5 专家均值，_对比工作 测试5.json manual.items）。
        # kind：c14-c17/c24/c27/c30 客观（计数/档位/value_tier）；c30 服务承诺
        # 是"4/5/6/7 小时→4/3/2/1 分，其他不得分"档位值，按客观逐格验收。
        "project": "PRJ-20261207-WMAK",
        "cells": [
            {"code": "c14", "kind": "objective", "manual": ["投标人综合实力-ITSS信息技术服务标准符合性证书"]},
            {"code": "c15", "kind": "objective", "manual": ["投标人综合实力-ISO管理体系认证"]},
            {"code": "c16", "kind": "objective", "manual": ["投标人综合实力-云平台开发或运维经验"]},
            {"code": "c17", "kind": "objective", "manual": ["投标人业绩"]},
            {"code": "c18", "kind": "subjective", "manual": ["需求理解（1.重点难点梳理分析）", "需求理解（2.关键问题识别）"]},
            {"code": "c19", "kind": "subjective", "manual": ["系统维护服务方案（1.先进运维理论与针对性）", "系统维护服务方案（2.招标人业务特性体现）"]},
            {"code": "c20", "kind": "subjective", "manual": ["系统维护服务方案（业务场景与操作规范）", "系统维护服务方案（基础运维覆盖与日常报告）"]},
            {"code": "c21", "kind": "subjective", "manual": ["系统维护服务方案（数据上云Link Edge优化）", "系统维护服务方案（OPC Server采集优化）"]},
            {"code": "c22", "kind": "subjective", "manual": ["系统故障处理与健康检查方案（1.故障处理流程）", "系统故障处理与健康检查方案（2.差异化路径与复盘机制）", "系统故障处理与健康检查方案（3.系统健康检查方案）"]},
            {"code": "c23", "kind": "subjective", "manual": ["运维服务计划与总结（1.服务计划与运维总结）", "运维服务计划与总结（2.运维经验总结）"]},
            {"code": "c24", "kind": "objective", "manual": ["维护服务机构的运维团队及人员配置情况-项目负责人"]},
            {"code": "c25", "kind": "subjective", "manual": ["维护服务机构的运维团队及人员配置情况-项目技术负责人"],
             "bands": [[0, 0], [1, 1], [2, 2], [3, 3]]},
            {"code": "c26", "kind": "subjective", "manual": ["维护服务机构的运维团队及人员配置情况-驻厂负责人"],
             "bands": [[0, 0], [1, 1], [2, 2], [3, 3]]},
            {"code": "c27", "kind": "objective", "manual": ["维护服务机构的运维团队及人员配置情况-驻厂运维人员"]},
            {"code": "c28", "kind": "subjective", "manual": ["维护服务机构的运维团队及人员配置情况-远程运维技术支撑团队"],
             "bands": [[0, 0], [1, 1]]},
            {"code": "c29", "kind": "subjective", "manual": ["质量保障措施"],
             "bands": [[0, 0], [0.5, 1.5], [2, 2]]},
            {"code": "c30", "kind": "objective", "manual": ["服务承诺"]},
            {"code": "c31", "kind": "price", "manual_price": True},
        ],
    },
}

SUBJ_TOL = 1.0
PRICE_TOL = 0.1


def norm(value: str) -> str:
    return "".join(str(value or "").split()).replace("（", "(").replace("）", ")").replace("：", ":")


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=120) as response:
        return json.load(response)


def manual_scores(data: dict, prefixes) -> dict:
    """按前缀归并人工条目分（多条合计）。key=投标人全名。"""
    wanted = [norm(p) for p in prefixes]
    out: dict = {}
    matched = []
    for item in (data.get("manual") or {}).get("items") or []:
        name = norm(item.get("item"))
        for p in wanted:
            if name.startswith(p):
                matched.append(item.get("item"))
                for bidder, score in (item.get("scores") or {}).items():
                    out[bidder] = out.get(bidder, 0.0) + float(score)
                break
    return out, matched


def band_of(value: float, bands) -> int:
    """值→档序号；落在区间间隙归较低档。"""
    idx = 0
    for i, (lo, hi) in enumerate(bands):
        if value >= lo:
            idx = i
        if lo <= value <= hi:
            return i
    return idx


def ai_snapshot(summary: dict):
    """score-summary → {bidder: {code: item}}。"""
    out = {}
    for row in summary.get("bidders") or []:
        cells = {}
        for bucket in row.get("buckets") or []:
            for item in bucket.get("items") or []:
                cells[str(item.get("code"))] = item
        out[row["name"]] = {"cells": cells, "row": row}
    return out


def attr_of(item: dict) -> dict:
    reason = item.get("reason") or {}
    fb = reason.get("fallback_score") or {}
    auto = item.get("auto_review") or {}
    snippet = (reason.get("machine_reason") or reason.get("ai_reasoning") or "").replace("\n", " ")
    return {
        "machine_status": item.get("machine_status"),
        "basis": auto.get("basis"),
        "fallback": item.get("fallback"),
        "fallback_kind": fb.get("kind"),
        "reason": snippet[:160],
    }


def compare(test_no: int, run_id: int, tag: str) -> dict:
    cfg = MAPPING[test_no]
    data = json.loads((WORK / f"测试{test_no}.json").read_text(encoding="utf-8"))
    url = f"{BASE}/runs/{run_id}/score-summary?" + urllib.parse.urlencode(
        {"project_id": cfg["project"], "max_reason_chars": 200})
    summary = get_json(url)
    ai = ai_snapshot(summary)

    rows = []
    for cell in cfg["cells"]:
        code, kind = cell["code"], cell["kind"]
        if cell.get("manual_price"):
            manual = data.get("manual") or {}
            price_rows = manual.get("price_scores") or []
            if price_rows:
                expected = {p["name"]: float(p["score"]) for p in price_rows}
            else:
                # 测试3/4 人工 JSON 没有 price_scores，价格在 summary.price
                expected = {s["name"]: float(s.get("price") or 0)
                            for s in manual.get("summary") or []}
        else:
            expected, _ = manual_scores(data, cell["manual"])
        for bidder, bundle in ai.items():
            item = bundle["cells"].get(code)
            got = None if item is None or item.get("final") is None else float(item["final"])
            exp = expected.get(bidder)  # None=无人工真值（无效标等）
            delta = None if (got is None or exp is None) else round(got - exp, 3)
            verdict = "n/a"
            if delta is not None:
                if kind == "objective":
                    verdict = "pass" if abs(delta) < 0.01 else "fail"
                elif kind == "price":
                    verdict = "pass" if abs(delta) <= PRICE_TOL + 1e-9 else "fail"
                elif kind == "price_na":
                    verdict = "info"
                else:
                    if abs(delta) > SUBJ_TOL + 1e-9:
                        verdict = "fail"
                    elif cell.get("bands") and band_of(exp, cell["bands"]) != band_of(got, cell["bands"]):
                        verdict = "band_flip"
                    else:
                        verdict = "pass"
            rows.append({
                "code": code, "kind": kind, "bidder": bidder,
                "manual": exp, "ai": got, "delta": delta, "verdict": verdict,
                **(attr_of(item) if item else {}),
            })

    # 总分/名次（价格口径差的测试2 只记录）
    totals = []
    manual_summary = {x["name"]: x for x in (data.get("manual") or {}).get("summary") or []}
    for name, m in manual_summary.items():
        bundle = ai.get(name)
        if not bundle:
            continue
        s = bundle["row"].get("summary") or {}
        totals.append({
            "bidder": name, "manual_total": m.get("total"), "ai_total": s.get("total"),
            "manual_rank": m.get("rank"), "ai_rank": bundle["row"].get("rank"),
            "manual_price": m.get("price"), "ai_price": s.get("price_score"),
            "manual_tech": m.get("technical"), "ai_tech": s.get("tech_score"),
            "manual_com": m.get("commercial"), "ai_com": s.get("commercial_score"),
        })

    def bucket(kind):
        verdicts = ("pass", "fail", "band_flip", "info")
        rs = [r for r in rows if r["kind"] == kind and r["verdict"] in verdicts]
        return {
            "cells": len(rs),
            "pass": sum(r["verdict"] == "pass" for r in rs),
            "fail": sum(r["verdict"] == "fail" for r in rs),
            "band_flip": sum(r["verdict"] == "band_flip" for r in rs),
            "info": sum(r["verdict"] == "info" for r in rs),
            "mae": round(statistics.mean(abs(r["delta"]) for r in rs
                                         if r["delta"] is not None), 3)
                   if any(r["delta"] is not None for r in rs) else None,
        }

    return {
        "test": f"测试{test_no}", "run_id": run_id, "project_id": cfg["project"], "tag": tag,
        "objective": bucket("objective"), "price": bucket("price"),
        "price_na": bucket("price_na"), "subjective": bucket("subjective"),
        "rows": rows, "totals": totals,
        "mapping": [
            {"code": c["code"], "kind": c["kind"],
             "manual": c.get("manual") or ["<price_scores>"]} for c in cfg["cells"]
        ],
    }


def render_md(results) -> str:
    lines = ["# 测试1-4 逐格差距表", ""]
    for res in results:
        o, s = res["objective"], res["subjective"]
        lines += [f"## {res['test']} run{res['run_id']}（{res['tag']}）",
                  "",
                  f"- 客观格：{o['pass']}/{o['cells']} 一致（fail {o['fail']}）；主观格：{s['pass']}/{s['cells']}（fail {s['fail']}、翻档 {s['band_flip']}）",
                  f"- 价格格：{res['price']['pass']}/{res['price']['cells']}（|Δ|≤{PRICE_TOL}）",
                  ""]
        for kind, title in (("objective", "客观格"), ("price", "价格格"), ("price_na", "价格格（不设门槛）"), ("subjective", "主观格")):
            rs = [r for r in res["rows"] if r["kind"] == kind]
            if not rs:
                continue
            lines += [f"### {title}", "",
                      "| 格 | 投标人 | 人工 | AI | Δ | 判定 | 状态 | 依据 | 理由摘要 |",
                      "|---|---|---|---|---|---|---|---|---|"]
            for r in rs:
                lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                    r["code"], r["bidder"], r["manual"], r["ai"], r["delta"], r["verdict"],
                    r.get("machine_status") or "", r.get("basis") or "",
                    (r.get("reason") or "").replace("|", "｜")[:80]))
            lines.append("")
        lines += ["### 总分与名次", "",
                  "| 投标人 | 人工总分 | AI 总分 | 人工名次 | AI 名次 | 人工价格 | AI 价格 | 人工技术 | AI 技术 |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for t in res["totals"]:
            lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                t["bidder"], t["manual_total"], t["ai_total"], t["manual_rank"], t["ai_rank"],
                t["manual_price"], t["ai_price"], t["manual_tech"], t["ai_tech"]))
        lines.append("")
    return "\n".join(lines)


def main():
    global BASE
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", default="240,241", help="run id，逗号分隔（与 --tests 对应）")
    parser.add_argument("--tests", default="", help="与 --runs 对应的测试编号，如 1,4；缺省 1..N")
    parser.add_argument("--tag", default="pre", help="输出文件标签（pre/post/…）")
    parser.add_argument("--base", default=BASE)
    args = parser.parse_args()
    BASE = args.base
    run_ids = [int(x) for x in args.runs.split(",")]
    tests = ([int(x) for x in args.tests.split(",")] if args.tests
             else list(range(1, len(run_ids) + 1)))
    if len(tests) != len(run_ids):
        raise SystemExit("--tests 与 --runs 数量必须一致")
    results = [compare(t, rid, args.tag) for t, rid in zip(tests, run_ids)]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = "_".join(f"run{r}" for r in run_ids)
    (OUT_DIR / f"{stem}_{args.tag}_gap.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    md = render_md(results)
    (OUT_DIR / f"{stem}_{args.tag}_gap.md").write_text(md, encoding="utf-8")
    for res in results:
        print(f"{res['test']} run{res['run_id']}: objective {res['objective']['pass']}/{res['objective']['cells']} "
              f"price {res['price']['pass']}/{res['price']['cells']} subjective {res['subjective']['pass']}/{res['subjective']['cells']}")
    print(f"-> {OUT_DIR / (stem + '_' + args.tag + '_gap.md')}")


if __name__ == "__main__":
    main()
