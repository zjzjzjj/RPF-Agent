import { useState } from "react";
import { Alert, Card, List, Select, Space, Tag, Typography } from "antd";
import type { AutoReviewMetadata } from "../types";
import PdfPageViewer from "./PdfPageViewer";

const BASIS_LABEL: Record<string, string> = {
  evidence: "原文证据核验",
  visual: "原页视觉核验",
  visual_fallback: "原页视觉补核",
  fallback: "评审补充记录",
  external: "外部事实证据边界",
  deterministic: "程序计算",
  absence: "完整材料检索确认缺失",
  lightweight: "资格轻量预检（确定性预检+快审）",
};

export default function AutoReviewDetails({ metadata }: { metadata?: AutoReviewMetadata | null }) {
  const [selectedVisual, setSelectedVisual] = useState(0);
  if (!metadata) return null;
  const visuals = metadata.visual_evidence ?? [];
  const visual = visuals[selectedVisual] ?? visuals[0];
  const rejectQuotes = metadata.lightweight?.reject_quotes ?? [];
  const pending = metadata.material_review_pending;
  const pendingPages = pending?.candidate_pages ?? [];
  // 2026-12-09：区分「系统没读完」与「确实缺件」——此前两种 0 分共用一段
  // 通用文案，用户无从判断该不该追材料（run3 云锦 c26 属前者）。
  const readingIncomplete = pending?.reason_code === "reading_incomplete";
  const evidencePages = Array.from(
    new Map(
      (metadata.visual_evidence ?? []).map((entry) => [
        `${entry.document_id}:${entry.page_no}`,
        { document_id: entry.document_id, page_no: entry.page_no },
      ]),
    ).values(),
  );
  const readingProgress = (() => {
    if (!pending?.unreadable_page_count && pending?.ocr_attempted == null) return null;
    const parts: string[] = [];
    if (pending.unreadable_page_count) parts.push(`扫描/不可读 ${pending.unreadable_page_count} 页`);
    if (pending.ocr_attempted != null) parts.push(`已尝试 OCR ${pending.ocr_attempted} 页`);
    if (pending.ocr_unattempted != null) parts.push(`OCR 未覆盖 ${pending.ocr_unattempted} 页`);
    return parts.length ? `读取进度：${parts.join("、")}` : null;
  })();

  return (
    <Card size="small" title="自动评审记录" style={{ marginBottom: 12 }}>
      <Space direction="vertical" size={8} style={{ width: "100%" }}>
        <Space wrap>
          <Tag color={pending ? "orange" : metadata.state === "completed" ? "green" : "red"}>
            {metadata.state === "completed" ? "自动核验已完成" : "自动评审已完成"}
          </Tag>
          {metadata.basis && <Tag>{BASIS_LABEL[metadata.basis] ?? metadata.basis}</Tag>}
          {metadata.attempts != null && <Typography.Text type="secondary">共评审 {metadata.attempts} 轮</Typography.Text>}
        </Space>
        {metadata.error && <Alert type="error" showIcon message="技术故障" description={metadata.error} />}
        {pending && (
          <Alert
            type="warning"
            showIcon
            message={
              readingIncomplete
                ? "材料未读完，按已见材料与描述计分（终态已定分）"
                : "材料完整度与描述兜底（终态已定分）"
            }
            description={
              <Space direction="vertical" size={4}>
                {/* 2026-12-09：先说清是「系统没读完」还是「确实缺件」。
                    此前只显示通用文案，0 分看起来像评审认定未提供。 */}
                <span>
                  {readingIncomplete ? (
                    <>
                      定性：部分原页为扫描件，系统未能完整读取，
                      <Typography.Text strong>不是</Typography.Text>
                      认定投标人未提供。
                    </>
                  ) : (
                    "定性：已完整读取关联材料，未见细则点名的证明材料。"
                  )}
                </span>
                {pending.reason && (
                  <Typography.Paragraph type="secondary" style={{ whiteSpace: "pre-wrap", marginBottom: 0 }}>
                    读取情况：{pending.reason}
                  </Typography.Paragraph>
                )}
                {readingProgress && (
                  <Typography.Text type="secondary">{readingProgress}</Typography.Text>
                )}
                {pending.required_materials?.length ? (
                  <span>
                    细则点名材料/线索：{pending.required_materials.join("、")}
                    <Typography.Text type="secondary">（取自评分细则文本，非已核实缺失清单）</Typography.Text>
                  </span>
                ) : null}
                {pending.value != null && <span>按已见材料与描述计 {pending.value} 分</span>}
                {/* 证据页与送审页分开：候选页是送进视觉复核的页面，
                    不是证据页，此前混标成「相关原页」误导审计。 */}
                {evidencePages.length > 0 && (
                  <span>已核验证据页 {evidencePages.map((p) => `文件 #${p.document_id} 第 ${p.page_no} 页`).join("、")}</span>
                )}
                {pendingPages.length > 0 && (
                  <span>
                    送视觉复核 {pendingPages.length} 页（{pendingPages
                      .slice(0, 12)
                      .map((page) => `#${page.document_id}-${page.page_no}`)
                      .join("、")}{pendingPages.length > 12 ? " …" : ""}）
                  </span>
                )}
              </Space>
            }
          />
        )}
        {metadata.confirmed_absent && metadata.coverage_complete && (
          <Alert type="info" showIcon message="已完成全部关联材料检索，确认所需证明缺失，按细则形成最终结论。" />
        )}
        {typeof metadata.calculation === "string" && metadata.calculation.trim() && (
          <div>
            <Typography.Text strong>计分复算</Typography.Text>
            <Typography.Paragraph style={{ whiteSpace: "pre-wrap", marginBottom: 0 }}>
              {metadata.calculation}
            </Typography.Paragraph>
          </div>
        )}
        {rejectQuotes.length > 0 && (
          <div>
            <Typography.Text strong>反面引文（逐字核验）</Typography.Text>
            <List
              size="small"
              dataSource={rejectQuotes}
              renderItem={(q, index) => (
                <List.Item>
                  <Space direction="vertical" size={2} style={{ width: "100%" }}>
                    <Typography.Text>
                      {index + 1}. {q.quote}
                    </Typography.Text>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      文件 #{q.document_id} · 第 {q.page_no} 页
                    </Typography.Text>
                  </Space>
                </List.Item>
              )}
            />
          </div>
        )}
        {(metadata.attempt_history?.length ?? 0) > 0 && (
          <List
            size="small"
            header="自动评审过程"
            dataSource={metadata.attempt_history}
            renderItem={(attempt) => (
              <List.Item>
                <Space direction="vertical" size={2}>
                  <Space>
                    <Typography.Text>{attempt.round === 0 ? "初评" : attempt.round == null ? "自动评审" : `第 ${attempt.round} 轮补评`}</Typography.Text>
                    <Tag color={attempt.state === "completed" ? "green" : "orange"}>
                      {attempt.state === "completed" ? "已完成" : "已自动收敛"}
                    </Tag>
                  </Space>
                  {attempt.error && <Typography.Text type="secondary">{attempt.error}</Typography.Text>}
                </Space>
              </List.Item>
            )}
          />
        )}
        {visual && (
          <>
            <Typography.Text strong>视觉核验依据（{visuals.length} 页）</Typography.Text>
            <Select
              style={{ width: "100%" }}
              value={visuals.indexOf(visual)}
              onChange={setSelectedVisual}
              options={visuals.map((entry, index) => ({
                value: index,
                label: `文件 #${entry.document_id} · 第 ${entry.page_no} 页`,
              }))}
            />
            <Typography.Paragraph style={{ whiteSpace: "pre-wrap", marginBottom: 0 }}>
              {visual.observation}
            </Typography.Paragraph>
            {visual.image_sha256 && (
              <Typography.Paragraph type="secondary" copyable={{ text: visual.image_sha256 }} ellipsis style={{ marginBottom: 0 }}>
                页图哈希：{visual.image_sha256}
              </Typography.Paragraph>
            )}
            <PdfPageViewer
              key={`${visual.document_id}-${visual.page_no}`}
              documentId={visual.document_id}
              focusPage={visual.page_no}
              highlights={[]}
              height={420}
            />
          </>
        )}
      </Space>
    </Card>
  );
}
