import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { api, uploadWithProgress } from "../api/client";
import { pickDefaultRun } from "../utils/runs";
import type {
  Bidder,
  CertManualVerifyOut,
  CertRefreshOut,
  CertSummaryItem,
  CertVerification,
  Citation,
  Coverage,
  DocumentOut,
  EvaluationRun,
  ExecutionProgress,
  JobOut,
  LawPackSummary,
  MatchProposal,
  Matrix,
  MergeRecord,
  ModelsOut,
  PackageDetail,
  Project,
  Ranking,
  ReportOut,
  ReviewQueueItem,
  ScoreOut,
  ScoreSummary,
  TemplateDetail,
  TemplateSummary,
  UseDefaultTemplateResult,
  Workbench,
} from "../types";

export function useModels() {
  return useQuery({
    queryKey: ["models"],
    queryFn: () => api.get<ModelsOut>("/models"),
    staleTime: 3600_000,
  });
}

export function useProjects() {
  return useQuery({ queryKey: ["projects"], queryFn: () => api.get<Project[]>("/projects") });
}

export function useProject(pid: string) {
  return useQuery({
    queryKey: ["project", pid],
    queryFn: () => api.get<Project>(`/projects/${pid}`),
    enabled: !!pid,
  });
}

/** 重命名评标项目（PATCH name）。成功后失效列表/详情/工作台缓存（AppShell 头部也走 useProject）。 */
export function useRenameProject() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ pid, name }: { pid: string; name: string }) =>
      api.patch<Project>(`/projects/${pid}`, { name }),
    onSuccess: (project) => {
      qc.invalidateQueries({ queryKey: ["projects"] });
      qc.invalidateQueries({ queryKey: ["project", project.id] });
      qc.invalidateQueries({ queryKey: ["workbench", project.id] });
    },
  });
}

export function useWorkbench(pid: string) {
  return useQuery({
    queryKey: ["workbench", pid],
    queryFn: () => api.get<Workbench>(`/projects/${pid}/workbench`),
    enabled: !!pid,
  });
}

export function useJob(jobId: number | null) {
  return useQuery({
    queryKey: ["job", jobId],
    queryFn: () => api.get<JobOut>(`/jobs/${jobId}`),
    enabled: jobId != null,
    refetchInterval: (query) => {
      const data = query.state.data as JobOut | undefined;
      return data && ["succeeded", "failed", "cancelled"].includes(data.status) ? false : 800;
    },
  });
}

/** 按项目列任务（导入进度持久展示用）；运行中 2s 轮询。 */
export function useProjectJobs(pid: string, kind?: string) {
  return useQuery({
    queryKey: ["projectJobs", pid, kind ?? "all"],
    queryFn: () =>
      api.get<JobOut[]>(`/projects/${pid}/jobs${kind ? `?kind=${kind}` : ""}`),
    enabled: !!pid,
    refetchInterval: (query) => {
      const data = query.state.data as JobOut[] | undefined;
      return data?.some((j) => ["queued", "running"].includes(j.status)) ? 1500 : 6000;
    },
  });
}

/** 服务端配置（上传限额等）；供上传前预检给出即时反馈。 */
export function useHealth() {
  return useQuery({
    queryKey: ["health"],
    queryFn: () => api.get<{ import_max_zip_mb?: number }>("/health"),
    staleTime: 60_000,
  });
}

/** 项目包（zip/rar）重新导入：覆盖输入数据（项目已有评分运行为后端 409）。
 * onProgress 上报上传字节进度（大项目包上传耗时数分钟，必须可见）。 */
export function useImportBundle() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      pid,
      file,
      onProgress,
    }: {
      pid: string;
      file: File;
      onProgress?: (loaded: number, total: number) => void;
    }) => {
      const form = new FormData();
      form.append("file", file);
      return uploadWithProgress<{ project_id: string; job_id: number }>(
        `/projects/${pid}/import-bundle`,
        form,
        onProgress,
      );
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["projectJobs"] });
      qc.invalidateQueries({ queryKey: ["workbench"] });
      qc.invalidateQueries({ queryKey: ["bidders"] });
      qc.invalidateQueries({ queryKey: ["documents"] });
    },
  });
}

export function useDocuments(pid: string) {
  return useQuery({
    queryKey: ["documents", pid],
    queryFn: () => api.get<DocumentOut[]>(`/projects/${pid}/documents`),
    enabled: !!pid,
    refetchInterval: 2000,
  });
}

export function useRules(pid: string) {
  return useQuery({
    queryKey: ["rules", pid],
    queryFn: () => api.get<PackageDetail>(`/projects/${pid}/rules`),
    enabled: !!pid,
  });
}

export function useBidders(pid: string) {
  return useQuery({
    queryKey: ["bidders", pid],
    queryFn: () => api.get<Bidder[]>(`/projects/${pid}/bidders`),
    enabled: !!pid,
    refetchInterval: 3000,
  });
}

