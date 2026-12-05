# -*- coding: utf-8 -*-
"""增值服务清单收紧（2026-12-05 测试3 c29 派克 3/人工0 假阳性）。"""
from app.engine.material_inventory import _value_items_from_pages


def test_contract_responsibility_clause_is_not_value_item():
    pages = [{
        "document_id": 1, "page_no": 1, "source": "text",
        "text": (
            "增值服务\n"
            "1、我方运维人员为招标方提供现场运维服务期间，对于招标方运维现场出现的、"
            "运维服务人员需要服从浙江中烟工业有限责任公司对相关方的相关管理规、为招标方"
            "提供运维服务时因违反国家、地方相关法律法规及本协议约定，导致的损失由我方承担。\n"
        ),
    }]
    items, found = _value_items_from_pages(pages)
    assert found is True
    assert items == []


def test_long_numbered_value_item_is_extracted():
    pages = [{
        "document_id": 1, "page_no": 1, "source": "text",
        "text": (
            "增值服务承诺函\n"
            "1、提供每季度一次的系统健康检查与性能优化建议报告，并根据检查结果免费"
            "调整监控阈值和告警策略，保障系统稳定运行（每年不少于四次）。\n"
            "2、额外增加一名远程运维工程师，提供7×24小时电话与远程支持服务。\n"
        ),
    }]
    items, found = _value_items_from_pages(pages)
    assert found is True
    assert len(items) >= 1
