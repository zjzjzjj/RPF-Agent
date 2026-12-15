"""联合智业（北京联合智业认证有限公司）证书查询适配器。

探活实录（2026-12-14）+ 真案例实测（科通，2026-12-14）：查询系统
zscx.lianhezhiye.cn 为纯 GET、无验证码、无登录——五家机构中唯一 A 级通道：

    GET http://zscx.lianhezhiye.cn/QueryCertification.aspx
        ?language=CHS&CompanyName=<企业全名>&CertifcationNo=<证书编号>

（CertifcationNo 为官方拼写，照抄。）两种模式：
- **编号查询**（cert_number 非空）：结果含该编号 → 按状态定结论；查无且
  发证机构=联合智业 → number_not_found；发证机构不明 → unknown（不猜，
  该证可能由其他机构签发——防假阴性）。
- **企业名查询**（cert_number 空）：返回该企业全部证书行（编号/领域/状态/
  有效期），按认证族匹配（normalize_cert 口径）；族命中+有效 → verified_valid
  并反哺编号；族未命中 → unknown（不代表该企业无此证书——可能他机构签发）。

真案例命中形态（2026-12-14 科通实测）：HTML 表格重复块
「企业名称…社会统一信用代码…证书编号 04324Q33255R2S 认证领域
GB/T19001-2016/ISO9001:2015 证书状态 有效 发证日期 2024-12-30
证书截止有效期 2028-03-21 …」。认不出的形态一律降 unknown/parse_error。
"""
from __future__ import annotations

import re
import time
import urllib.parse

from app.cert_verify import outguard
from app.cert_verify.providers.base import CertVerifyRequest, CertVerifyResult

HOST = "zscx.lianhezhiye.cn"
ISSUER_KEYWORDS = ("联合智业", "UICC", "lianhezhiye")

_NOT_FOUND_RE = re.compile(r"没有找到|没有符合|未查到|无记录|请重新查询")
_RECORD_RE = re.compile(
    r"企业名称\s+(\S+)\s+社会统一信用代码\s+(\S+)\s+"
    r"证书编号\s+(\S+)\s+认证领域\s+(\S+)\s+"
    r"证书状态\s+(\S+)\s+发证日期\s+(\S+)\s+证书截止有效期\s+(\S+)"
)
_STATUS_ABNORMAL_RE = re.compile(r"暂停使用|暂停|撤销|注销")
_STATUS_EXPIRED_RE = re.compile(r"过期|失效")
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def _strip_html(body: str) -> str:
    return _SPACE_RE.sub(" ", _TAG_RE.sub(" ", body or "")).strip()


