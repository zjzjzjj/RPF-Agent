# -*- coding: utf-8 -*-
"""人员表/简历/证书索引解析（2026-12-05 P0）。

覆盖测试3/4 实证版式（合成页，不依赖真实标书 PDF）：
- 人员表脚注续页仍解析（恒朴 p99、中科 p119）；
- 负责人表单姓名前置/隔列（云锦 p115、用友 p73）；
- 人员表证书列页码清理与厂商云认证（咏数 HCCDP、恒朴 ACP）；
- 简历/业绩证明小节 → 项目经历行（恒朴、派克、用友）；
- 社保三态：扫描/标题页不判缺；
- 云平台团队认证专项小节（c16）与证书门槛（c24）。
"""
from __future__ import annotations

from decimal import Decimal

from app.engine.facts import BidFacts
from app.engine.material_inventory import (
    MaterialInventory, PersonRecord, _filter_project_rows, _leader_form_project_rows,
    _overlay_person_cert_texts, _overlay_resume_experience, _overlay_social_security,
    _table_certs, _valid_person_name,
)
from app.engine.objective_fastpath import (
    _cert_level_tier_score, _person_cloud_score, build_objective_plan, score_objective,
)
from app.engine.vl_rescore import _has_five_year_proof


def _inv(persons, pages, **kwargs) -> MaterialInventory:
    return MaterialInventory(
        bidder_id=1, pages=pages, full_text="", facts=BidFacts(text=""),
        persons=persons, personnel_table_found=True, personnel_detail_found=True,
        **kwargs,
    )


def test_valid_person_name_rejects_form_labels() -> None:
    assert _valid_person_name("姜维")
    assert _valid_person_name("诸葛家威")
    assert not _valid_person_name("人情况表")
    assert not _valid_person_name("经理的项")
    assert not _valid_person_name("页码")


def test_table_certs_clean_page_refs_and_vendor_cloud_tokens() -> None:
    certs = _table_certs("PMP-99-、信息系统项目管理师（高级）、HCCDP-138-")
    assert any("PMP" in cert for cert in certs)
    assert any("信息系统项目管理师" in cert for cert in certs)
    assert any("HCCDP" in cert for cert in certs)
    assert all(not cert.endswith("-99-") for cert in certs)


def test_leader_form_rows_cover_date_ranges_numbered_and_proof_list() -> None:
    # 用友 p73：日期区间 + 项目名 + 角色
    yonyou = ("项目负责人情况表 姓名 吴丽君 2018.07-2019.12 供应链协同一体化系统"
              "之产供销信息共享平台软件系统项目需求经理 2021.01-2022.06 "
              "中国烟草总公司山东省公司财务管理信息化集成平台项目实施顾问")
    names = [row["name"] for row in _leader_form_project_rows(yonyou, 73, 498)]
    assert any("供应链协同一体化系统" in name for name in names)
    assert any("财务管理信息化集成平台" in name for name in names)

    # 云锦 p115：年月区间 /项目名/角色
    yunjin = "项目负责人情况表 姜维 姓名 2019年1月-2020年6月/浙江中烟二维码综合管理平台/技术经理"
    names = [row["name"] for row in _leader_form_project_rows(yunjin, 115, 491)]
    assert any("浙江中烟二维码综合管理平台" in name for name in names)

    # 派克 p81：近两年业绩证明分号列表
    paike = ("项目负责人情况表 姓名 戴潮水 三、近两年相关业绩证明："
             "2025年生产指挥系统日常运维服务；2024年生产指挥系统日常运维服务；")
    names = [row["name"] for row in _leader_form_project_rows(paike, 81, 488)]
    assert any("2025年生产指挥系统日常运维服务" == name for name in names)


def test_resume_overlay_splits_numbered_items_and_matches_name_variant() -> None:
    person = PersonRecord(name="史鲸锋", role="驻厂运维工程师", pages=[99],
                          in_personnel_table=True)
    pages = [{"document_id": 508, "page_no": 102, "text": (
        "10.2.4 史鲸峰\n姓名 史鲸峰 出生年月 1994 年4 月\n"
        "拟任职务 运维工程师 从事专业工作年限 8 年\n主要项目经历：\n"
        "1. 杭州卷烟厂智慧制造平台集成开发项目担任开发工程师\n"
        "2. 2025年度杭州卷烟厂智慧制造平台运维服务合同担任运维工程师\n")}]
    _overlay_resume_experience([person], pages)
    names = [row["name"] for row in person.project_rows]
    assert len(names) == 2
    assert any("集成开发项目" in name for name in names)
    assert person.years == Decimal(8)


