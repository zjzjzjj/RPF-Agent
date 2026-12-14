import { useEffect, useState } from "react";
import {
  App,
  Button,
  DatePicker,
  Form,
  Input,
  Modal,
  Radio,
  Upload,
} from "antd";
import { InboxOutlined } from "@ant-design/icons";
import type { UploadFile } from "antd";
import { useManualVerify } from "../../api/hooks";
import type { CertVerification } from "../../types";
import dayjs from "dayjs";

interface Props {
  open: boolean;
  row: CertVerification | null;
  bidderName: string;
  onClose: () => void;
}

interface FormValues {
  status: string;
  platform_status: string;
  holder_name: string;
  platform_valid_until: dayjs.Dayjs | null;
  note: string;
}

/** 证书核验人工回填 Modal：状态/平台状态/持证单位/平台有效期/理由/截图。
 * 服务端 mismatch 强制优先于人工选择（corrected=true 时提示已修正）。 */
export default function ManualVerifyModal({ open, row, bidderName, onClose }: Props) {
  const { message } = App.useApp();
  const [form] = Form.useForm<FormValues>();
  const [files, setFiles] = useState<UploadFile[]>([]);
  const manual = useManualVerify();
  const status = Form.useWatch("status", form);

  useEffect(() => {
    if (open && row) {
      form.setFieldsValue({
        status: "unknown",
        platform_status: "",
        holder_name: bidderName,
        platform_valid_until: null,
        note: "",
      });
      setFiles([]);
    }
  }, [open, row, bidderName, form]);

  const needScreenshot = status === "verified_valid" || status === "verified_invalid";

  const submit = async () => {
    if (!row) return;
    const values = await form.validateFields();
    if (needScreenshot && files.length === 0) {
      message.warning("有效/无效结论必须附查询截图");
      return;
    }
    const fd = new FormData();
    fd.append("status", values.status);
    fd.append("note", values.note);
    fd.append("platform_status", values.platform_status || "");
    fd.append("holder_name", values.holder_name || "");
    fd.append(
      "platform_valid_until",
      values.platform_valid_until ? values.platform_valid_until.format("YYYY-MM-DD") : "",
    );
    const raw = files[0]?.originFileObj;
    if (raw) fd.append("screenshot", raw as File);
    const res = await manual.mutateAsync({ vid: row.id, form: fd });
    if (res.corrected) {
      message.warning(`按平台/单位比对结果已修正为「无效」（${res.mismatch_kind}）`);
    } else {
      message.success("已回填");
    }
    onClose();
  };

  return (
    <Modal
      title={row ? `人工回填 · ${row.cert_name}` : "人工回填"}
      open={open}
      onCancel={onClose}
      onOk={submit}
      confirmLoading={manual.isPending}
      width={560}
    >
      <Form form={form} layout="vertical">
        <Form.Item name="status" label="核验结论" rules={[{ required: true }]}>
          <Radio.Group
            options={[
              { label: "有效", value: "verified_valid" },
              { label: "无效（查无/暂停/撤销/单位不符/过期）", value: "verified_invalid" },
              { label: "无法查询 / 查不到", value: "unknown" },
            ]}
          />
        </Form.Item>
        <Form.Item name="platform_status" label="平台状态原文">
          <Input placeholder="如：有效 / 暂停 / 查无此证" />
        </Form.Item>
        <Form.Item name="holder_name" label="平台显示持证单位">
          <Input placeholder="与投标人名不一致将判无效" />
        </Form.Item>
        <Form.Item name="platform_valid_until" label="平台显示有效期至">
          <DatePicker style={{ width: "100%" }} />
        </Form.Item>
        <Form.Item
          name="note"
          label="理由（必填）"
          rules={[{ required: true, message: "请填写核验理由" }]}
        >
          <Input.TextArea rows={3} placeholder="查询过程与结论依据" />
        </Form.Item>
        <Form.Item
          label={`查询截图${needScreenshot ? "（必填）" : "（可选）"}`}
          extra="仅支持 png/jpg/jpeg，≤5MB"
        >
          <Upload.Dragger
            accept=".png,.jpg,.jpeg"
            maxCount={1}
            fileList={files}
            beforeUpload={() => false}
            onChange={({ fileList }) => setFiles(fileList)}
          >
            <p className="ant-upload-drag-icon">
              <InboxOutlined />
            </p>
            <p className="ant-upload-text">点击或拖拽上传查询结果截图</p>
          </Upload.Dragger>
        </Form.Item>
      </Form>
    </Modal>
  );
}
