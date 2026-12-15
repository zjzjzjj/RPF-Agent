"""北京天一正认证中心（BTCC）证书查询适配器。

探活实录（2026-12-15，服务器侧）：站点 http://www.btcc.com.cn 仅 HTTP 可达
（HTTPS 000），无验证码、无登录、无 JS 盾——查询通道：

    POST http://www.btcc.com.cn/certList.asp
    Content-Type: application/x-www-form-urlencoded
    body: ProjregID=<证书编号>   或   CAName=<企业全名>

命中形态（2026-12-15 诚道 02623Q30431R5M-HZ 实测）：结果页分两区
「1.有效证书」「2.无效证书」，每本证书一个 table 块，字段行：
企业名称/统一社会信用代码/证书编号/认可机构/省份/认证领域/证书有效期
（`2023-03-20 ~ 2026-04-19`）/证书状态（有效 / 注销（2026-04-19））。
查无 → `alert('没有查询到相关信息！')`。

真案例发现：标书里 02623Q30431R5M-HZ 状态=注销（2026-04-19），同企业
ISO9001 现证为 02626Q00487R601（2026-04-20~2029-04-19 有效）——换证留痕。

语义与 UICC 一致：查无且发证机构=天一正 → number_not_found；机构不明 →
unknown 不猜（防假阴性）；企业名模式只产正向确认（族命中+有效 → valid），
族未命中/无有效行 → unknown。
"""
from __future__ import annotations

import re
import time
import urllib.parse

from app.cert_verify import outguard
from app.cert_verify.providers.base import CertVerifyRequest, CertVerifyResult

HOST = "www.btcc.com.cn"
ISSUER_KEYWORDS = ("天一正", "BTCC", "btcc.com.cn")

_NOT_FOUND_RE = re.compile(r"没有查询到|没有找到|无记录")
# 压平后的字段序列（2026-12-15 诚道实测）：
# 企业名称 X 统一社会信用代码 Y 证书编号 Z 认可机构 CNAS 省 份 浙江
# 认证领域 质量管理体系(...) 证书有效期 A ~ B 证书状态 S
_RECORD_RE = re.compile(
    r"企业名称\s+(\S+)\s+统一社会信用代码\s+(\S+)\s+证书编号\s+(\S+)"
    r"\s+认可机构\s+\S+\s+省\s*份\s+\S+"
    r"\s+认证领域\s+(.+?)\s+证书有效期\s+(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})"
    r"\s+证书状态\s+(\S+)",
    re.S,
)
_STATUS_ABNORMAL_RE = re.compile(r"注销|撤销|暂停")
_STATUS_EXPIRED_RE = re.compile(r"过期|失效")
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def _strip_html(body: str) -> str:
    return _SPACE_RE.sub(" ", _TAG_RE.sub(" ", body or "")).strip()


