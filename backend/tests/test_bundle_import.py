"""项目包导入端到端：建档/role 标注/双通道抽价/失败跳过/包装根/重导覆盖。"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

from .conftest import wait_job


def _xlsx_bytes(rows: list[list[object]]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "开标一览表"
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


PRICE_ROWS = [
    ["开标一览表"],
    ["产品名称", "不含增值税投标报价（元）"],
    ["产品甲", 100],
]


def _make_zip_bytes(tender_files: dict[str, bytes], companies: dict[str, dict[str, bytes]]) -> bytes:
    """companies: 公司名 → {文件名: 内容}；tender_files: 文件名 → 内容。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in tender_files.items():
            zf.writestr(f"招标/{name}", data)
        for comp, files in companies.items():
            for name, data in files.items():
                zf.writestr(f"投标/{comp}/{name}", data)
    return buf.getvalue()


def _sample_tender(samples_dir: Path) -> bytes:
    p = next((samples_dir / "tender").glob("*招标文件.pdf"))
    return p.read_bytes()


def _import(client, content: bytes, name: str = "导入测试项目") -> dict:  # noqa: ANN001
    resp = client.post(
        "/api/projects/import-bundle",
        files={"file": ("项目包.zip", content, "application/zip")},
        data={"name": name},
    )
    assert resp.status_code == 202, resp.text
    out = resp.json()
    job = wait_job(client, out["job_id"])
    assert job["status"] == "succeeded", job
    return {"project_id": out["project_id"], "job": job}


def test_import_end_to_end(client, app_env, samples_dir) -> None:  # noqa: ANN001
    content = _make_zip_bytes(
        {
            "某项目(招标文件).pdf": _sample_tender(samples_dir),
            "答疑澄清.pdf": _sample_tender(samples_dir),
        },
        {
            "公司甲": {
                "开标一览表.xlsx": _xlsx_bytes(PRICE_ROWS),
                "投标文件.pdf": _sample_tender(samples_dir),
            },
            "公司乙": {
                "供应商信息收集模板.xlsx": _xlsx_bytes([["公司名", "公司乙"]]),
            },
        },
    )
    res = _import(client, content)
    pid = res["project_id"]
    result = res["job"]["result_json"]

    assert result["counts"] == {"bidders": 2, "priced": 1, "unpriced": 1}
    assert result["wrapper_stripped"] is False
    # 招标侧：主招标文件 + addendum
    roles = {d["filename"]: d["role"] for d in result["tender_documents"]}
    assert roles["某项目(招标文件).pdf"] == "tender"
    assert roles["答疑澄清.pdf"] == "addendum"

    # 投标人 = 公司文件夹名
    bidders = client.get(f"/api/projects/{pid}/bidders").json()
    assert [b["name"] for b in bidders] == ["公司甲", "公司乙"]
    jia, yi = bidders
    assert float(jia["bid_price"]) == 100.0
    assert jia["price_status"] == "extracted"
    assert yi["bid_price"] is None
    assert yi["price_status"] == "missing"

    # role 标注：报价表 → price，大 PDF → main
    by_role: dict[str, list[str]] = {}
    for d in result["bidders"][0]["files"]:
        by_role.setdefault(d["role"], []).append(d["filename"])
    assert "开标一览表.xlsx" in by_role.get("price", [])
    assert "投标文件.pdf" in by_role.get("main", [])

    # 跳过公司在 result 中标注
    assert any("公司乙" in w for w in result["warnings"])
    assert result["bidders"][1]["price"]["status"] == "missing"


def test_import_main_pdf_fallback_matches_truth(client, app_env, samples_dir) -> None:  # noqa: ANN001
    """公司文件夹只有主投标 PDF（无开标一览表/报价表）：第 4 通道（主文件文本五级兜底）
    在 job 内抽价，必须与生成侧独立真值一致——与 run_e2e 的"报价抽取 0 差异"同口径。"""
    import json

    exp = json.loads((samples_dir / "bids" / "expected_scores.json").read_text("utf-8"))["prices_yuan"]
    pdfs = sorted((samples_dir / "bids").glob("*_投标文件.pdf"))
    assert len(pdfs) == 5
    content = _make_zip_bytes(
        {"某项目(招标文件).pdf": _sample_tender(samples_dir)},
        {p.stem.split("_")[1]: {p.name: p.read_bytes()} for p in pdfs},
    )
    res = _import(client, content, name="主PDF兜底")
    pid = res["project_id"]
    assert res["job"]["result_json"]["counts"] == {"bidders": 5, "priced": 5, "unpriced": 0}

    key_by_name = {p.stem.split("_")[1]: p.stem.split("_")[0] for p in pdfs}
    for b in client.get(f"/api/projects/{pid}/bidders").json():
        want = exp[key_by_name[b["name"]]]
        assert abs(float(b["bid_price"]) - float(want)) < 0.01, (b["name"], b["bid_price"], want)
        assert b["price_status"] in ("extracted", "conflict")  # conflict 是信息性标记，不卡评分
        assert (b["price_breakdown_json"] or {}).get("source") == "main_pdf_text"


