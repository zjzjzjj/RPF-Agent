/** 与后端契约一致的 TS 类型（对应 backend/app/schemas 与 api 层）。 */

export interface Project {
  id: string;
  name: string;
  project_code: string | null;
  purchaser: string | null;
  method: string;
  status: string;
  max_price: string | null;
  currency: string;
  created_at: string;
  updated_at: string;
}

export interface StageState {
  key: string;
  label: string;
  state: "done" | "active" | "blocked" | "pending";
  detail: string;
  todo_count: number;
  /** 可选阶段（如已有模板规则时的招标文件）：pending 不阻塞“下一步” */
  optional?: boolean;
}

export interface Workbench {
  project: Project;
  stages: StageState[];
  blockers: string[];
}

export interface DocumentOut {
  id: number;
  project_id: string;
  bidder_id: number | null;
  kind: string;
  original_filename: string;
  sha256: string;
  page_count: number | null;
  parse_status: string;
  parse_engine: string | null;
  warnings_json: { code: string; message: string }[] | null;
  data_class: string;
  created_at: string;
}

export interface JobOut {
  id: number;
  project_id: string | null;
  kind: string;
  status: string;
  done_steps: number;
  total_steps: number;
  message: string | null;
  result_json: Record<string, unknown> | null;
  error: string | null;
  attempts: number;
  /** 前面还有几个未完成任务（0 = 正在运行或已终态） */
  queue_position?: number;
}

export interface LevelOut {
  id: number;
  level_label: string;
  score_min: string;
  score_max: string;
  description: string;
  source_quote: string | null;
}

export interface CriterionOut {
  id: number;
  package_id: number;
  code: string;
  category: string;
  name: string;
  description: string | null;
  max_score: string | null;
  weight: string | null;
  score_type: string;
  /** 二轴制：评标文件"主/客观分"列值（null=无列，显示"—"不猜） */
  score_column: string | null;
  /** 列值来源：file/llm_copy/inferred（inferred 不作显示来源） */
  score_column_source: string | null;
  is_veto: boolean;
  veto_consequence: string | null;
  required_evidence: string | null;
  source_node_id: string | null;
  source_page: number | null;
  source_quote: string | null;
  status: string;
  origin: string;
  template_code: string | null;
  template_hash: string | null;
  library_version: string | null;
  override_json: Record<string, unknown> | null;
  signoff_json: { by: string; at: string; reason: string } | null;
  p_source: string | null;
  edit_json: Record<string, unknown> | null;
  confidence: number | null;
  sort_order: number;
  levels: LevelOut[];
  checks: { check_type: string; field: string | null; params: Record<string, unknown>; on_fail: string }[];
}

export interface ValidationOut {
  code: string;
  severity: string;
  subject_type: string | null;
  subject_id: number | null;
  message: string;
  hint: string | null;
}

export interface PackageDetail {
  id: number;
  project_id: string;
  version: number;
  status: string;
  origin: string;
  template_id: string | null;
  template_hash: string | null;
  library_version: string | null;
  content_hash: string | null;
  parent_version_id: number | null;
  source_document_id: number | null;
  model: string | null;
  compiled_by: string | null;
  confirmed_by: string | null;
  confirmed_at: string | null;
  frozen_by: string | null;
  frozen_at: string | null;
  criteria: CriterionOut[];
  validations: ValidationOut[];
}

/** 通用评分规则库模板（S0） */
export interface TemplateSummary {
  template_id: string;
  name: string;
  method: string;
  library_version: string;
  criteria_count: number;
  categories_summary: Record<string, number>;
  applicable?: Record<string, string>;
  notes?: string | null;
}

/** 一键启用默认规则（POST /projects/{pid}/rules/use-default-template） */
export interface UseDefaultTemplateResult {
  package_id: number;
  ok: boolean;
  frozen: boolean;
  already_frozen: boolean;
  created: boolean;
  signed_off: number;
  blockers: { code?: string; message?: string; [k: string]: unknown }[];
  validations: { code: string; severity: string; message: string; hint?: string | null }[];
  message?: string | null;
}