def test_resume_overlay_reads_name_proof_section() -> None:
    person = PersonRecord(name="熊峰", role="现场运维", pages=[91],
                          in_personnel_table=True)
    pages = [{"document_id": 488, "page_no": 93, "text": (
        "2.10.2.2. 业绩证明\n熊峰：\n2024 年SPCD 数采运维服务证明：\n")}]
    _overlay_resume_experience([person], pages)
    assert any("2024" in row["name"] and "SPCD" in row["name"]
               for row in person.project_rows)


def test_cert_overlay_reads_cert_index_and_member_declarations() -> None:
    hengpu = PersonRecord(name="宋子畬", role="现场负责人", pages=[99])
    gongzhong = PersonRecord(name="周斌", role="驻厂运维人员", pages=[322])
    pages = [
        {"document_id": 508, "page_no": 65,
         "text": "7.7 投标人具有相应云平台开发或运维经验\n宋子畬：（阿里云ACP 证书）"},
        {"document_id": 512, "page_no": 33,
         "text": "项目成员周斌：具有PMP证书、华为云认证证书、天翼云高级开发工程师证书"},
    ]
    _overlay_person_cert_texts([hengpu, gongzhong], pages)
    assert any("ACP" in cert for cert in hengpu.certs)
    assert any("华为云" in cert for cert in gongzhong.certs)
    assert any("天翼云" in cert for cert in gongzhong.certs)


def test_cert_overlay_reads_role_index_cloud_clause() -> None:
    people = [PersonRecord(name=name, role="驻厂运维人员", pages=[42])
              for name in ("宋子畬", "史鲸锋", "李亚东", "诸葛家威")]
    pages = [{"document_id": 508, "page_no": 42, "text": (
        "驻厂运维人员：宋子畬、史鲸锋、李亚东、诸葛家威;\n"
        "具有本项目运维所需云平台的产品认证或培训证书,见投标文件（146-154）页;\n")}]
    _overlay_person_cert_texts(people, pages)
    assert all(any("云平台" in cert for cert in person.certs) for person in people)


def test_social_overlay_three_states() -> None:
    zhang = PersonRecord(name="张三", pages=[1])
    li = PersonRecord(name="李四", pages=[1])
    # 只有标题的扫描社保页：不判缺（None）
    _overlay_social_security([zhang, li], [{
        "document_id": 1, "page_no": 1, "text": "10.1 项目人员社保证明"}])
    assert zhang.social_security is None and li.social_security is None
    # 可读逐人缴费名单：在名单 → True；全员可读且查无此人 → False
    _overlay_social_security([zhang, li], [{
        "document_id": 1, "page_no": 2, "text": (
            "参保人员信息\n张三 110101199001011234 202501至202506 6\n")}])
    assert zhang.social_security is True
    assert li.social_security is False
    # 单位汇总页 → 全员计入
    wang = PersonRecord(name="王五", pages=[1])
    _overlay_social_security([wang], [{
        "document_id": 1, "page_no": 3,
        "text": "社会保险参保缴费证明（单位专用） 参保缴费总人数 20 人 人员信息如下："
                "序号 姓名 身份证号 缴费起止 缴费月数"}])
    assert wang.social_security is True


def test_project_rows_drop_cover_banner_noise() -> None:
    person = PersonRecord(name="鲁延灵", role="项目负责人", pages=[123])
    person.project_rows = [
        {"name": "年公司二维码平台", "page_no": 114},
        {"name": "公司二维码平台运维项目", "page_no": 114},
        {"name": "武汉卷烟厂制丝车间集控系统运维项目", "page_no": 114},
    ]
    _filter_project_rows([person], ["浙江中烟工业有限责任公司2025-2028年公司二维码平台运维项目"])
    assert [row["name"] for row in person.project_rows] == [
        "武汉卷烟厂制丝车间集控系统运维项目"]