export function useRuns(pid: string) {
  return useQuery({
    queryKey: ["runs", pid],
    queryFn: () => api.get<EvaluationRun[]>(`/projects/${pid}/runs`),
    enabled: !!pid,
    refetchInterval: 1500,
  });
}

export function useRunExecutionProgress(runId: number | null, active = false) {
  return useQuery({
    queryKey: ["executionProgress", runId],
    queryFn: () => api.get<ExecutionProgress | null>(`/runs/${runId}/execution-progress`),
    enabled: runId != null,
    refetchInterval: active ? 1500 : false,
  });
}

/**
 * 统一的「当前运行」选择：`?run=` 持久化，自动运行缺省展示最新进度。
 *
 * 评分结果页的矩阵 / 聚合 / 排名 / 报告必须共用同一个 runId——否则会出现
 * 「矩阵是上一次成功的运行、排名是最新那次失败的运行」这类串台。
 */
export function useSelectedRun(pid: string) {
  const { data: runs } = useRuns(pid);
  const [params, setParams] = useSearchParams();
  const raw = params.get("run");
  const parsed = raw != null && raw !== "" ? Number(raw) : null;
  const fallback = pickDefaultRun(runs);
  const runId = parsed != null && Number.isFinite(parsed) ? parsed : (fallback?.id ?? null);
  const setRunId = (id: number | null) => {
    const next = new URLSearchParams(params);
    if (id == null) next.delete("run");
    else next.set("run", String(id));
    setParams(next, { replace: true });
  };
  return {
    runs: runs ?? [],
    runId,
    setRunId,
    run: (runs ?? []).find((r) => r.id === runId) ?? null,
  };
}

/**
 * 评分结果聚合（排名 + 四分桶 + 逐项加减分明细与理由）。
 *
 * `live=true` 时以 4s 间隔轮询——评分运行进行中结果页必须渐进刷新，
 * 否则横幅冻结在 run 创建瞬间的 queued、评分格全「未执行」
 * （2026-10-26 run 54 实证）。仅 ScoreResults 传 live，复核/证据页不受影响。
 */
export function useScoreSummary(runId: number | null, pid: string, opts?: { live?: boolean }) {
  return useQuery({
    queryKey: ["scoreSummary", runId],
    queryFn: () =>
      api.get<ScoreSummary>(`/runs/${runId}/score-summary?project_id=${encodeURIComponent(pid)}`),
    enabled: runId != null && !!pid,
    refetchInterval: opts?.live ? 4000 : false,
  });
}

export function useMatrix(runId: number | null, opts?: { live?: boolean }) {
  return useQuery({
    queryKey: ["matrix", runId],
    queryFn: () => api.get<Matrix>(`/runs/${runId}/matrix`),
    enabled: runId != null,
    refetchInterval: opts?.live ? 4000 : false,
  });
}

export function useScore(scoreId: number | null) {
  return useQuery({
    queryKey: ["score", scoreId],
    queryFn: () => api.get<ScoreOut>(`/scores/${scoreId}`),
    enabled: scoreId != null,
  });
}

export function useScoreEvidence(scoreId: number | null) {
  return useQuery({
    queryKey: ["evidence", scoreId],
    queryFn: () => api.get<Citation[]>(`/scores/${scoreId}/evidence`),
    enabled: scoreId != null,
  });
}

export function useReviewQueue(pid: string) {
  return useQuery({
    queryKey: ["reviewQueue", pid],
    queryFn: () => api.get<{ run_id: number | null; items: ReviewQueueItem[] }>(`/projects/${pid}/review-queue`),
    enabled: !!pid,
  });
}

export function useRanking(pid: string, runId?: number | null) {
  return useQuery({
    queryKey: ["ranking", pid, runId ?? null],
    queryFn: () =>
      api.get<Ranking>(`/projects/${pid}/ranking${runId != null ? `?run_id=${runId}` : ""}`),
    enabled: !!pid,
  });
}

/** 评标报告（草稿/定稿）。有评分运行即可取——草稿把疑问逐条标出。 */
export function useReport(pid: string, runId?: number | null) {
  return useQuery({
    queryKey: ["report", pid, runId ?? null],
    queryFn: () =>
      api.get<ReportOut>(`/projects/${pid}/report${runId != null ? `?run_id=${runId}` : ""}`),
    enabled: !!pid,
    retry: false, // 无运行时后端 404，不适合重试
  });
}

/** 通用评分规则库模板目录（S0） */
export function useTemplates() {
  return useQuery({
    queryKey: ["templates"],
    queryFn: () => api.get<TemplateSummary[]>("/rules/templates"),
    staleTime: 3600_000,
  });
}

