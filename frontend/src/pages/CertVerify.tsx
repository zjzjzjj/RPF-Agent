import { useState } from "react";
import {
  Alert,
  App,
  Badge,
  Button,
  Card,
  Col,
  List,
  Row,
  Space,
  Tag,
  Typography,
} from "antd";
import { ReloadOutlined, SafetyCertificateOutlined } from "@ant-design/icons";
import { useParams, useSearchParams } from "react-router-dom";
import {
  useBidders,
  useCertList,
  useCertRefresh,
  useCertSummary,
  useCertVerifyJob,
  useCertVisualRead,
} from "../api/hooks";
import { useJobProgress } from "../api/useJobStream";
import CertListTable from "../components/certs/CertListTable";
import ManualVerifyModal from "../components/certs/ManualVerifyModal";
import JobProgress from "../components/JobProgress";
import type { CertVerification } from "../types";

/** 证书核验页（查验线）：与评分完全独立——这里只管「查证书真伪、留痕」，
 * 不发起评分、不改分数。解析完成后清单自动生成，也可手动刷新。 */
export default function CertVerify() {
  const { pid = "" } = useParams();
  const [search] = useSearchParams();
  const { message } = App.useApp();
  const { data: summary = [] } = useCertSummary(pid);
  const { data: bidders = [] } = useBidders(pid);
  const [selected, setSelected] = useState<number | null>(
    Number(search.get("bidder")) || null,
  );
  const { data: rows = [], isLoading } = useCertList(selected);
  const refresh = useCertRefresh();
  const verifyJob = useCertVerifyJob();
  const visualRead = useCertVisualRead();
  const [verifyJobId, setVerifyJobId] = useState<number | null>(null);
  const job = useJobProgress(verifyJobId);
  const [backfillRow, setBackfillRow] = useState<CertVerification | null>(null);

  const bidderName =
    summary.find((s) => s.bidder_id === selected)?.name ??
    bidders.find((b) => b.id === selected)?.name ??
    "";

  const onRefresh = async () => {
    if (selected == null) {
      message.warning("请先在左侧选择投标人");
      return;
    }
    await refresh.mutateAsync(selected);
    message.success("证书清单已更新（人工回填结果保留）");
  };

  const onAutoVerify = async () => {
    if (selected == null) {
      message.warning("请先在左侧选择投标人");
      return;
    }
    const res = await verifyJob.mutateAsync(selected);
    setVerifyJobId(res.job_id);
    message.success("自动查验已发起（与评分并行，查不到的留人工栏）");
  };

  return (
    <Card
      title={
        <Space>
          <SafetyCertificateOutlined />
          证书核验
          <Tag color="blue">查验线 · 与评分独立</Tag>
        </Space>
      }
      extra={
        <Space>
          {verifyJobId != null && <JobProgress job={job} />}
          <Button
            onClick={async () => {
              if (selected == null) return;
              const res = await visualRead.mutateAsync(selected);
              setVerifyJobId(res.job_id);
              message.success("视觉补读已发起（扫描件漏识编号补读，读不出转人工）");
            }}
            loading={visualRead.isPending}
            disabled={selected == null}
          >
            视觉补读
          </Button>
          <Button
            onClick={onAutoVerify}
            loading={verifyJob.isPending}
            disabled={selected == null || (job != null && !["succeeded", "failed", "cancelled"].includes(job.status))}
          >
            自动查验
          </Button>
          <Button
            icon={<ReloadOutlined />}
            onClick={onRefresh}
            loading={refresh.isPending}
            disabled={selected == null}
          >
            刷新清单
          </Button>
        </Space>
      }
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message="核验在评标准备期完成，与评分并行互不阻塞"
        description="清单在标书解析完成后自动生成（也可手动刷新）。请携带证书编号到认E云（cx.cnca.cn）或扫描证书二维码到发证机构查询页核对，把结果与截图回填留痕。认E云不覆盖的证书族（如 CMMI）请走人工核对回填。"
      />
      <Row gutter={16}>
        <Col flex="260px">
          <List
            size="small"
            header={<b>投标人</b>}
            dataSource={summary}
            locale={{ emptyText: "暂无投标人" }}
            renderItem={(item) => (
              <List.Item
                style={{ cursor: "pointer" }}
                onClick={() => setSelected(item.bidder_id)}
                className={selected === item.bidder_id ? "cert-bidder-active" : ""}
              >
                <List.Item.Meta
                  title={item.name}
                  description={
                    <Space size={4} wrap>
                      {item.valid > 0 && <Badge count={`${item.valid}✓`} style={{ backgroundColor: "#52c41a" }} />}
                      {item.invalid > 0 && <Badge count={`${item.invalid}✗`} style={{ backgroundColor: "#ff4d4f" }} />}
                      {item.pending > 0 && <Badge count={`${item.pending}⏳`} style={{ backgroundColor: "#faad14" }} />}
                      {item.unknown > 0 && <Badge count={`${item.unknown}?`} style={{ backgroundColor: "#d9d9d9", color: "#666" }} />}
                      {item.total === 0 && <Typography.Text type="secondary">无证书</Typography.Text>}
                    </Space>
                  }
                />
              </List.Item>
            )}
          />
        </Col>
        <Col flex="auto">
          {selected == null ? (
            <Alert type="info" message="请在左侧选择投标人查看证书清单" />
          ) : (
            <CertListTable
              rows={rows}
              loading={isLoading}
              onBackfill={setBackfillRow}
            />
          )}
        </Col>
      </Row>
      <ManualVerifyModal
        open={backfillRow != null}
        row={backfillRow}
        bidderName={bidderName}
        onClose={() => setBackfillRow(null)}
      />
    </Card>
  );
}