def test_import_wrapper_root_stripped(client, app_env, samples_dir) -> None:  # noqa: ANN001
    inner = _make_zip_bytes(
        {"某项目(招标文件).pdf": _sample_tender(samples_dir)},
        {"公司甲": {"开标一览表.xlsx": _xlsx_bytes(PRICE_ROWS)}},
    )
    # 外面再包一层包装根
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        with zipfile.ZipFile(io.BytesIO(inner)) as src:
            for info in src.infolist():
                zf.writestr(f"项目包/{info.filename}", src.read(info))
    res = _import(client, buf.getvalue())
    result = res["job"]["result_json"]
    assert result["wrapper_stripped"] is True
    assert result["counts"]["priced"] == 1


def test_reimport_replaces_not_doubles(client, app_env, samples_dir) -> None:  # noqa: ANN001
    content = _make_zip_bytes(
        {"某项目(招标文件).pdf": _sample_tender(samples_dir)},
        {"公司甲": {"开标一览表.xlsx": _xlsx_bytes(PRICE_ROWS)}},
    )
    res = _import(client, content)
    pid = res["project_id"]
    resp = client.post(
        f"/api/projects/{pid}/import-bundle",
        files={"file": ("项目包.zip", content, "application/zip")},
    )
    assert resp.status_code == 202, resp.text
    job = wait_job(client, resp.json()["job_id"])
    assert job["status"] == "succeeded", job
    assert job["result_json"]["counts"]["bidders"] == 1  # 不是 2
    bidders = client.get(f"/api/projects/{pid}/bidders").json()
    assert len(bidders) == 1
    assert float(bidders[0]["bid_price"]) == 100.0


def test_import_gbk_zip(client, app_env, samples_dir, monkeypatch) -> None:  # noqa: ANN001
    """GBK 无 flag 文件名（资源管理器打包形态）也能识别目录结构。"""
    import zipfile as zfmod

    def _cp437_no_flag(self) -> tuple[bytes, int]:  # noqa: ANN001
        return self.filename.encode("cp437"), 0

    monkeypatch.setattr(zfmod.ZipInfo, "_encodeFilenameFlags", _cp437_no_flag)

    def mojibake(name: str) -> str:
        return name.encode("gbk").decode("cp437")

    entries = {
        "招标/某项目(招标文件).pdf": _sample_tender(samples_dir),
        "投标/公司甲/开标一览表.xlsx": _xlsx_bytes(PRICE_ROWS),
    }
    buf = io.BytesIO()
    with zfmod.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(mojibake(name), data)
    res = _import(client, buf.getvalue())
    assert res["job"]["result_json"]["counts"] == {"bidders": 1, "priced": 1, "unpriced": 0}


# ---------------------------------------------------------------------------
# 重新导入 × 来源引用（2026-12-04 测试2 job 1261/1262 FOREIGN KEY 实证回归）
# ---------------------------------------------------------------------------

def test_reimport_relinks_rule_package_source(client, app_env, samples_dir) -> None:  # noqa: ANN001
    """重新导入同内容包：不撞 rule_packages.source_document_id 外键；
    来源重指新招标文件（sha256 相同），ReviewRecord 留痕。"""
    from sqlalchemy import select

    from app.db.models import Document, ReviewRecord, RulePackage
    from app.db.session import session_scope

    content = _make_zip_bytes(
        {"某项目(招标文件).pdf": _sample_tender(samples_dir)},
        {"公司甲": {"开标一览表.xlsx": _xlsx_bytes(PRICE_ROWS)}},
    )
    res = _import(client, content)
    pid = res["project_id"]
    with session_scope() as s:
        old_doc_id, old_sha = s.execute(
            select(Document.id, Document.sha256).where(
                Document.project_id == pid, Document.kind == "tender")
        ).one()
        pkg = RulePackage(project_id=pid, version=1, status="draft",
                          origin="document", source_document_id=old_doc_id,
                          created_by="tester")
        s.add(pkg)
        s.flush()
        pkg_id = pkg.id

    resp = client.post(
        f"/api/projects/{pid}/import-bundle",
        files={"file": ("项目包.zip", content, "application/zip")},
    )
    assert resp.status_code == 202, resp.text
    job = wait_job(client, resp.json()["job_id"])
    assert job["status"] == "succeeded", job

    with session_scope() as s:
        pkg = s.get(RulePackage, pkg_id)
        assert pkg.source_document_id is not None
        new_doc = s.get(Document, pkg.source_document_id)
        assert new_doc.kind == "tender"
        assert new_doc.sha256 == old_sha  # 同内容才重指（provenance 不动）
        # 不断言 id 变化：SQLite 空表后 rowid 复用，新文档可能拿到与旧文档相同的 id
        recs = s.execute(
            select(ReviewRecord).where(ReviewRecord.subject_id == str(pkg_id))
        ).scalars().all()
        assert any("重指" in (r.reason or "") for r in recs)