export function useTemplate(templateId: string | null) {
  return useQuery({
    queryKey: ["template", templateId],
    queryFn: () => api.get<TemplateDetail>(`/rules/templates/${templateId}`),
    enabled: !!templateId,
    staleTime: 3600_000,
  });
}

/** 仓库内固化的法规规则包目录（导入选择用） */
export function useLawPacks() {
  return useQuery({
    queryKey: ["lawPacks"],
    queryFn: () => api.get<LawPackSummary[]>("/rules/law-packs"),
    staleTime: 3600_000,
  });
}

/** 覆盖率报告（S0） */
export function useCoverage(packageId: number | null) {
  return useQuery({
    queryKey: ["coverage", packageId],
    queryFn: () => api.get<Coverage>(`/rules/packages/${packageId}/coverage`),
    enabled: packageId != null && packageId > 0,
  });
}

/** 匹配提案（S1） */
export function useMatchProposal(mergePackageId: number | null) {
  return useQuery({
    queryKey: ["matchProposal", mergePackageId],
    queryFn: () => api.get<MatchProposal>(`/rules/packages/${mergePackageId}/match-proposal`),
    enabled: mergePackageId != null && mergePackageId > 0,
  });
}

/** 一键启用默认规则：实例化（或复用草稿模板包）→ 全部签批 → 确认 → 冻结。 */
export function useUseDefaultTemplate(pid: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { template_id: string; reason?: string | null }) =>
      api.post<UseDefaultTemplateResult>(`/projects/${pid}/rules/use-default-template`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["rules", pid] });
      qc.invalidateQueries({ queryKey: ["workbench", pid] });
      qc.invalidateQueries({ queryKey: ["coverage"] });
    },
  });
}

/** 停用评分项（仅草稿）：退出计分与冻结快照。 */
export function useRetireCriterion(pid: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, reason }: { id: number; reason: string }) =>
      api.post(`/rules/criteria/${id}/retire`, { reason }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["rules", pid] });
      qc.invalidateQueries({ queryKey: ["coverage"] });
      qc.invalidateQueries({ queryKey: ["workbench", pid] });
    },
  });
}

/** 恢复被停用的评分项（仅草稿）。 */
export function useRestoreCriterion(pid: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, reason }: { id: number; reason: string }) =>
      api.post(`/rules/criteria/${id}/restore`, { reason }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["rules", pid] });
      qc.invalidateQueries({ queryKey: ["coverage"] });
      qc.invalidateQueries({ queryKey: ["workbench", pid] });
    },
  });
}

/** 自动匹配的逐条变更（覆盖 / 弃用 / 追加）。 */
export function useMergeRecords(packageId: number | null) {
  return useQuery({
    queryKey: ["mergeRecords", packageId],
    queryFn: () => api.get<MergeRecord[]>(`/rules/packages/${packageId}/merge-records`),
    enabled: packageId != null && packageId > 0,
  });
}

/** 变更操作的公共封装：成功后失效相关查询。 */
export function useInvalidate() {
  const qc = useQueryClient();
  return (keys: string[]) => keys.forEach((k) => qc.invalidateQueries({ queryKey: [k] }));
}


// ---------------------------------------------------------------------------
// 证书核验（查验线，与评分独立）
// ---------------------------------------------------------------------------
export function useCertSummary(pid: string) {
  return useQuery({
    queryKey: ["certSummary", pid],
    queryFn: () => api.get<CertSummaryItem[]>(`/projects/${pid}/certs/summary`),
    enabled: !!pid,
  });
}

export function useCertList(bidderId: number | null) {
  return useQuery({
    queryKey: ["certList", bidderId],
    queryFn: () => api.get<CertVerification[]>(`/bidders/${bidderId}/certs`),
    enabled: bidderId != null,
  });
}

export function useCertRefresh() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (bidderId: number) =>
      api.post<CertRefreshOut>(`/bidders/${bidderId}/certs/refresh`),
    onSuccess: (out) => {
      qc.invalidateQueries({ queryKey: ["certList", out.bidder_id] });
      qc.invalidateQueries({ queryKey: ["certSummary"] });
    },
  });
}

export function useCertVerifyJob() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (bidderId: number) =>
      api.post<{ job_id: number }>(`/bidders/${bidderId}/certs/verify`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["certList"] });
      qc.invalidateQueries({ queryKey: ["certSummary"] });
    },
  });
}

export function useCertVisualRead() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (bidderId: number) =>
      api.post<{ job_id: number }>(`/bidders/${bidderId}/certs/visual-read`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["certList"] });
      qc.invalidateQueries({ queryKey: ["certSummary"] });
    },
  });
}

export function useManualVerify() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ vid, form }: { vid: number; form: FormData }) =>
      api.upload<CertManualVerifyOut>(`/certs/${vid}/manual`, form),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["certList"] });
      qc.invalidateQueries({ queryKey: ["certSummary"] });
    },
  });
}

export { useMutation, useQueryClient };