/** 自动匹配留下的逐条变更（覆盖 / 弃用 / 追加） */
export interface MergeRecord {
  id: number;
  action: "override" | "keep_template" | "drop_template" | "append_document" | string;
  match_method: string | null;
  similarity: string | null;
  template: { code: string | null; name: string | null };
  document: { code: string | null; name: string | null };
  document_page: number | null;
  quote: string | null;
  confirmed_by: string | null;
  reason: string | null;
  created_at: string | null;
}

export interface TemplateLevel {
  label: string;
  min: string | null;
  max: string | null;
  criteria: string;
}

export interface TemplateCriterion {
  template_code: string;
  category: string;
  name: string;
  score_type: string;
  is_veto: boolean;
  veto_consequence: string | null;
  max_score: string | null;
  description: string | null;
  required_evidence: string | null;
  essential: boolean;
  hint: string | null;
  levels: TemplateLevel[];
  checks: { check_type: string; field: string | null; params: Record<string, unknown>; on_fail: string }[];
  formula: {
    formula_type: string;
    benchmark_method: string;
    k: string;
    upper_bound: string | null;
    lower_bound: string | null;
    rounding: number;
  } | null;
}

export interface TemplateDetail extends TemplateSummary {
  applicable: Record<string, string>;
  notes: string | null;
  criteria: TemplateCriterion[];
}

/** 仓库内固化的法规规则包（GET /rules/law-packs） */
export interface LawPackSummary {
  id: string;
  name: string;
  version: string;
  rule_count: number;
  scope: string | null;
  total_max: number | null;
}

/** 覆盖率报告（S0） */
export interface Coverage {
  total: number;
  document_backed: number;
  template_fallback_signed: number;
  template_fallback_pending: number;
  retired: number;
  manual: number;
  /** 法规来源条目数（P0，免签批）——覆盖率分子必须计入，否则导入法规包后进度条纹丝不动 */
  law: number;
  by_category: Record<string, Record<string, number>>;
  essential_uncovered: string[];
  price_covered: boolean;
  veto_covered_ratio: number;
}

/** 匹配提案（S1）：模板条目 ↔ 编译条目 */
export interface MatchCriterionBrief {
  id: number;
  code: string;
  name: string;
  category: string;
  score_type: string;
  is_veto: boolean;
  max_score: string | null;
  source_page: number | null;
  source_quote: string | null;
  origin: string;
  status: string;
}

export interface MatchPair {
  pair_id: string;
  match_method: string; // exact|deterministic|llm
  similarity: number;
  confidence: number | null;
  rationale: string | null;
  template: MatchCriterionBrief;
  document: MatchCriterionBrief;
}

export interface MatchProposal {
  merge_package_id: number;
  target_package_id: number;
  pairs: MatchPair[];
  unmatched_template: MatchCriterionBrief[];
  unmatched_document: MatchCriterionBrief[];
}

export interface Bidder {
  id: number;
  project_id: string;
  name: string;
  unified_code: string | null;
  bid_price: string | null;
  bid_price_upper: string | null;
  price_breakdown_json: Record<string, unknown> | null;
  price_status: string;
  price_evidence_id: number | null;
  status: string;
}

export interface MatrixCell {
  score_record_id: number;
  criterion_code: string;
  criterion_name: string;
  category: string;
  score_type: string;
  max_score: string | null;
  final_score: string | null;
  machine_score: string | null;
  review_status: string;
  evidence_status: string;
  veto_flag: boolean;
  machine_status: string | null;
  auto_review_basis?: string | null;
  auto_review_fallback_kind?: string | null;
  /** 轻量 payload schema_version（3=二值化；1/2=旧三态口径） */
  lightweight_schema_version?: number | null;
}

export interface Matrix {
  run_id: number;
  bidders: { bidder_id: number; name: string; status: string }[];
  criteria: {
    criterion_id: number;
    code: string;
    name: string;
    category: string;
    score_type: string;
    max_score: string | null;
  }[];
  cells: Record<string, Record<string, MatrixCell>>;
}

