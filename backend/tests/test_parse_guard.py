"""解析期大小护栏与逐页进度回调（2026-11-18 run129 实证修复）。

背景：项目包 zip 上限已放宽到 8GB，但解析层仍按 HTTP 上传限额 200MB 拒绝
单份 160–426MB 的主标书 → 每家只剩报价表，技术分全 0。这里锁住三点：
1. 解析上限与上传限额解耦（默认 4GB）；
2. 超限仍明确拒绝 TOO_LARGE；
3. 逐页回调页号/总页数，供任务心跳续期。
"""
from __future__ import annotations

import pytest

from app import config
from app.parsing.base import DocumentRejectedError
from app.parsing.router import extract_document


def _make_pdf(path, pages: int = 2):
    import pymupdf

    doc = pymupdf.open()
    try:
        for i in range(pages):
            page = doc.new_page()
            page.insert_text((72, 72), f"第 {i + 1} 页 投标文件正文内容")
        doc.save(str(path))
    finally:
        doc.close()
    return path


def test_parse_limit_decoupled_from_upload_limit(monkeypatch, tmp_path):
    """上传限额很小也不影响解析：解析上限独立（默认 4GB）。"""
    monkeypatch.setenv("BID_EVAL_MAX_UPLOAD_MB", "1")
    monkeypatch.delenv("BID_EVAL_MAX_PARSE_FILE_MB", raising=False)
    assert config.max_parse_file_bytes() == 4096 * 1024 * 1024

    pdf = _make_pdf(tmp_path / "bid.pdf", pages=2)
    out = extract_document(str(pdf))
    assert len(out.pages) == 2


def test_parse_limit_env_override_rejects_oversized(monkeypatch, tmp_path):
    """BID_EVAL_MAX_PARSE_FILE_MB 可收紧（运维/测试用），超限明确 TOO_LARGE。"""
    monkeypatch.setenv("BID_EVAL_MAX_PARSE_FILE_MB", "0")
    pdf = _make_pdf(tmp_path / "small.pdf", pages=1)
    with pytest.raises(DocumentRejectedError) as exc:
        extract_document(str(pdf))
    assert exc.value.code == config.REJECT_TOO_LARGE


def test_page_progress_callback_reports_each_page(monkeypatch, tmp_path):
    """逐页回调 (page_no, page_total)：大标书靠它刷新任务心跳。

    OCR 页会在规划阶段和 OCR 完成时各回调一次（节流由 JobContext.beat 负责），
    这里只要求每页至少出现一次且页号/总页数正确。
    """
    monkeypatch.setenv("BID_EVAL_PDF_ENGINE", "pymupdf")
    pdf = _make_pdf(tmp_path / "three.pdf", pages=3)
    seen: list[tuple[int, int]] = []
    out = extract_document(str(pdf), on_progress=lambda no, total: seen.append((no, total)))
    assert len(out.pages) == 3
    assert {no for no, _ in seen} == {1, 2, 3}
    assert all(total == 3 for _, total in seen)
    assert seen[0] == (1, 3)
    assert seen[-1] == (3, 3)


def test_scoring_ocr_switch_still_allows_original_page_review(monkeypatch, tmp_path):
    from app.services import automatic_scoring_service as A

    monkeypatch.setenv("BID_EVAL_SCORING_OCR", "0")
    rendered = tmp_path / "source-page.png"
    rendered.write_bytes(b"synthetic page image")
    monkeypatch.setattr("app.evidence.renderer.render_page_png", lambda *args, **kwargs: rendered)
    pages = [{"document_id": 1, "page_no": 1, "text": "", "known_blank": False,
              "unreadable": True, "requires_vision": True, "stored_path": "source.pdf", "sha256": "sha"}]
    assert A._supplement_pages({}, pages, visual=False) is pages
    assert A._supplement_pages({}, pages, visual=True)[0]["image_url"].startswith("data:image/png;")


def test_xls_routes_to_xlrd_extractor(tmp_path):
    """.xls 不再 NOT_SUPPORTED：路由到 xlrd，损坏文件按 EXTRACTION_FAILED 拒绝。"""
    path = tmp_path / "供应商信息收集模板.xls"
    path.write_bytes(b"this is not a real BIFF workbook")
    with pytest.raises(DocumentRejectedError) as exc:
        extract_document(str(path))
    assert exc.value.code == "EXTRACTION_FAILED"


def test_ocr_priority_prefers_material_pages():
    """材料页优先：命中合同/发票/证书等关键词的扫描页排前面。"""
    from app.parsing.pdf_pymupdf import _ocr_priority

    items = [
        {"page_no": 2, "texts": ["7.1.2 QUERY SCREENSHOT"]},
        {"page_no": 5, "texts": ["合同 复印件"]},
        {"page_no": 9, "texts": []},
    ]
    assert [it["page_no"] for it in sorted(items, key=_ocr_priority)] == [5, 2, 9]


