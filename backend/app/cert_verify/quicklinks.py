"""一键查询链接（人工通道），按发证机构优先排序。

探活（2026-12-14/15）：四家有反爬/登录/验证码闸的机构只给链接转人工；
认E云为兜底统一台。2026-12-14 致成实证：通用链接误导评委去错机构查
（华信创发的证在天一正查→查无），故按 source_pages.issuer 把匹配机构排最前。
"""
from __future__ import annotations

import urllib.parse

# (展示名, 机构关键词, 链接模板) —— {no}=编号（urlencode）
_CHANNELS = (
    ("华信创", "华信创", "http://www.hxccc.org/index.php?m=home&c=Lists&a=index&tid=81"),
    ("天一正", "天一正", "http://www.btcc.com.cn/certList.asp"),
    ("兴原认证", "兴原", "https://www.xqcc.com.cn/xqcc/index/index.html"),
    ("万泰认证", "万泰", "https://www.wit-int.com/?page_id=69229&searchtype=post&search={no}"),
    ("华亿认证", "华亿", "http://www.hyrzzx.com/index/cert/rzquery/cid/10.html"),
    ("CQC", "中国质量认证中心", "https://www.cqc.com.cn/www/col5/index.html"),
    ("认E云", "", "https://cx.cnca.cn/CertECloud/result/skipResultList"),
)


def quick_links(cert_number: str, cert_name: str = "", issuer: str = "") -> list[dict]:
    """给一条证书的官方查询入口（人工打开），编号能预填的预填。

    issuer 匹配的机构排最前（评委先去对的机构查）；其余保持固定顺序，
    认E云兜底永远在最后。
    """
    no = urllib.parse.quote(cert_number or "")
    links = [{"name": name, "url": tpl.format(no=no)} for name, _kw, tpl in _CHANNELS]

    def rank(item: dict) -> int:
        name = item["name"]
        if issuer:
            for _n, kw, _t in _CHANNELS:
                if name == _n and kw and kw in issuer:
                    return 0  # 发证机构匹配 → 置顶
        if name == "认E云":
            return 2  # 兜底沉底
        return 1

    return sorted(links, key=rank)
