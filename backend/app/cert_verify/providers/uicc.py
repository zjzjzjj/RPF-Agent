"""联合智业（北京联合智业认证有限公司）证书查询适配器。

探活实录（2026-12-14）：查询系统 zscx.lianhezhiye.cn 为纯 GET、无验证码、
无登录——五家中唯一 A 级通道：

    GET http://zscx.lianhezhiye.cn/QueryCertification.aspx
        ?language=CHS&CompanyName=<企业全名>&CertifcationNo=<证书编号>

（CertifcationNo 为官方拼写，照抄。）命中形态尚无真实样本（探活只拿到
「没有找到符合查询条件的证书」文案），故解析保守：认不出形态一律降
unknown/parse_error，不猜。
"""
from __future__ import annotations

import re
import time
import urllib.parse

from app.cert_verify import outguard
from app.cert_verify.providers.base import CertVerifyRequest, CertVerifyResult

HOST = "zscx.lianhezhiye.cn"
_NOT_FOUND_RE = re.compile(r"没有找到|没有符合|未查到|无记录|请重新查询")
_STATUS_RE = re.compile(r"(暂停使用|暂停|撤销|注销|过期失效|过期|有效)")
_DATE_RE = re.compile(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})")


class UiccProvider:
    """联合智业 A 级纯 GET 通道。"""

    slug = "uicc"
    name = "联合智业"
    host = HOST

    def supported(self, req: CertVerifyRequest) -> bool:
        # 只认体系/产品证书编号查询；无编号不查（不猜）
        return bool(req.cert_number) and req.family in ("iso", "cma", "ccc", "cnas")

    def verify(self, req: CertVerifyRequest) -> CertVerifyResult:
        params = urllib.parse.urlencode({
            "language": "CHS",
            "CompanyName": req.holder_name or "",
            "CertifcationNo": req.cert_number,
        })
        url = f"http://{HOST}/QueryCertification.aspx?{params}"
        resp = outguard.fetch_json(
            HOST, url,
            cache_key=f"uicc:{req.cert_number}",
            cache_dir=_cache_dir(),
        )
        result = CertVerifyResult(fetched_at=time.time())
        if not resp["ok"]:
            result.error_kind = resp.get("error") or f"http_{resp.get('status')}"
            result.raw = str(resp.get("body") or "")[:2000]
            return result

        body = str(resp.get("body") or "")
        result.raw = body[-4000:]
        # GBK 页被 utf-8 替换字符污染时无法判定 → parse_error 降 unknown，不猜
        if body.count("�") > max(20, len(body) // 50):
            result.error_kind = "parse_error"
            return result

        if _NOT_FOUND_RE.search(body):
            # 平台明确「没有找到」= 查无此证（确认缺，非机器看不见）
            result.status = "verified_invalid"
            result.mismatch_kind = "number_not_found"
            result.platform_status = "查无此证"
            return result

        # 命中形态无真实样本：出现编号 + 状态词才敢定结论
        if req.cert_number.upper() not in body.upper():
            result.error_kind = "parse_error"
            return result
        status_match = _STATUS_RE.search(body)
        if status_match is None:
            result.error_kind = "parse_error"
            return result

        platform_status = status_match.group(1)
        result.platform_status = platform_status
        result.matched_fields = {"cert_number": req.cert_number}
        date_match = _DATE_RE.search(body)
        if date_match:
            result.platform_valid_until = "-".join(
                [date_match.group(1), date_match.group(2).zfill(2),
                 date_match.group(3).zfill(2)])

        holder_hit = req.holder_name and req.holder_name[:4] in body
        result.holder_name = req.holder_name if holder_hit else None

        if platform_status == "有效":
            result.status = "verified_valid"
        elif platform_status in ("暂停使用", "暂停", "撤销", "注销"):
            result.status = "verified_invalid"
            result.mismatch_kind = "status_abnormal"
        elif platform_status in ("过期失效", "过期"):
            result.status = "verified_invalid"
            result.mismatch_kind = "expired"
        else:  # pragma: no cover - 正则已闭合
            result.error_kind = "parse_error"
        return result


def _cache_dir():
    from app import config

    return config.data_dir() / "cert_verify_cache"


from app.cert_verify.providers import register as _register  # noqa: E402

_register(UiccProvider())