def _fake_scan_pages(n_proof: int, n_plain: int, plain_from: int = 30) -> list[dict]:
    """证明页连号 1..n_proof；普通页从 plain_from 起（远离证明页，避免被 ±2
    邻页补判算进证明类）。"""
    pages = []
    for i in range(1, n_proof + 1):
        pages.append({"page_no": i, "width": 595.0, "height": 842.0,
                      "texts": ["合同 扫描件"], "boxes": [], "warnings": [],
                      "has_large_image": True, "has_images": True, "tables": []})
    for i in range(plain_from, plain_from + n_plain):
        pages.append({"page_no": i, "width": 595.0, "height": 842.0,
                      "texts": ["普通页"], "boxes": [], "warnings": [],
                      "has_large_image": False, "has_images": True, "tables": []})
    return pages


def _run_extract(monkeypatch, tmp_path, pages):
    """伪造 layout 跑一遍 extract_pdf（中文关键词写不进合成 PDF，故造假页）。"""
    import pymupdf

    from app.parsing import paddle_client
    from app.parsing import pdf_pymupdf as P

    paddle_client.reset_probe_cache()
    monkeypatch.setattr(paddle_client, "probe", lambda **kw: True)
    monkeypatch.setattr(
        "app.parsing.pdf_runtime.run_pdf_task",
        lambda op, *a, **k: {"pages": pages, "page_count": len(pages)},
    )
    monkeypatch.setattr(
        P, "_prepare_ocr_images",
        lambda path, i, ratio: {"kind": "page", "images": [{"png": b"\x89PNG-fake",
                                                           "rect": [0, 0, 595, 842]}]},
    )
    monkeypatch.setattr(
        P, "_ocr_render_lines",
        lambda png, page, engine, state: [("识别出的证明材料内容", (0.0, 0.0, 10.0, 10.0))],
    )
    pdf = tmp_path / "mixed.pdf"
    doc = pymupdf.open()
    try:
        doc.new_page().insert_text((72, 72), "plain")
        doc.save(str(pdf))
    finally:
        doc.close()
    return P.extract_pdf(str(pdf))


def test_ocr_proof_pages_are_read_even_when_budget_is_tight(monkeypatch, tmp_path):
    """A-1：证明类页优先且**不受页数上限截断**（上限是下限语义）。

    2026-12-09：旧实现在预算截断时按材料页优先排序——但扫描页的文字层常只剩
    「第45页」，优先级规则在最需要它的地方失效（run1 诚道 c12）。现在选哪类页
    由证明类判定决定，页数上限只作下限，不人为截断证明页。
    """
    monkeypatch.setenv("BID_EVAL_OCR_ENGINE", "remote_paddle")
    monkeypatch.setenv("BID_EVAL_OCR_MAX_PAGES", "1")
    out = _run_extract(monkeypatch, tmp_path, _fake_scan_pages(n_proof=12, n_plain=5))
    by_page = {p.page_no: p for p in out.pages}
    read = {n for n, p in by_page.items() if p.source in ("ocr", "ocr_img")}
    assert set(range(1, 13)) <= read, f"证明类页被预算截断：只读了 {sorted(read)}"
    assert 34 not in read, f"窗外普通页不该读：{sorted(read)}"
    assert any("证明类材料页优先" in w for w in out.warnings), out.warnings


def test_ocr_auto_fallback_reads_all_scans_when_few_proof_pages(monkeypatch, tmp_path):
    """A-1 自动回退：定位到的证明类页不足 → 整册扫描页全读，宁慢不漏。

    用户 2026-12-09 拍板：目录写得差的投标公司会因定位不准而漏页，
    定位到的证明类页 < 阈值即判定位层不可靠，回退全册。
    """
    monkeypatch.setenv("BID_EVAL_OCR_ENGINE", "remote_paddle")
    monkeypatch.setenv("BID_EVAL_OCR_MAX_PAGES", "1")
    out = _run_extract(monkeypatch, tmp_path, _fake_scan_pages(n_proof=1, n_plain=1))
    by_page = {p.page_no: p for p in out.pages}
    read = [n for n, p in by_page.items() if p.source in ("ocr", "ocr_img")]
    assert sorted(read) == [1, 30], f"应整册回退，实际只读了 {read}"
    assert any("自动回退" in w for w in out.warnings), out.warnings


def test_ocr_pages_run_in_parallel(monkeypatch, tmp_path):
    """OCR 页并行：多页扫描件在多个线程里同时识别（不再逐页串行）。"""
    import threading
    import time

    from app.parsing import paddle_client

    monkeypatch.setenv("BID_EVAL_OCR_ENGINE", "remote_paddle")
    monkeypatch.setenv("BID_EVAL_OCR_PAGE_CONCURRENCY", "4")
    monkeypatch.setenv("BID_EVAL_PADDLE_OCR_CONCURRENCY", "4")
    monkeypatch.setenv("BID_EVAL_DATA_DIR", str(tmp_path / "data"))  # 隔离 OCR 缓存
    paddle_client.reset_probe_cache()
    monkeypatch.setattr(paddle_client, "probe", lambda **kw: True)
    threads: set[str] = set()
    lock = threading.Lock()

    def fake_ocr(png, prompt=None):
        with lock:
            threads.add(threading.current_thread().name)
        time.sleep(0.05)
        return "扫描识别内容"

    monkeypatch.setattr(paddle_client, "remote_ocr_page", fake_ocr)

    pdf = _make_pdf(tmp_path / "parallel.pdf", pages=4)
    extract_document(str(pdf))
    assert len(threads) > 1, f"OCR 仍在单线程串行执行：{threads}"