export interface ScoreOut {
  id: number;
  run_id: number;
  bidder_id: number;
  criterion_id: number;
  rule_version: number;
  package_content_hash: string | null;
  max_score: string | null;
  score_type: string | null;
  veto_flag: boolean;
  machine_score: string | null;
  machine_status: string | null;
  ai_suggested_score: string | null;
  ai_level_label: string | null;
  ai_reasoning: string | null;
  ai_confidence: number | null;
  human_score: string | null;
  human_level_label: string | null;
  final_score: string | null;
  evidence_status: string;
  review_status: string;
  ai_revealed_at: string | null;
  evaluator_actor: string | null;
  confirm_time: string | null;
  warnings_json: { message?: string; formula_explanation?: string; verdict_source?: string }[] | null;
  auto_review?: AutoReviewMetadata | null;
  /** 工作台展示用（只读关联信息） */
  criterion_code: string | null;
  criterion_name: string | null;
  category: string | null;
  required_evidence: string | null;
  source_quote: string | null;
  source_page: number | null;
  levels: { label: string; min: string; max: string; criteria: string }[];
  bidder_name: string | null;
}

export interface AutoReviewMetadata {
  state?: string;
  basis?: string;
  attempts?: number;
  reasoning?: string;
  error?: string;
  error_code?: string;
  calculation?: string | Record<string, unknown> | null;
  confirmed_absent?: boolean;
  coverage_complete?: boolean;
  material_review_pending?: {
    /** 触发原因分类：reading_incomplete=系统没读完；confirmed_absent/rule_zero=确实缺件 */
    reason_code?: string;
    /** 真实技术原因（含读取进度），区别于对外通用文案 */
    reason?: string;
    value?: string | null;
    value_role?: string;
    required_materials?: string[];
    /** 送入视觉复核的页面（不是证据页，界面须分别标注） */
    candidate_pages?: { document_id: number; page_no: number }[];
    terminal?: boolean;
    /** 读取进度：让「没读完」可量化 */
    unreadable_page_count?: number;
    ocr_attempted?: number;
    ocr_unattempted?: number;
  };
  attempt_history?: { round: number; state: string; error?: string }[];
  visual_evidence?: {
    document_id: number;
    page_no: number;
    observation: string;
    sha256?: string | null;
    image_sha256?: string | null;
  }[];
  /** basis === "lightweight" 时的资格轻量预检负载（qualification_light.cell_payload） */
  lightweight?: {
    schema_version?: number;
    status?: string;
    reason?: string;
    deterministic?: string | null;
    quick?: string | null;
    quick_state?: string | null;
    input_complete?: boolean;
    method?: string;
    reject_source?: string | null;
    /** 快审带逐字核验的反面引文（仅 fail 且 reject_source === "llm" 时非空） */
    reject_quotes?: { quote: string; document_id: number; page_no: number }[];
    /** v3：pass 格里"AI 未真正查验"的（签章/未覆盖/快审失败/引文未核验） */
    needs_human_check?: boolean;
  } | null;
}

export interface Citation {
  id: number;
  document_id: number | null;
  page_no: number | null;
  node_id: string | null;
  quote: string;
  bbox_json: number[][] | null;
  page_size_json: number[] | null;
  verified: boolean;
  verify_method: string | null;
  candidates_json: { page_no: number; quote: string }[] | null;
  citation_role: string;
  created_by: string;
}

export interface RankingRow {
  rank: number | null;
  /** 参考名次＝原排序位次：正式名次（rank）为 null 时照发，仅供人工定位，
   *  不构成评审结论；完整运行时 reference_rank === rank。 */
  reference_rank: number | null;
  bidder_id: number;
  bidder_name: string;
  bid_price: string | null;
  total: string;
  tech_total: string;
  commercial_total: string;
  price_score: string | null;
  status: string;
  veto_flag: boolean;
  tie_break_level: number | null;
  tie_explanations: string[];
  missing_final: string[];
  breakdown: {
    criterion: string;
    code: string;
    category: string;
    final_score: string | null;
    review_status: string;
    veto: boolean;
  }[];
}

export interface Ranking {
  run_id: number | null;
  rows: RankingRow[];
  warnings: string[];
  is_final?: boolean;
  provisional?: boolean;
}

export interface AutomationProgress {
  expected: number;
  completed: number;
  failed: number;
  material_pending?: number;
  remaining: number;
  resumable: boolean;
  last_error: string | null;
  failure_policy?: "stop" | "continue";
  skipped?: number;
  processed?: number;
  pending?: number;
  execution_finished?: boolean;
  result_available?: boolean;
  is_final?: boolean;
  execution_progress?: ExecutionProgress | null;
}

