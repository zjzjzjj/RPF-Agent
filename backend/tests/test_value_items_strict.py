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


# ---- P2-3（2026-12-07 执行方案 §2.2）-------------------------------------

def test_index_heading_page_does_not_short_circuit():
    """科通形态：评标索引页「…其它增值服务」命中标题后不得短路——
    空窗口继续扫描，真章节（2.11.4 增值服务）的 3 条编号条目必须抽出。"""
    pages = [
        {"document_id": 1, "page_no": 21, "source": "text",
         "text": "评标索引\n技术部分：并具有价值的其它增值服务（例举增值服务清单，由评标委员会统一综合评审）\n"},
        {"document_id": 1, "page_no": 22, "source": "text", "text": "（隔页正文）\n"},
        {"document_id": 1, "page_no": 170, "source": "text",
         "text": (
             "2.11.4 增值服务\n"
             "1、系统优化调整配合\n"
             "2、音响学会专家固定上门服务\n"
             "3、咨询非维保设备服务\n"
         )},
    ]
    items, found = _value_items_from_pages(pages)
    assert found is True
    names = [i.name for i in items]
    assert "系统优化调整配合" in names
    assert "音响学会专家固定上门服务" in names
    assert "咨询非维保设备服务" in names


def test_wrapped_long_item_joined_up_to_120():
    """安保形态：折行条目（关键词掉在续行）并回后补检——
    「3.2 通过分析…为客」+「户提供…优化建议，实现降本增效。」。"""
    pages = [{
        "document_id": 1, "page_no": 182, "source": "text",
        "text": (
            "3、我司承诺提供针对本项目切实可行并具有价值的其它增值服务如下：\n"
            "3.1 每季度提供设备健康检查（如投影仪灯泡寿命检测、线路老化排查），并免费提供系统固件升级。\n"
            "3.2 通过分析会议设备使用频率、参会人员行为数据（如互动时长、设备故障时段），为客\n"
            "户提供后续会议室布局或设备采购的优化建议，实现降本增效。\n"
            "3.3 针对短期项目或周期性会议，提供设备租赁服务（如临时增加的无线投屏器）。\n"
        ),
    }]
    items, found = _value_items_from_pages(pages)
    assert found is True
    names = [i.name for i in items]
    joined = [n for n in names if "优化建议" in n]
    assert joined, names
    assert "为客户提供后续会议室布局或设备采购的优化建议" in joined[0]
    assert all(len(n) <= 120 for n in names)


def test_join_retry_does_not_duplicate_single_line_items():
    """单行已命中的条目不因并行补检重复（seen_names + 行级跳过）。"""
    pages = [{
        "document_id": 1, "page_no": 1, "source": "text",
        "text": (
            "增值服务承诺函\n"
            "3.1 提供系统健康检查服务并免费巡检。\n"
            "3.2 提供设备租赁服务。\n"
        ),
    }]
    items, found = _value_items_from_pages(pages)
    assert found is True
    keys = [i.name for i in items]
    assert len(keys) == len(set(keys)), keys
    assert sum(1 for n in keys if "健康检查" in n) == 1


def test_joined_item_requires_specific_category():
    """并行补检只收专项类别词条目——泛「服务/人员」的服务条款垃圾不收
    （科通 p26 形态：A.除以上服务条件外，我方还会…派遣…人员）。"""
    pages = [{
        "document_id": 1, "page_no": 1, "source": "text",
        "text": (
            "并具有价值的其它增值服务\n"
            "A.除以上服务条件外，我方还会根据招标人提出的要求派遣除驻场人员外具备相应资质的技术人员，"
            "并承诺保持服务团队稳定。\n"
            "B.我方将每次对设备维修后向招标人汇报问题情况及处理结果。\n"
        ),
    }]
    items, found = _value_items_from_pages(pages)
    assert found is True
    assert items == []


def test_empty_section_still_confirmed_absent():
    """章节已定位但真无条目 → ([], True)（confirmed_absent 语义不变）。"""
    pages = [{
        "document_id": 1, "page_no": 1, "source": "text",
        "text": "11.6.2.增值服务清单\n（清单内容见后附表格）\n",
    }]
    items, found = _value_items_from_pages(pages)
    assert items == []
    assert found is True


def test_no_heading_stays_not_found():
    pages = [{"document_id": 1, "page_no": 1, "source": "text",
              "text": "普通正文，没有增值服务章节。\n"}]
    items, found = _value_items_from_pages(pages)
    assert items == []
    assert found is False