def test_cloud_tier_counts_team_certs_only_with_cloud_section() -> None:
    people = [PersonRecord(name=f"成员{i}", role="驻场运维工程师", certs=["HCCDP"],
                           in_personnel_table=True) for i in range(4)]
    criterion = {"code": "c16", "name": "投标人综合实力-云平台开发或运维经验",
                 "score_type": "count", "max_score": "2",
                 "description": ("投标人具有相应云平台开发或运维经验，可提供运维团队具有"
                                 "相应云平台产品认证或培训证书，提供两项得1分，提供四项得2分。"),
                 "params": {"engine": "count_tier", "field": "certificates",
                            "tiers": [{"min_count": 2, "score": "1"},
                                      {"min_count": 4, "score": "2"}]}}
    section = [
        {"document_id": 1, "page_no": 45,
         "text": "2.7.7. 投标人具有相应云平台开发或运维经验"},
        {"document_id": 1, "page_no": 139, "text": "社保"},
    ]
    result = _person_cloud_score(criterion, _inv(people, section), criterion["params"])
    assert result.score == Decimal("2.00")

    no_section = [{"document_id": 1, "page_no": 31,
                   "text": "公司简介：销售云计算设备，提供云平台服务"},
                  {"document_id": 1, "page_no": 139, "text": "社保"}]
    result = _person_cloud_score(criterion, _inv(people, no_section), criterion["params"])
    assert result.score == Decimal("0")
    assert result.zero_reason == "confirmed_absent"


def test_person_cert_tier_requires_cert_list_and_personnel_table() -> None:
    criterion = {"code": "c24", "name": "项目负责人资质与业绩", "score_type": "count",
                 "max_score": "2",
                 "description": ("项目负责人具有项目经理PMP证书或工程师职称证书，且具有"
                                 "2个及以上信息系统项目实施经验，得1分；具有4个及以上，得2分。"),
                 "params": {"engine": "count_tier", "field": "certificates",
                            "person_scope": "leader",
                            "tiers": [{"min_count": 2, "score": "1"},
                                      {"min_count": 4, "score": "2"}]}}
    rows = [{"name": f"信息系统项目{i}", "page_no": 1} for i in range(4)]
    # 只在负责人表单、没有团队表：不计（邮电范雪庆人工 0）
    leader_only = PersonRecord(name="范雪庆", role="项目负责人", certs=["PMP"],
                               project_rows=rows, in_personnel_table=False)
    result = score_objective(criterion, _inv([leader_only], []))
    assert result is not None and result.score == Decimal("0.00")
    # 团队表内且证书清单有 PMP：4 个经验 → 2 分
    in_table = PersonRecord(name="余越", role="项目负责人", certs=["PMP"],
                            project_rows=rows, in_personnel_table=True)
    result = score_objective(criterion, _inv([in_table], []))
    assert result is not None and result.score == Decimal("2.00")
    # 只有职称文字、没有证书清单：不计（中科胡剑人工 0）
    title_only = PersonRecord(name="胡剑", role="项目负责人", title="工程师",
                              project_rows=rows, in_personnel_table=True)
    result = score_objective(criterion, _inv([title_only], []))
    assert result is not None and result.score == Decimal("0.00")


def test_itss_scan_page_is_not_confirmed_absent() -> None:
    criterion = {"code": "c14", "name": "投标人综合实力-ITSS",
                 "score_type": "count", "max_score": "2",
                 "description": "投标人具有ITSS信息技术服务标准符合性证书，四级得1分，三级及以上得2分。",
                 "params": {"field": "certificates"}}
    pages = [{"document_id": 1, "page_no": 34,
              "text": "2.7.1. ITSS 信息技术服务标准符合性证书（业务领域：运行维护）"}]
    result = _cert_level_tier_score(criterion,
                                    _inv([], pages, cert_section_present=True))
    assert result.zero_reason == "no_facts"
    assert result.complete is False


def test_five_year_proof_accepts_dated_project_range() -> None:
    person = PersonRecord(name="吴丽君", role="项目负责人", pages=[73])
    pages = [{"document_id": 498, "page_no": 73, "text": (
        "项目负责人情况表 吴丽君 姓名 2018.07-2019.12 供应链协同一体化系统项目 "
        "2021.01-2022.06 山东省公司财务管理信息化集成平台项目")}]
    inv = _inv([person], pages)
    assert _has_five_year_proof("吴丽君", pages, person, inv) is True
    # 只有出生年月、没有项目区间 → 不认
    bare = PersonRecord(name="张三", role="项目负责人", pages=[1])
    bare_pages = [{"document_id": 1, "page_no": 1,
                   "text": "项目负责人情况表 姓名 张三 出生年月 1977 年5 月"}]
    assert _has_five_year_proof("张三", bare_pages, bare, _inv([bare], bare_pages)) is False