export interface ExecutionFailure {
  collection_id: number;
  batch_key: string;
  batch_index: number | null;
  criterion_id: number;
  bidder_id: number | null;
  documents: { document_id: number; filename: string | null; page_numbers: number[] }[];
  code: string;
  message: string;
  covered?: boolean;
  resolved?: boolean;
}

export interface ExecutionProgress {
  executor_version: number;
  phase: string;
  qualification_mode?: "light" | "full";
  count_deterministic_mode?: "off" | "shadow" | "on";
  collections_total: number;
  collections_ready: number;
  batches_total: number;
  batches_completed: number;
  batches_running: number;
  batches_pending?: number;
  batches_failed: number;
  batches_failed_historical?: number;
  requests_queued?: number;
  requests_inflight?: number;
  request_scope?: "run" | "collection";
  read_units_total: number;
  read_units_completed: number;
  read_pages_total?: number;
  read_pages_completed?: number;
  failures?: ExecutionFailure[];
  historical_failures?: ExecutionFailure[];
  last_progress_at: string | null;
  metrics: Record<string, number>;
}

export interface EvaluationRun {
  id: number;
  status: string;
  package_version: number;
  automation?: AutomationProgress | null;
  executor_version?: number;
  execution_progress?: ExecutionProgress | null;
}

// ---------------------------------------------------------------------------
// 评分结果聚合（GET /runs/{run_id}/score-summary）
// ---------------------------------------------------------------------------
export type SummaryItemState = "scored" | "missing_final" | "veto" | "match" | "not_run";

export interface SummaryDeduction {
  kind: "points" | "undetermined" | "n_a";
  points: string | null;
  formula: string | null;
}

export interface SummaryReason {
  ai_reasoning: string | null;
  ai_reasoning_chars: number;
  truncated: boolean;
  machine_reason: string | null;
  human_reason: string | null;
  human_action: string | null;
  human_actor: string | null;
  human_at: string | null;
  unresolved: string | null;
}

export interface SummaryCitation {
  id: number;
  document_id: number | null;
  page_no: number | null;
  node_id: string | null;
  quote: string | null;
  verified: boolean;
  verify_method: string | null;
  bbox_json: number[][] | null;
  page_size_json: number[] | null;
  citation_role: string;
  created_by: string;
}

export interface CommitteeMember {
  judge_no: number | null;
  score: string | null;
  level_label: string | null;
  status: string | null;
  insufficient: boolean;
  dropped: boolean;
  warnings: string[];
  cluster_chars: number | null;
}

export interface SummarySubScore {
  name: string;
  score: number | string | null;
  max: number | string | null;
}

export interface SummaryArtifact {
  artifact: string;
  found: boolean;
  quote: string | null;
}

export interface SummaryItem {
  criterion_id: number;
  score_record_id: number | null;
  code: string;
  name: string;
  category: string;
  score_type: string;
  /** 旧口径（score_type 派生，兼容保留）：verdict＝只出结论不计分 */
  side: "subjective" | "objective" | "verdict";
  /** 方法轴：执行方式三标签（AI评审/规则评审/混合（AI核验事实+规则计数）） */
  scoring_method: string;
  /** 口径轴：评标文件"主/客观分"列值；"—"＝文件无该列（不猜） */
  scoring_basis: "主观" | "客观" | "—";
  /** 列值来源：file=骨架列解析（权威）/llm_copy=LLM 照抄/inferred=推断（不作显示）/null */
  scoring_basis_source: "file" | "llm_copy" | "inferred" | null;
  is_veto: boolean;
  bucket: string;
  state: SummaryItemState;
  max_score: string | null;
  max_score_source: "snapshot" | "criterion" | null;
  final: string | null;
  machine_score: string | null;
  machine_status: string | null;
  ai_suggested: string | null;
  ai_level_label: string | null;
  ai_confidence: number | null;
  human_score: string | null;
  human_level_label: string | null;
  review_status: string;
  auto_review?: AutoReviewMetadata | null;
  evidence_status: "verified" | "unverified" | "none";
  verdict: string | null;
  /** 判定来源（仅 veto/match 有值）：llm＝AI 裁决（可能带引文），machine＝确定性判定（过程即证据，设计上无引文）。
   *  旧后端缺该字段时按 "machine" 处理（见 utils/evidenceText.ts）。 */
  verdict_source?: "llm" | "machine" | null;
  deduction: SummaryDeduction;
  reason: SummaryReason;
  ai_locked: boolean;
  committee: CommitteeMember[];
  sub_scores: SummarySubScore[];
  artifacts_check: SummaryArtifact[];
  /** 资格轻量预检条目（lightweight 运行）；legacy 四态运行无此字段 */
  lightweight?: boolean;
  /** 轻量 payload schema_version：3=二值化否决点筛查（通过=未见否决点/存疑=建议否决）；1/2=旧三态口径 */
  lightweight_schema_version?: number | null;
  /** 二值化 pass 格里"AI 未真正查验"的（签章/未覆盖/快审失败/引文未核验）→ 待人工核对注记 */
  needs_human_check?: boolean | null;
  evidence: {
    status: string;
    verified_count: number;
    total_count: number;
    citations: SummaryCitation[];
  };
  source: {
    source_quote: string | null;
    source_page: number | null;
    source_node_id: string | null;
    levels: { label: string; min: string; max: string; criteria: string }[];
  };
}