class BtccProvider:
    """天一正 A 级纯表单 POST 通道（编号查询 + 企业名查询双模式）。"""

    slug = "btcc"
    name = "天一正"
    host = HOST

    def supported(self, req: CertVerifyRequest) -> bool:
        if req.family not in ("iso", "cma", "ccc", "cnas"):
            return False
        # 发证机构明确是他家 → 不路由（防假阴性）；不明或天一正 → 路由
        if req.issuer and not any(k in req.issuer for k in ISSUER_KEYWORDS):
            return False
        return bool(req.cert_number) or bool(req.holder_name)

    def verify(self, req: CertVerifyRequest) -> CertVerifyResult:
        field = "ProjregID" if req.cert_number else "CAName"
        value = req.cert_number or req.holder_name
        url = f"http://{HOST}/certList.asp"
        data = urllib.parse.urlencode({field: value}).encode("utf-8")
        result = self._fetch(url, data, f"btcc:{field}:{value}")
        if not result.ok and result.error_kind:
            return result

        body = _strip_html(result.raw)
        if _NOT_FOUND_RE.search(body):
            if any(k in req.issuer for k in ISSUER_KEYWORDS):
                result.status = "verified_invalid"
                result.mismatch_kind = "number_not_found"
                result.platform_status = "查无此证"
            else:
                result.status = "unknown"
                result.error_kind = "not_found_issuer_unconfirmed"
            return result

        records = _RECORD_RE.findall(body)
        if not records:
            result.status = "unknown"
            result.error_kind = "parse_error"
            return result

        if req.cert_number:
            match = [r for r in records if r[2].upper() == req.cert_number.upper()]
            if not match:
                # 结果里有记录但没有该编号（企业名查询带出了别的编号）
                if any(k in req.issuer for k in ISSUER_KEYWORDS):
                    result.status = "verified_invalid"
                    result.mismatch_kind = "number_not_found"
                    result.platform_status = "查无此证"
                else:
                    result.status = "unknown"
                    result.error_kind = "not_found_issuer_unconfirmed"
                return result
            return self._verdict(match[0], result, req)

        # 企业名模式：族匹配（认证领域字段 r[3]），优先有效且未过期的行
        from app.engine.objective import normalize_cert

        family_rows = [r for r in records if normalize_cert(r[3]) == req.normalized]
        if not family_rows:
            result.status = "unknown"
            result.error_kind = "family_not_in_results"
            return result
        today = time.strftime("%Y-%m-%d")
        valid_row = next(
            (r for r in family_rows if not _STATUS_ABNORMAL_RE.search(r[6])
             and not _STATUS_EXPIRED_RE.search(r[6]) and r[5] >= today),
            None,
        )
        if valid_row is None:
            # 该族在本机构库无有效行——企业名模式不产负向结论（他机构可能有现证）
            result.status = "unknown"
            result.error_kind = "family_not_valid"
            return result
        return self._verdict(valid_row, result, req)

    # -- 公共 ---------------------------------------------------------------
    def _fetch(self, url: str, data: bytes, cache_key: str) -> CertVerifyResult:
        result = CertVerifyResult(fetched_at=time.time())
        resp = outguard.fetch_json(
            HOST, url, method="POST", data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            cache_key=cache_key, cache_dir=_cache_dir())
        if not resp["ok"]:
            result.error_kind = resp.get("error") or f"http_{resp.get('status')}"
            result.raw = str(resp.get("body") or "")[:2000]
            return result
        body = str(resp.get("body") or "")
        result.raw = body
        if body.count("�") > max(20, len(body) // 50):
            result.error_kind = "parse_error"
            result.raw = ""
        return result

    def _verdict(self, record: tuple, result: CertVerifyResult,
                 req: CertVerifyRequest) -> CertVerifyResult:
        """记录字段：企业名/信用码/编号/认证领域/有效期起/有效期止/状态。"""
        holder, _code, cert_no, _domain, valid_from, valid_until, status = record
        result.platform_status = status
        result.platform_valid_until = valid_until
        result.holder_name = holder
        result.matched_fields = {"cert_number": cert_no, "domain": _domain,
                                 "valid_from": valid_from,
                                 "valid_until": valid_until}
        if req.holder_name and req.holder_name[:4] not in holder and \
                holder[:4] not in req.holder_name:
            result.status = "verified_invalid"
            result.mismatch_kind = "holder_mismatch"
            return result
        if _STATUS_ABNORMAL_RE.search(status):
            result.status = "verified_invalid"
            result.mismatch_kind = "status_abnormal"
        elif _STATUS_EXPIRED_RE.search(status) or valid_until < time.strftime("%Y-%m-%d"):
            result.status = "verified_invalid"
            result.mismatch_kind = "expired"
        elif status == "有效":
            result.status = "verified_valid"
        else:
            result.status = "unknown"
            result.error_kind = "status_intermediate"
        return result


def _cache_dir():
    from app import config

    return config.data_dir() / "cert_verify_cache"


from app.cert_verify.providers import register as _register  # noqa: E402

_register(BtccProvider())
