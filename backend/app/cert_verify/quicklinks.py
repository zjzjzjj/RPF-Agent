"""一键查询链接（人工通道）。

探活（2026-12-14）实证五家中四家有反爬/登录/验证码闸，不做程序化查询，
但可以给评委一个预填好参数的查询链接，点开人工查、截图回填。
认E云 cx.cnca.cn 为兜底统一台（人工过极验查询）。
"""
from __future__ import annotations

import urllib.parse

from app.cert_verify.providers.base import CertVerifyRequest

# (机构名, 链接模板) —— {no}=编号（urlencode）、{name}=单位名（urlencode）
_MANUAL_CHANNELS = (
    ("天一正", "http://www.btcc.com.cn/certList.asp"),
    ("兴原认证", "https://www.xqcc.com.cn/xqcc/index/index.html"),
    ("万泰认证",
     "https://www.wit-int.com/?page_id=69229&searchtype=post&search={no}"),
    ("华亿认证", "http://www.hyrzzx.com/index/cert/rzquery/cid/10.html"),
    ("CQC", "https://www.cqc.com.cn/www/col5/index.html"),
    ("认E云", "https://cx.cnca.cn/CertECloud/result/skipResultList"),
)


def quick_links(cert_number: str, cert_name: str = "") -> list[dict]:
    """给一条证书的官方查询入口（人工打开），编号能预填的预填。"""
    no = urllib.parse.quote(cert_number or "")
    links = []
    for name, template in _MANUAL_CHANNELS:
        links.append({"name": name, "url": template.format(no=no, name="")})
    return links
