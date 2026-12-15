"""Provider 契约：机构证书查询适配器的统一接口与结果三态。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass
class CertVerifyRequest:
    cert_name: str
    cert_number: str
    holder_name: str = ""
    normalized: str = ""
    family: str = ""
    issuer: str = ""  # 发证机构（证书页/查询截图抽取）——路由防假阴性用


@dataclass
class CertVerifyResult:
    """三态结果：verified_valid / verified_invalid / unknown。

    unknown = 查不到/网络失败/接口形态变化——「机器看不见≠不符合」，不猜。
    verified_invalid 需要 mismatch_kind 佐证（number_not_found/…），无佐证
    的负面观察一律降 unknown。
    """

    status: str = "unknown"
    error_kind: str | None = None
    # host_not_allowed|circuit_open|network_error|parse_error|need_manual|…
    mismatch_kind: str | None = None
    platform_status: str | None = None
    holder_name: str | None = None
    platform_valid_until: str | None = None
    raw: str = ""
    matched_fields: dict = field(default_factory=dict)
    fetched_at: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status in ("verified_valid", "verified_invalid")


@runtime_checkable
class CertVerifyProvider(Protocol):
    """一家发证机构的证书有效性查询适配器。

    verify() 必须：永不抛异常（失败写 error_kind + status=unknown）、
    经 outguard 出网（白名单/限速/缓存/熔断）、只发证书编号+单位名
    （不发文档内容，出网合规口径）。
    """

    slug: str
    name: str
    host: str

    def supported(self, req: CertVerifyRequest) -> bool: ...

    def verify(self, req: CertVerifyRequest) -> CertVerifyResult: ...