def test_reimport_detaches_source_when_tender_differs(client, app_env, samples_dir) -> None:  # noqa: ANN001
    """重新导入换了一份不同内容的招标文件：来源置空留痕（不把旧来源谎指到新文件）。"""
    from sqlalchemy import select

    from app.db.models import Document, ReviewRecord, RulePackage
    from app.db.session import session_scope

    content = _make_zip_bytes(
        {"某项目(招标文件).pdf": _sample_tender(samples_dir)},
        {"公司甲": {"开标一览表.xlsx": _xlsx_bytes(PRICE_ROWS)}},
    )
    res = _import(client, content)
    pid = res["project_id"]
    with session_scope() as s:
        old_doc_id = s.execute(
            select(Document.id).where(Document.project_id == pid, Document.kind == "tender")
        ).scalar_one()
        pkg = RulePackage(project_id=pid, version=1, status="draft",
                          origin="document", source_document_id=old_doc_id,
                          created_by="tester")
        s.add(pkg)
        s.flush()
        pkg_id = pkg.id

    other = _make_zip_bytes(
        {"某项目(招标文件).pdf": _sample_tender(samples_dir) + b"\n%reimport-different"},
        {"公司甲": {"开标一览表.xlsx": _xlsx_bytes(PRICE_ROWS)}},
    )
    resp = client.post(
        f"/api/projects/{pid}/import-bundle",
        files={"file": ("项目包.zip", other, "application/zip")},
    )
    assert resp.status_code == 202, resp.text
    job = wait_job(client, resp.json()["job_id"])
    assert job["status"] == "succeeded", job

    with session_scope() as s:
        pkg = s.get(RulePackage, pkg_id)
        assert pkg.source_document_id is None  # 不谎指：内容不同不重指
        recs = s.execute(
            select(ReviewRecord).where(ReviewRecord.subject_id == str(pkg_id))
        ).scalars().all()
        assert any("置空" in (r.reason or "") for r in recs)


def test_purge_conflicts_before_deleting_when_scored(app_env) -> None:  # noqa: ANN001
    """预检防线：有评分记录时重新导入一删不删（不留半清状态）。"""
    import pytest
    from sqlalchemy import select

    from app.db.models import (
        Bidder, Criterion, Document, EvaluationRun, RulePackage, ScoreRecord,
    )
    from app.db.session import session_scope
    from app.errors import Conflict
    from app.services import bundle_import_service

    with session_scope() as s:
        from app.db.models import Project
        p = Project(id="PRJ-PURGE-GUARD", name="purge-guard")
        s.add(p)
        pkg = RulePackage(project_id="PRJ-PURGE-GUARD", version=1, status="frozen")
        s.add(pkg)
        s.flush()
        crit = Criterion(package_id=pkg.id, code="c1", category="technical",
                         name="项", score_type="subjective", max_score=1)
        s.add(crit)
        bidder = Bidder(project_id="PRJ-PURGE-GUARD", name="甲")
        s.add(bidder)
        s.flush()
        s.add(Document(project_id="PRJ-PURGE-GUARD", kind="bid", bidder_id=bidder.id,
                       original_filename="b.pdf", stored_path="b.pdf",
                       sha256="1" * 64, parse_status="parsed"))
        run = EvaluationRun(project_id="PRJ-PURGE-GUARD", package_id=pkg.id,
                            package_version=1)
        s.add(run)
        s.flush()
        s.add(ScoreRecord(run_id=run.id, bidder_id=bidder.id, criterion_id=crit.id))

    with pytest.raises(Conflict):
        bundle_import_service._purge_project_inputs("PRJ-PURGE-GUARD")

    with session_scope() as s:
        assert s.execute(select(Bidder).where(
            Bidder.project_id == "PRJ-PURGE-GUARD")).scalars().all()
        assert s.execute(select(Document).where(
            Document.project_id == "PRJ-PURGE-GUARD")).scalars().all()