export interface SummaryBucket {
  key: string;
  label: string;
  kind: "score" | "verdict";
  max: string | null;
  score: string | null;
  all_items_score: string | null;
  item_count: number;
  scored_count: number;
  missing_count: number;
  subjective_count: number;
  objective_count: number;
  /** 二轴制：口径轴"—"（文件无列）计数（旧数据缺省按 0） */
  unlabeled_count?: number;
  /** 二轴制：方法轴计数（AI评审/规则评审/混合） */
  ai_count?: number;
  rule_count?: number;
  mixed_count?: number;
  verdicts: Record<string, number> | null;
  items: SummaryItem[];
}

export interface BidderSummary {
  bidder_id: number;
  name: string;
  state: "scored" | "excluded";
  excluded_reason: string | null;
  bid_price: string | null;
  bid_price_is_run_snapshot: boolean;
  bidder_status: string;
  bidder_status_is_run_snapshot: boolean;
  rank: number | null;
  veto_flag: boolean;
  /** 每家资格建议汇总（lightweight 运行；full 模式为 null）：v3 二值化=任一确定性否决点→reject（存疑/建议否决），
   *  否则 pass（通过，附 manual_check_count 待人工核对注记）；v1/v2 旧三态投影不变 */
  qualification_suggestion?: {
    code: "pass" | "concern" | "reject";
    label: string;
    /** v3：确定性否决点条数 */
    reject_count?: number;
    /** v3：通过时"AI 未真正查验"条数（待人工核对注记） */
    manual_check_count?: number;
  } | null;
  tie_break_level: number | null;
  tie_explanations: string[];
  summary: {
    total: string;
    price_score: string | null;
    tech_score: string;
    commercial_score: string;
    other_score: string;
    bucket_sum: string;
    consistent: boolean;
    total_items: number;
    scored_items: number;
    missing_count: number;
    missing_criteria: string[];
  } | null;
  buckets: SummaryBucket[];
}

export interface SummaryRun {
  id: number;
  status: string;
  ready: boolean;
  incomplete_reason: string | null;
  package_id: number;
  package_version: number;
  package_content_hash: string | null;
  package_origin: string | null;
  llm_provider: string | null;
  llm_model: string | null;
  stages: string[];
  bidder_ids: number[];
  auto_dropped_bidders: string[];
  started_at: string | null;
  finished_at: string | null;
  automation?: AutomationProgress | null;
}

export interface ScoreSummary {
  project_id: string;
  run: SummaryRun;
  generated_at: string;
  criteria_count: number;
  ai_gating: { rule: string; settled_statuses: string[] };
  warnings: string[];
  bidders: BidderSummary[];
}

/** 报告疑问条目：草稿报告把待处置项逐条标出，复核后刷新即为定稿。 */
export interface OpenQuestion {
  kind: string;
  severity: "high" | "medium" | "low";
  label: string;
  action: string;
  machine_message: string;
  bidder: string;
  bidder_id: number;
  score_id: number;
  code: string;
  criterion: string;
  category: string;
  score_type?: string | null;
  is_verdict?: boolean;
  max_score: string | null;
  final_score: string | null;
  machine_status: string | null;
  review_status: string;
  evidence_status: string;
  source_page: number | null;
  source_quote: string | null;
}

