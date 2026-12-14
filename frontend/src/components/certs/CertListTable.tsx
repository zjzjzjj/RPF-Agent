import { Button, Image, Space, Table, Tag, Tooltip, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import type { CertVerification } from "../../types";

const STATUS_TAG: Record<string, { label: string; color: string }> = {
  pending: { label: "待核验", color: "default" },
  verified_valid: { label: "有效", color: "success" },
  verified_invalid: { label: "无效", color: "error" },
  unknown: { label: "查不到", color: "warning" },
  not_supported: { label: "认E云不覆盖", color: "processing" },
};

const MISMATCH_LABEL: Record<string, string> = {
  number_not_found: "查无此证",
  status_abnormal: "状态异常",
  holder_mismatch: "单位不符",
  expired: "已过期",
};

interface Props {
  rows: CertVerification[];
  loading?: boolean;
  onBackfill: (row: CertVerification) => void;
}

/** 证书核验清单表格：状态 Tag / 异常 Tag / 截图预览 / 回填入口。 */
export default function CertListTable({ rows, loading, onBackfill }: Props) {
  const columns: ColumnsType<CertVerification> = [
    {
      title: "证书名",
      dataIndex: "cert_name",
      render: (name: string, row) => (
        <Space direction="vertical" size={0}>
          <Typography.Text>{name}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {row.cert_normalized} · {row.family.toUpperCase()}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "证书编号",
      dataIndex: "cert_number",
      render: (num: string) =>
        num ? (
          <Typography.Text copyable={{ text: num }} style={{ fontFamily: "monospace" }}>
            {num}
          </Typography.Text>
        ) : (
          <Tooltip title="未抽取到编号（扫描件常见），可回填时人工补录">
            <Typography.Text type="secondary">（待补录）</Typography.Text>
          </Tooltip>
        ),
    },
    {
      title: "有效期至",
      dataIndex: "valid_until",
      render: (v: string | null) => v || "—",
    },
    {
      title: "状态",
      dataIndex: "status",
      render: (status: string) => {
        const t = STATUS_TAG[status] ?? { label: status, color: "default" };
        return <Tag color={t.color}>{t.label}</Tag>;
      },
    },
    {
      title: "异常",
      dataIndex: "mismatch_kind",
      render: (k: string | null) =>
        k ? <Tag color="error">{MISMATCH_LABEL[k] ?? k}</Tag> : "—",
    },
    {
      title: "来源",
      dataIndex: "provider",
      render: (p: string | null) =>
        p === "manual" ? (
          <Tag>人工回填</Tag>
        ) : p && p.startsWith("auto:") ? (
          <Tag color="blue">{p.slice(5)}</Tag>
        ) : (
          "—"
        ),
    },
    {
      title: "截图",
      dataIndex: "screenshot_path",
      render: (_: unknown, row) =>
        row.screenshot_path ? (
          <Image
            src={`/api/certs/${row.id}/screenshot`}
            width={48}
            height={36}
            style={{ objectFit: "cover" }}
            alt="查询截图"
          />
        ) : (
          "—"
        ),
    },
    {
      title: "官方查询",
      key: "quick",
      render: (_: unknown, row) => (
        <Space direction="vertical" size={0}>
          {(row.quick_links ?? []).slice(0, 3).map((link) => (
            <Typography.Link key={link.name} href={link.url} target="_blank" style={{ fontSize: 12 }}>
              {link.name}
            </Typography.Link>
          ))}
        </Space>
      ),
    },
    {
      title: "操作",
      key: "action",
      render: (_: unknown, row) => (
        <Button size="small" onClick={() => onBackfill(row)}>
          回填
        </Button>
      ),
    },
  ];

  return (
    <Table<CertVerification>
      rowKey="id"
      size="small"
      loading={loading}
      columns={columns}
      dataSource={rows.map((r) => ({ ...r, style: undefined }))}
      pagination={false}
      rowClassName={(row) => (row.stale ? "cert-stale-row" : "")}
      locale={{
        emptyText: "暂无证书记录——点击「刷新清单」从已解析投标文件抽取",
      }}
    />
  );
}