class UiccProvider:
    """联合智业 A 级纯 GET 通道（编号查询 + 企业名查询双模式）。"""

    slug = "uicc"
    name = "联合智业"
    host = HOST

    def supported(self, req: CertVerifyRequest) -> bool:
        if req.family not in ("iso", "cma", "ccc", "cnas"):
            return False
        # 发证机构明确是他家 → 不路由（查无=假阴性）；不明或联合智业 → 路由
        if req.issuer and not any(k in req.issuer for k in ISSUER_KEYWORDS):
            return False
        return bool(req.cert_number) or bool(req.holder_name)

    def verify(self, req: CertVerifyRequest) -> CertVerifyResult:
        if req.cert_number:
            return self._verify_by_number(req)
        return self._verify_by_company(req)

    # -- 编号查询 -----------------------------------------------------------
    def _verify_by_number(self, req: CertVerifyRequest) -> CertVerifyResult:
        params = urllib.parse.urlencode({
            "language": "CHS",
            "CompanyName": req.holder_name or "",
            "CertifcationNo": req.cert_number,
        })
        url = f"http://{HOST}/QueryCertification.aspx?{params}"
        result = self._fetch(url, f"uicc:no:{req.cert_number}")
        if not result.ok and result.error_kind:
            return result

        body = _strip_html(result.raw)
        if _NOT_FOUND_RE.search(body):
            if any(k in req.issuer for k in ISSUER_KEYWORDS):
                # 平台明确「查无」且发证机构=本机构 → 查无此证（确认缺）
                result.status = "verified_invalid"
                result.mismatch_kind = "number_not_found"
                result.platform_status = "查无此证"
            else:
                # 发证机构不明：可能他机构签发，不猜
                result.status = "unknown"
                result.error_kind = "not_found_issuer_unconfirmed"
            return result

        records = _RECORD_RE.findall(body)
        match = [r for r in records if r[2].upper() == req.cert_number.upper()]
        if not match:
            result.status = "unknown"
            result.error_kind = "parse_error" if not records else "not_found_issuer_unconfirmed"
            return result
        return self._verdict_from_record(match[0], result, req)

    # -- 企业名查询 ---------------------------------------------------------
    def _verify_by_company(self, req: CertVerifyRequest) -> CertVerifyResult:
        params = urllib.parse.urlencode({
            "language": "CHS",
            "CompanyName": req.holder_name,
            "CertifcationNo": "",
        })
        url = f"http://{HOST}/QueryCertification.aspx?{params}"
        result = self._fetch(url, f"uicc:name:{req.holder_name}")
        if not result.ok and result.error_kind:
            return result

        body = _strip_html(result.raw)
        if _NOT_FOUND_RE.search(body):
            # 本机构库里无该企业证书——不代表投标证书无效（可能他机构签发）
            result.status = "unknown"
            result.error_kind = "not_found_issuer_unconfirmed"
            result.platform_status = "查无记录"
            return result

        records = _RECORD_RE.findall(body)
        if not records:
            result.status = "unknown"
            result.error_kind = "parse_error"
            return result

        from app.engine.objective import normalize_cert

        family_rows = [r for r in records if normalize_cert(r[3]) == req.normalized]
        if not family_rows:
            result.status = "unknown"
            result.error_kind = "family_not_in_results"
            result.raw = body[-4000:]
            return result
        # 同族多本（旧证已复评/换证）优先取有效的
        valid_row = next((r for r in family_rows if r[4] == "有效"), family_rows[0])
        return self._verdict_from_record(valid_row, result, req)

    # -- 公共 ---------------------------------------------------------------
    def _fetch(self, url: str, cache_key: str) -> CertVerifyResult:
        result = CertVerifyResult(fetched_at=time.time())
        resp = outguard.fetch_json(
            HOST, url, cache_key=cache_key, cache_dir=_cache_dir())
        if not resp["ok"]:
            result.error_kind = resp.get("error") or f"http_{resp.get('status')}"
            result.raw = str(resp.get("body") or "")[:2000]
            return result
        body = str(resp.get("body") or "")
        if body.count("�") > max(20, len(body) // 50):
            result.error_kind = "parse_error"
            result.raw = ""
            return result
        # 保留全文供解析（真案例 25KB 含多本证书记录，截断会丢行）；
        # 落库时服务层只存 raw 尾部 2000 字符（审计够用）。
        result.raw = body
        return result

    def _verdict_from_record(self, record: tuple, result: CertVerifyResult,
                             req: CertVerifyRequest) -> CertVerifyResult:
        """命中记录 → 三态结论。字段：企业名/信用码/编号/领域/状态/发证日/截止日。"""
        holder, _code, cert_no, domain, status, issued, valid_until = record
        result.platform_status = status
        result.platform_valid_until = valid_until
        result.holder_name = holder
        result.matched_fields = {"cert_number": cert_no, "domain": domain,
                                 "issued": issued, "valid_until": valid_until}
        if req.holder_name and req.holder_name[:4] not in holder and \
                holder[:4] not in (req.holder_name or ""):
            # 企业名查询模式下不该走到；编号模式下单位不符→invalid
            result.status = "verified_invalid"
            result.mismatch_kind = "holder_mismatch"
            return result
        if status == "有效":
            result.status = "verified_valid"
        elif _STATUS_ABNORMAL_RE.search(status):
            result.status = "verified_invalid"
            result.mismatch_kind = "status_abnormal"
        elif _STATUS_EXPIRED_RE.search(status):
            result.status = "verified_invalid"
            result.mismatch_kind = "expired"
        else:
            # 已复评等中间态不猜（可能已换证，人工看）
            result.status = "unknown"
            result.error_kind = "status_intermediate"
        return result


def _cache_dir():
    from app import config

    return config.data_dir() / "cert_verify_cache"


from app.cert_verify.providers import register as _register  # noqa: E402

_register(UiccProvider())