export interface ReportProgress {
  total: number;
  settled: number;
  open: number;
  blocking: number;
  by_kind: Record<string, number>;
  criteria_open: number;
}

/** 按评分项聚合的疑问：同一否决条款在每家投标人上各报一条，聚合后可批量裁决。 */
export interface OpenByCriterion {
  code: string;
  criterion: string;
  category: string;
  score_type?: string | null;
  is_verdict?: boolean;
  max_score: string | null;
  kind: string;
  severity: OpenQuestion["severity"];
  label: string;
  action: string;
  bidders: {
    bidder: string;
    bidder_id: number;
    score_id: number;
    final_score: string | null;
    machine_message: string;
  }[];
}

export interface ReportOut {
  status: "draft" | "final" | "partial";
  status_label: string;
  progress: ReportProgress;
  open_questions: OpenQuestion[];
  open_by_criterion: OpenByCriterion[];
  project: { id: string; name: string };
  run: { id: number; status: string; automation?: AutomationProgress | null };
  rule_package: { version: number | null; content_hash: string | null };
  out_of_scope?: { code?: string; name?: string; reason?: string }[];
  qualification_mode?: "light" | "full" | null;
  generated_at: string;
  ranking: Ranking;
}

export interface ReviewQueueItem {
  score_record_id: number;
  bidder_id: number;
  bidder_name: string;
  criterion: string;
  code: string;
  score_type: string;
  priority: number;
  review_status: string;
  machine_status: string | null;
  evidence_status: string;
  ai_confidence: number | null;
}

export interface ModelPreset {
  id: string;
  label: string;
  family: string;
  note?: string;
}

export interface ModelsOut {
  default_model: string;
  api_key_configured: boolean;
  models: ModelPreset[];
}

export const CATEGORY_LABELS: Record<string, string> = {
  qualification: "资格性审查",
  compliance: "符合性审查",
  price: "价格分",
  technical: "技术分",
  commercial: "商务分",
};

/** 矩阵与明细的固定类别顺序（评分矩阵表头按此分组）。 */
export const CATEGORY_ORDER = [
  "qualification",
  "compliance",
  "price",
  "technical",
  "commercial",
] as const;

export const REVIEW_STATUS_LABELS: Record<string, string> = {
  pending: "待确认",
  ai_suggested: "AI 已建议",
  human_confirmed: "已确认",
  human_overridden: "已改分",
  conflict_flagged: "冲突待裁决",
  not_applicable: "不适用",
  auto_confirmed: "已自动裁决",
};

export const MACHINE_STATUS_LABELS: Record<string, string> = {
  pass: "通过",
  fail: "不通过",
  concern: "存疑",
  not_deeply_reviewed: "未深评",
  recommend_reject: "建议否决",
  need_human: "存疑",
  conflict_flagged: "冲突",
  unverifiable: "现有材料无法证实",
  execution_failed: "执行失败",
};

// ---------------------------------------------------------------------------
// 证书核验（查验线，与评分独立）
// ---------------------------------------------------------------------------
export interface CertVerification {
  id: number;
  project_id: string;
  bidder_id: number;
  cert_name: string;
  cert_normalized: string;
  family: string;
  cert_number: string;
  valid_until: string | null;
  source_pages: Record<string, unknown> | null;
  stale: boolean;
  provider: string | null;
  status: "pending" | "verified_valid" | "verified_invalid" | "unknown" | "not_supported";
  mismatch_kind: string | null;
  platform_status: string | null;
  holder_name: string | null;
  platform_valid_until: string | null;
  screenshot_path: string | null;
  note: string | null;
  operator: string | null;
  queried_at: string | null;
  quick_links: { name: string; url: string }[];
}

export interface CertSummaryItem {
  bidder_id: number;
  name: string;
  total: number;
  pending: number;
  valid: number;
  invalid: number;
  unknown: number;
  not_supported: number;
  stale: number;
}

export interface CertRefreshOut {
  bidder_id: number;
  rows: CertVerification[];
}

export interface CertManualVerifyOut {
  id: number;
  status: string;
  mismatch_kind: string | null;
  corrected: boolean;
}
