import type { MatrixCell } from "../../types";

/** 矩阵单元格配色与文案的唯一映射（评分结果页的「完整矩阵」标签页使用）。
 *  R4（2026-12-01）：一切格子终态出分；人工元素仅保留资格审核的
 *  「建议否决（需人工确认）」。 */
export function cellStyle(cell: MatrixCell | undefined, managed = false): { bg: string; label: string; tip: string } {
  if (!cell) return { bg: "#f0f0f0", label: "—", tip: "未评分" };
  if (managed && cell.auto_review_basis === "lightweight") {
    const v3 = (cell.lightweight_schema_version ?? 0) >= 3;
    const tip = v3
      ? "资格二值否决点筛查（确定性预检+每家一次快审）：通过=未发现确定性否决点（不等于确认符合）；存疑=发现确定性不符事实、建议否决（需人工确认），不等于不合格。不阻断计分、排名与价格基准价"
      : "资格轻量预检 + 每家一次快审，不构成完整资格审查；存疑=建议否决（需人工确认），不等于不合格；建议否决仅作报告提示，不阻断计分、排名与价格基准价";
    if (cell.machine_status === "fail")
      // 二值化（决策 0017）：不写"不通过/建议否决"，显示"存疑"（建议否决依据见理由）
      return { bg: "#fff1f0", label: v3 ? "存疑" : "建议否决", tip };
    if (cell.machine_status === "concern")
      return { bg: "#fff7e6", label: "存疑", tip };
    if (cell.machine_status === "not_deeply_reviewed")
      return { bg: "#fafafa", label: "未深评", tip };
    return { bg: "#f6ffed", label: "通过", tip };
  }
  if (managed && cell.auto_review_basis === "fallback") {
    // 技术未完成（系统原因未走完核验）≠ 材料缺口：单独配色与文案，不冠以「已核验（含描述兜底）」
    if (cell.auto_review_technical) {
      const judge = cell.score_type === "veto" || cell.score_type === "match";
      return {
        bg: "#fff7e6",
        label: judge ? "技术未完成" : cell.final_score != null ? `${cell.final_score}` : "技术未完成",
        tip: judge
          ? "自动核验因系统原因未走完（依据见理由抽屉）；未见确定性否决依据，按通过计入。如需完整结论请重新发起评分运行"
          : `自动核验因系统原因未走完（依据见理由抽屉）；已按当前材料计 ${cell.final_score ?? 0} 分。如需完整结论请重新发起评分运行`,
      };
    }
    // R4（2026-12-01）：fallback 格是**终态已定分**——按已见材料/描述计入，
    // 材料完整度标注见理由抽屉（不再有暂定/待复核态）。
    if (cell.auto_review_fallback_kind === "duplicate_summary" || cell.machine_status === "not_deeply_reviewed")
      return { bg: "#fafafa", label: "不适用", tip: "汇总或判断条目，分值已在对应计分项计算，不重复计分" };
    const v = cell.final_score;
    const scored = v != null && Number(v) > 0;
    return {
      bg: scored ? "#eaf7ee" : "#fff7e6",
      label: v != null ? `${v}` : "已核验",
      tip: scored
        ? "已核验（含描述兜底），按已见材料与描述计入；材料完整度见理由"
        : "按已见材料与描述计 0 分（未见相关材料与描述或自动核验受限，详见理由）",
    };
  }
  if (managed && cell.machine_status === "execution_failed")
    return { bg: "#fff1f0", label: "执行失败", tip: "自动评审遇到技术故障，进度已留痕" };
  // 全自动模式终态优先：已自动裁决（LLM 带原文证据或确定性判定）
  if (cell.review_status === "auto_confirmed") {
    if (cell.machine_status === "unverifiable")
      return { bg: "#fffbe6", label: "无法证实", tip: "已完成评审：缺少外部事实记录，现有材料无法证实；不影响参评" };
    if (cell.machine_status === "recommend_reject")
      return { bg: "#fff1f0", label: "建议否决（需人工确认）", tip: "发现确定性不符事实，建议否决（需人工确认），留痕可查" };
    if (cell.machine_status === "fail")
      return { bg: "#fff1f0", label: "不通过", tip: "全自动模式终态：裁决不通过（留痕可查）" };
    return { bg: "#e6f4ff", label: cell.final_score ?? "已裁决", tip: "已自动裁决（LLM 带原文证据，留痕可查）" };
  }
  if (managed) {
    if (cell.review_status === "not_applicable")
      return { bg: "#fafafa", label: "不适用", tip: "系统已确认本条款不适用" };
    return { bg: "#e6f4ff", label: "自动评审中", tip: "正在自动补检证据或复评，尚未形成最终结论" };
  }
  if (cell.score_type === "veto") {
    if (cell.review_status === "human_confirmed" && cell.machine_status === "pass")
      return { bg: "#f6ffed", label: "通过", tip: "已确认通过" };
    if (cell.machine_status === "recommend_reject")
      return { bg: "#fff1f0", label: "建议否决（需人工确认）", tip: "建议否决（需人工确认）" };
    if (cell.review_status === "conflict_flagged")
      return { bg: "#fff7e6", label: "冲突", tip: "存在冲突（依据见理由）" };
    if (cell.machine_status === "need_human") return { bg: "#fff7e6", label: "存疑", tip: "无法自动判定（依据见理由）" };
    return { bg: "#f6ffed", label: "通过", tip: "机器判定通过" };
  }
  if (cell.review_status === "human_confirmed") return { bg: "#f6ffed", label: cell.final_score ?? "✓", tip: "已确认" };
  if (cell.review_status === "human_overridden") return { bg: "#e6f4ff", label: cell.final_score ?? "✓", tip: "已改分" };
  if (cell.review_status === "conflict_flagged") return { bg: "#fff7e6", label: "冲突", tip: "存在冲突（依据见理由）" };
  if (cell.review_status === "ai_suggested")
    return { bg: "#f9f0ff", label: "AI建议", tip: "AI 已给出建议分（未解锁前不展示分值）" };
  if (cell.machine_status === "fail") return { bg: "#fff1f0", label: "不通过", tip: "裁决不通过" };
  if (cell.final_score != null) return { bg: "#fafafa", label: cell.final_score, tip: "确定性计算得分" };
  return { bg: "#fff7e6", label: "存疑", tip: "无证据或无法自动判定（依据见理由）" };
}
