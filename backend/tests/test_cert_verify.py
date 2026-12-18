"""证书核验模块测试（查验线）。

覆盖：清单抽取/编号绑定/family 路由/幂等与 stale/人工回填 mismatch 优先级与
服务端强制修正/截图校验/API 契约/解析挂钩不破坏解析。全程离线无 LLM。
"""
from __future__ import annotations

from datetime import date, timedelta

from app.db.models import Bidder, CertificateVerification, Document, DocumentPage, Project
from app.db.session import session_scope
from app.errors import NotFound, ValidationFailed
from app.services import cert_verify_service as cvs

ISO_PAGE = """
质量管理体系认证证书
证书编号：02523Q30431R5M
证书名称：ISO9001:2015 质量管理体系认证证书
认证组织：杭州某某科技有限公司
发证机构：兴原认证中心有限公司
有效期至：2027年09月20日
"""

CMMI_PAGE = """
CMMI3 级评估证书
评估机构：某某评估中心
评估ID：2023AB1234
有效期：2023-01-01 至 2026-01-01
"""

CERT_TWO_NUMBERS_PAGE = """
认证证书
证书编号：A111111
证书编号：B222222
ISO27001 信息安全管理体系认证证书
"""

MAINTENANCE_PAGE = """
系统运维方案
投标文件正文，与证书无关的一般内容，用于模拟非证书页。
"""


def _mk_bidder(project_id: str, name: str) -> int:
    with session_scope() as s:
        b = Bidder(project_id=project_id, name=name)
        s.add(b)
        s.flush()
        return b.id


def _mk_doc(bidder_id: int, project_id: str, pages: list[str]) -> int:
    with session_scope() as s:
        d = Document(
            project_id=project_id,
            bidder_id=bidder_id,
            kind="bid",
            original_filename="投标文件.pdf",
            stored_path="x/投标文件.pdf",
            sha256="0" * 64,
            parse_status="parsed",
        )
        s.add(d)
        s.flush()
        for i, text in enumerate(pages, start=1):
            s.add(DocumentPage(document_id=d.id, page_no=i, text=text, source="text"))
        return d.id


def _mk_project(pid: str = "PRJ-CERT-001") -> str:
    with session_scope() as s:
        s.add(Project(id=pid, name="证书核验测试项目"))
    return pid


# ---------------------------------------------------------------------------
# 清单构建
# ---------------------------------------------------------------------------
def test_build_cert_list_extracts_iso_and_routes_family(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "杭州某某科技有限公司")
    _mk_doc(bid, pid, [MAINTENANCE_PAGE, ISO_PAGE])

    rows = cvs.build_cert_list(bid)
    iso = [r for r in rows if r.family == "iso"]
    assert iso, f"应抽到 ISO 证书：{[(r.cert_name, r.cert_normalized) for r in rows]}"
    rec = iso[0]
    assert rec.cert_normalized == "ISO9001"
    assert rec.cert_number == "02523Q30431R5M"
    assert rec.status == "pending"
    assert rec.valid_until is not None


def test_build_cert_list_cmmi_routes_not_supported(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "某公司")
    _mk_doc(bid, pid, [CMMI_PAGE])

    rows = cvs.build_cert_list(bid)
    cmmi = [r for r in rows if r.family == "cmmi"]
    assert cmmi, f"应抽到 CMMI：{[(r.cert_name, r.cert_normalized) for r in rows]}"
    assert cmmi[0].status == "not_supported"  # 认E云不覆盖，仅人工回填


def test_cert_number_binding_unique_only(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "某公司")
    # 同一页出现两个编号 → 不猜，空串待补录
    _mk_doc(bid, pid, [CERT_TWO_NUMBERS_PAGE])

    rows = cvs.build_cert_list(bid)
    assert rows, "应有证书行"
    assert all(r.cert_number == "" for r in rows), "多个编号不应猜测绑定"


def test_build_cert_list_idempotent_and_stale(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "某公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    rows1 = cvs.build_cert_list(bid)
    assert rows1

    # 人工回填后再刷新：核验段保留、不重复
    cvs.manual_verify(rows1[0].id, status="unknown", note="先看看", operator="tester")
    rows2 = cvs.build_cert_list(bid)
    assert len(rows2) == len(rows1)
    kept = [r for r in rows2 if r.id == rows1[0].id][0]
    assert kept.status == "unknown"
    assert kept.provider == "manual"

    # 文档页改为无证书 → 行置 stale 不删
    with session_scope() as s:
        s.query(DocumentPage).filter(DocumentPage.document_id.in_(
            s.query(Document.id).filter(Document.bidder_id == bid)
        )).delete(synchronize_session=False)
        s.add(DocumentPage(document_id=_first_doc(bid), page_no=1,
                           text=MAINTENANCE_PAGE, source="text"))
    rows3 = cvs.build_cert_list(bid)
    assert len(rows3) == 1
    assert rows3[0].stale is True


def _first_doc(bidder_id: int) -> int:
    with session_scope() as s:
        from sqlalchemy import select
        return s.execute(select(Document.id).where(Document.bidder_id == bidder_id)).scalars().first()


def test_empty_bidder_returns_empty(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "空公司")
    assert cvs.build_cert_list(bid) == []


# ---------------------------------------------------------------------------
# 人工回填
# ---------------------------------------------------------------------------
def test_manual_mismatch_priority_and_forced_correction(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "杭州某某科技有限公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    vid = cvs.build_cert_list(bid)[0].id

    # 选了 valid 但平台状态「查无此证」→ 服务端强制 invalid + corrected
    res = cvs.manual_verify(vid, status="verified_valid", note="有截图",
                            operator="tester", platform_status="查无此证",
                            screenshot=("a.png", b"\x89PNG-fake"))
    assert res["status"] == "verified_invalid"
    assert res["mismatch_kind"] == "number_not_found"
    assert res["corrected"] is True


def test_manual_holder_mismatch_expired_abnormal(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "杭州某某科技有限公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    vid = cvs.build_cert_list(bid)[0].id

    res = cvs.manual_verify(vid, status="verified_valid", note="x", operator="t",
                            platform_status="有效",
                            holder_name="完全不同公司集团",
                            screenshot=("a.png", b"\x89PNG-fake"))
    assert res["mismatch_kind"] == "holder_mismatch"
    assert res["status"] == "verified_invalid"

    vid2 = cvs.build_cert_list(bid)[0].id
    # 强制修正后的终态是 verified_invalid，同样要求截图（证据口径一致）
    res2 = cvs.manual_verify(vid2, status="unknown", note="x", operator="t",
                             platform_status="有效",
                             platform_valid_until="2020-01-01",
                             screenshot=("b.png", b"\x89PNG-fake"))
    assert res2["mismatch_kind"] == "expired"
    assert res2["status"] == "verified_invalid"


def test_manual_requires_note_and_screenshot(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "某公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    vid = cvs.build_cert_list(bid)[0].id

    try:
        cvs.manual_verify(vid, status="verified_valid", note="", operator="t")
        assert False, "空理由应拒绝"
    except ValidationFailed:
        pass

    try:
        cvs.manual_verify(vid, status="verified_valid", note="ok", operator="t")
        assert False, "valid 无截图应拒绝"
    except ValidationFailed:
        pass

    # unknown 无截图可以
    res = cvs.manual_verify(vid, status="unknown", note="查不到", operator="t")
    assert res["status"] == "unknown"


def test_manual_holder_match_accepts_suffix_variants(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "杭州某某科技有限公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    vid = cvs.build_cert_list(bid)[0].id

    res = cvs.manual_verify(vid, status="verified_valid", note="ok", operator="t",
                            platform_status="有效",
                            holder_name="杭州某某科技",
                            screenshot=("a.png", b"\x89PNG-fake"))
    assert res["status"] == "verified_valid"
    assert res["mismatch_kind"] is None
    assert res["corrected"] is False


def test_screenshot_saved_and_rejects_bad_files(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "某公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    vid = cvs.build_cert_list(bid)[0].id

    res = cvs.manual_verify(vid, status="verified_valid", note="ok", operator="t",
                            screenshot=("x.png", b"\x89PNG-fake"))
    assert res["status"] == "verified_valid"
    path = cvs.replace_screenshot(vid)
    assert path.exists()
    assert path.read_bytes() == b"\x89PNG-fake"

    vid2 = cvs.build_cert_list(bid)[0].id
    try:
        cvs.manual_verify(vid2, status="verified_valid", note="ok", operator="t",
                          screenshot=("x.exe", b"MZ"))
        assert False, "非图片应拒绝"
    except ValidationFailed:
        pass
    try:
        cvs.manual_verify(vid2, status="verified_valid", note="ok", operator="t",
                          screenshot=("x.png", b"a" * (5 * 1024 * 1024 + 1)))
        assert False, "超 5MB 应拒绝"
    except ValidationFailed:
        pass


def test_unknown_at_creation_for_cmmi_manual_override(app_env):
    pid = _mk_project()
    bid = _mk_bidder(pid, "某公司")
    _mk_doc(bid, pid, [CMMI_PAGE])
    row = cvs.build_cert_list(bid)[0]
    assert row.status == "not_supported"
    res = cvs.manual_verify(row.id, status="verified_valid", note="ok", operator="t",
                            platform_status="有效",
                            screenshot=("a.png", b"\x89PNG-fake"))
    assert res["status"] == "verified_valid"  # 人工永远可覆盖


# ---------------------------------------------------------------------------
# API 契约
# ---------------------------------------------------------------------------
def test_api_summary_refresh_manual_screenshot(client, app_env):
    pid = _mk_project("PRJ-CERT-API")
    bid = _mk_bidder(pid, "杭州某某科技有限公司")
    _mk_doc(bid, pid, [ISO_PAGE])

    r = client.post(f"/api/bidders/{bid}/certs/refresh", headers={"X-Actor": "tester"})
    assert r.status_code == 200, r.text
    rows = r.json()["rows"]
    assert rows and rows[0]["status"] == "pending"
    vid = rows[0]["id"]

    r = client.get(f"/api/projects/{pid}/certs/summary")
    assert r.status_code == 200
    item = [x for x in r.json() if x["bidder_id"] == bid][0]
    assert item["pending"] == 1

    r = client.post(f"/api/certs/{vid}/manual", headers={"X-Actor": "tester"},
                    data={"status": "verified_valid", "note": "ok",
                          "platform_status": "有效"},
                    files={"screenshot": ("q.png", b"\x89PNG-fake", "image/png")})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "verified_valid"

    r = client.get(f"/api/certs/{vid}/screenshot")
    assert r.status_code == 200
    assert r.content == b"\x89PNG-fake"

    r = client.get(f"/api/bidders/{bid}/certs")
    assert r.status_code == 200
    assert r.json()[0]["provider"] == "manual"

    # unknown 无截图路径
    r = client.post(f"/api/bidders/{bid}/certs/refresh", headers={"X-Actor": "tester"})
    vid = r.json()["rows"][0]["id"]
    r = client.post(f"/api/certs/{vid}/manual", headers={"X-Actor": "tester"},
                    data={"status": "unknown", "note": "查不到"})
    assert r.status_code == 200
    assert r.json()["status"] == "unknown"


def test_api_disabled_returns_404(client, app_env, monkeypatch):
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_ENABLED", "0")
    pid = _mk_project("PRJ-CERT-OFF")
    bid = _mk_bidder(pid, "某公司")
    assert client.get(f"/api/projects/{pid}/certs/summary").status_code == 404
    assert client.get(f"/api/bidders/{bid}/certs").status_code == 404


def test_api_not_found(client, app_env):
    assert client.get("/api/bidders/99999/certs").status_code == 404
    assert client.get("/api/certs/99999/screenshot").status_code == 404
    r = client.post("/api/certs/99999/manual", headers={"X-Actor": "t"},
                    data={"status": "unknown", "note": "x"})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# 解析挂钩（不影响解析语义）
# ---------------------------------------------------------------------------
def test_parse_hook_failure_does_not_break_parse(client, app_env, monkeypatch):
    """build_cert_list 抛异常时解析任务照常完成（try/except 兜底语义）。"""
    from app.services import cert_verify_service

    def _boom(bidder_id):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(cert_verify_service, "build_cert_list", _boom)
    pid = _mk_project("PRJ-CERT-HOOK")
    bid = _mk_bidder(pid, "某公司")

    import pymupdf

    with pymupdf.open() as document:
        page = document.new_page(width=595, height=842)
        page.insert_text((72, 72), "投标文件正文内容，模拟真实 PDF 页面。")
        pdf_bytes = document.tobytes()

    r = client.post(f"/api/projects/{pid}/documents",
                    headers={"X-Actor": "tester"},
                    data={"kind": "bid", "bidder_id": str(bid)},
                    files={"file": ("投标文件.pdf", pdf_bytes, "application/pdf")})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]

    from tests.conftest import wait_job

    job = wait_job(client, job_id)
    assert job["status"] == "succeeded", job


# ---------------------------------------------------------------------------
# family 路由（纯函数）
# ---------------------------------------------------------------------------
def test_route_family():
    assert cvs.route_family("ISO9001") == "iso"
    assert cvs.route_family("GB/T22080") == "iso"
    assert cvs.route_family("CMMI") == "cmmi"
    assert cvs.route_family("CSMM") == "cmmi"
    assert cvs.route_family("CMA") == "cma"
    assert cvs.route_family("CCC") == "ccc"
    assert cvs.route_family("CNAS") == "cnas"
    assert cvs.route_family("SOMETHING") == "other"
    assert cvs.route_family("") == "other"


# ---------------------------------------------------------------------------
# P1：出网控制 outguard（白名单/限速/缓存/熔断）——全程 mock，不发真请求
# ---------------------------------------------------------------------------
def test_outguard_whitelist_and_circuit(app_env, monkeypatch, tmp_path):
    from app.cert_verify import outguard

    outguard.reset_state()
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", "")
    r = outguard.fetch_json("example.com", "http://example.com/x")
    assert r["error"] == "host_not_allowed"

    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", "example.com")
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        raise OSError("simulated network failure")

    monkeypatch.setattr(outguard.urllib.request, "urlopen", fake_urlopen)
    for _ in range(3):
        r = outguard.fetch_json("example.com", "http://example.com/x", use_cache=False)
        assert r["ok"] is False and r["error"] == "simulated network failure"
    # 连续 3 次失败 → 熔断，不再发请求
    before = calls["n"]
    r = outguard.fetch_json("example.com", "http://example.com/x", use_cache=False)
    assert r["error"] == "circuit_open"
    assert calls["n"] == before


def test_outguard_cache_hit(app_env, monkeypatch, tmp_path):
    from app.cert_verify import outguard

    outguard.reset_state()
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", "example.com")
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_RATE_S", "2")
    calls = {"n": 0}

    class _Resp:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        return _Resp()

    monkeypatch.setattr(outguard.urllib.request, "urlopen", fake_urlopen)
    cache = tmp_path / "cache"
    r1 = outguard.fetch_json("example.com", "http://example.com/q",
                             cache_key="k1", cache_dir=cache)
    assert r1["ok"] and not r1["cached"]
    r2 = outguard.fetch_json("example.com", "http://example.com/q",
                             cache_key="k1", cache_dir=cache)
    assert r2["ok"] and r2["cached"]
    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# P1：verify_certificates job 路由（mock Provider）
# ---------------------------------------------------------------------------
class _FakeProvider:
    slug = "fake"
    name = "测试机构"
    host = "example.com"

    def __init__(self, result):
        self._result = result
        self.requests = []

    def supported(self, req):
        return req.family == "iso" and bool(req.cert_number)

    def verify(self, req):
        self.requests.append(req)
        return self._result


def test_verify_certificates_job_with_mock_provider(app_env, monkeypatch):
    from app.cert_verify import providers as reg
    from app.cert_verify.providers.base import CertVerifyResult

    pid = _mk_project("PRJ-CERT-JOB")
    bid = _mk_bidder(pid, "杭州某某科技有限公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    rows = cvs.build_cert_list(bid)
    vid = rows[0].id

    fake = _FakeProvider(CertVerifyResult(
        status="verified_valid", platform_status="有效",
        holder_name="杭州某某科技有限公司", platform_valid_until="2027-09-20"))
    reg.register(fake)

    result = cvs.verify_certificates_job(_FakeCtx(), {"bidder_id": bid})
    assert result["total"] == 1 and result["verified"] == 1
    assert len(fake.requests) == 1
    assert fake.requests[0].cert_number == "02523Q30431R5M"

    row = cvs.get_verification(vid)
    assert row.status == "verified_valid"
    assert row.provider == "auto:fake"


def test_verify_job_skips_manual_and_cmmi(app_env, monkeypatch):
    from app.cert_verify import providers as reg
    from app.cert_verify.providers.base import CertVerifyResult

    pid = _mk_project("PRJ-CERT-JOB2")
    bid = _mk_bidder(pid, "某公司")
    _mk_doc(bid, pid, [ISO_PAGE, CMMI_PAGE])
    rows = cvs.build_cert_list(bid)
    iso = [r for r in rows if r.family == "iso"][0]
    cmmi = [r for r in rows if r.family == "cmmi"][0]

    # 人工已回填的 ISO 行不让自动覆盖
    cvs.manual_verify(iso.id, status="verified_valid", note="ok", operator="t",
                      platform_status="有效", screenshot=("a.png", b"\x89PNG"))

    fake = _FakeProvider(CertVerifyResult(status="unknown"))
    reg.register(fake)
    result = cvs.verify_certificates_job(_FakeCtx(), {"bidder_id": bid})

    assert result["verified"] == 0  # ISO 被跳过、CMMI 不路由
    assert cvs.get_verification(iso.id).status == "verified_valid"
    assert cvs.get_verification(iso.id).provider == "manual"
    assert cvs.get_verification(cmmi.id).status == "not_supported"


def test_verify_job_provider_exception_isolated(app_env):
    from app.cert_verify import providers as reg
    from app.cert_verify.providers.base import CertVerifyResult

    pid = _mk_project("PRJ-CERT-JOB3")
    bid = _mk_bidder(pid, "某公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    vid = cvs.build_cert_list(bid)[0].id

    class _Boom(_FakeProvider):
        def verify(self, req):
            raise RuntimeError("provider exploded")

    reg.register(_Boom(CertVerifyResult()))
    result = cvs.verify_certificates_job(_FakeCtx(), {"bidder_id": bid})
    assert result["unknown"] == 1
    row = cvs.get_verification(vid)
    assert row.status == "unknown"  # 降级不猜
    assert row.provider == "auto:fake"


class _FakeCtx:
    def start(self, total, message=""):
        pass

    def advance(self, n=1, message=None):
        pass

    def beat(self, message=None):
        pass

    def check_cancelled(self):
        pass


def test_verify_job_outbound_gate_keeps_pending(app_env, monkeypatch):
    """白名单未配置时自动查询不执行、行保持 pending（没查≠查过没查到）。"""
    from app.cert_verify import outguard
    from app.cert_verify import providers as reg
    from app.cert_verify.providers.base import CertVerifyResult

    outguard.reset_state()
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", "")

    pid = _mk_project("PRJ-CERT-GATE")
    bid = _mk_bidder(pid, "某公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    vid = cvs.build_cert_list(bid)[0].id

    class _GateProvider(_FakeProvider):
        host = "blocked.example.com"

        def verify(self, req):
            from app.cert_verify import outguard as og

            r = og.fetch_json(self.host, f"http://{self.host}/q", use_cache=False)
            return CertVerifyResult(status="unknown", error_kind=r["error"])

    fake = _GateProvider(CertVerifyResult())
    reg.register(fake)
    result = cvs.verify_certificates_job(_FakeCtx(), {"bidder_id": bid})

    row = cvs.get_verification(vid)
    assert row.status == "pending"  # 未执行查询，保持待核验
    assert result["skipped"] == 1 and result["verified"] == 0


# ---------------------------------------------------------------------------
# P1：联合智业 adapter（A 级纯 GET 通道，mock HTTP）
# ---------------------------------------------------------------------------
def _uicc_record(holder, cert_no, domain, status, valid_until="2028-03-21"):
    """科通真案例实测格式（2026-12-14）的 HTML 表格块。"""
    return (f"<tr><td>企业名称</td><td>{holder}</td></tr>"
            f"<tr><td>社会统一信用代码</td><td>91330106143255393R</td></tr>"
            f"<tr><td>证书编号</td><td>{cert_no}</td></tr>"
            f"<tr><td>认证领域</td><td>{domain}</td></tr>"
            f"<tr><td>证书状态</td><td>{status}</td></tr>"
            f"<tr><td>发证日期</td><td>2024-12-30</td></tr>"
            f"<tr><td>证书截止有效期</td><td>{valid_until}</td></tr>")


def _uicc_resp(body):
    return {"ok": True, "status": 200, "cached": False, "error": None, "body": body}


def test_uicc_company_mode_matches_family(monkeypatch):
    """企业名查询（科通真案例）：族命中+有效 → verified_valid + 反哺编号。"""
    from app.cert_verify import outguard
    from app.cert_verify.providers import uicc
    from app.cert_verify.providers.base import CertVerifyRequest

    outguard.reset_state()
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", uicc.HOST)
    req = CertVerifyRequest(cert_name="ISO9001", cert_number="",
                            holder_name="杭州科通电子工程有限公司",
                            normalized="ISO9001", family="iso")

    body = ("企业名称 杭州科通电子工程有限公司 社会统一信用代码 91330106143255393R "
            + _uicc_record("杭州科通电子工程有限公司", "04324Q33255R2S",
                           "GB/T19001-2016/ISO9001:2015", "有效")
            + _uicc_record("杭州科通电子工程有限公司", "04324E33110R1S",
                           "GB/T24001-2016/ISO14001:2015", "有效")
            + _uicc_record("杭州科通电子工程有限公司", "04323E30447R0S",
                           "GB/T24001-2016/ISO14001:2015", "已复评",
                           valid_until="2026-04-02"))
    monkeypatch.setattr(outguard, "fetch_json", lambda *a, **k: _uicc_resp(body))
    r = uicc.UiccProvider().verify(req)
    assert r.status == "verified_valid"
    assert r.matched_fields["cert_number"] == "04324Q33255R2S"
    assert r.platform_valid_until == "2028-03-21"
    assert r.holder_name == "杭州科通电子工程有限公司"

    # ISO14001 族：优先取有效的 04324E33110R1S，不取已复评的旧证
    req14 = CertVerifyRequest(cert_name="ISO14001", cert_number="",
                              holder_name="杭州科通电子工程有限公司",
                              normalized="ISO14001", family="iso")
    r = uicc.UiccProvider().verify(req14)
    assert r.status == "verified_valid"
    assert r.matched_fields["cert_number"] == "04324E33110R1S"

    # 族不在结果里 → unknown（可能他机构签发，不猜）
    req27 = CertVerifyRequest(cert_name="ISO27001", cert_number="",
                              holder_name="杭州科通电子工程有限公司",
                              normalized="ISO27001", family="iso")
    r = uicc.UiccProvider().verify(req27)
    assert r.status == "unknown" and r.error_kind == "family_not_in_results"


def test_uicc_number_mode_verdicts(monkeypatch):
    """编号查询：命中按状态定结论；查无按发证机构确认与否分流（防假阴性）。"""
    from app.cert_verify import outguard
    from app.cert_verify.providers import uicc
    from app.cert_verify.providers.base import CertVerifyRequest

    outguard.reset_state()
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", uicc.HOST)

    req = CertVerifyRequest(cert_name="ISO9001", cert_number="04324Q33255R2S",
                            holder_name="杭州科通电子工程有限公司",
                            normalized="ISO9001", family="iso",
                            issuer="北京联合智业认证有限公司")

    # 命中且有效
    body = _uicc_record("杭州科通电子工程有限公司", "04324Q33255R2S",
                        "GB/T19001-2016/ISO9001:2015", "有效")
    monkeypatch.setattr(outguard, "fetch_json", lambda *a, **k: _uicc_resp(body))
    r = uicc.UiccProvider().verify(req)
    assert r.status == "verified_valid"
    assert r.platform_valid_until == "2028-03-21"

    # 暂停 → status_abnormal
    body = _uicc_record("杭州科通电子工程有限公司", "04324Q33255R2S",
                        "GB/T19001-2016/ISO9001:2015", "暂停")
    monkeypatch.setattr(outguard, "fetch_json", lambda *a, **k: _uicc_resp(body))
    r = uicc.UiccProvider().verify(req)
    assert r.status == "verified_invalid" and r.mismatch_kind == "status_abnormal"

    # 单位不符 → holder_mismatch
    body = _uicc_record("完全不同公司有限公司", "04324Q33255R2S",
                        "GB/T19001-2016/ISO9001:2015", "有效")
    monkeypatch.setattr(outguard, "fetch_json", lambda *a, **k: _uicc_resp(body))
    r = uicc.UiccProvider().verify(req)
    assert r.status == "verified_invalid" and r.mismatch_kind == "holder_mismatch"

    # 查无 + 发证机构=联合智业 → number_not_found（确认缺）
    not_found = "<html>没有找到符合查询条件的证书，请输入企业全名或者证书编号重新查询。</html>"
    monkeypatch.setattr(outguard, "fetch_json", lambda *a, **k: _uicc_resp(not_found))
    r = uicc.UiccProvider().verify(req)
    assert r.status == "verified_invalid" and r.mismatch_kind == "number_not_found"

    # 查无 + 发证机构不明（可能是万泰/天一正等他家签发）→ unknown 不猜
    req_open = CertVerifyRequest(cert_name="ISO9001", cert_number="17421Q21885R1S",
                                 holder_name="杭州致成电子科技有限公司",
                                 normalized="ISO9001", family="iso", issuer="")
    r = uicc.UiccProvider().verify(req_open)
    assert r.status == "unknown" and r.error_kind == "not_found_issuer_unconfirmed"

    # 发证机构明确是他家（天一正）→ 不路由
    req_other = CertVerifyRequest(cert_name="ISO9001", cert_number="02623Q30431R5M-HZ",
                                  holder_name="杭州诚道科技股份有限公司",
                                  normalized="ISO9001", family="iso",
                                  issuer="北京天一正认证中心有限公司")
    assert not uicc.UiccProvider().supported(req_other)


def test_uicc_adapter_parse_error_never_guesses(monkeypatch):
    from app.cert_verify import outguard
    from app.cert_verify.providers import uicc
    from app.cert_verify.providers.base import CertVerifyRequest

    outguard.reset_state()
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", uicc.HOST)
    req = CertVerifyRequest(cert_name="ISO9001", cert_number="X1", family="iso",
                            issuer="北京联合智业认证有限公司")

    # 形态认不出 → unknown/parse_error（不猜）
    monkeypatch.setattr(outguard, "fetch_json", lambda *a, **k: _uicc_resp("<html>系统升级中</html>"))
    r = uicc.UiccProvider().verify(req)
    assert r.status == "unknown" and r.error_kind == "parse_error"

    # 出网失败 → unknown（不猜）
    monkeypatch.setattr(outguard, "fetch_json",
                        lambda *a, **k: {"ok": False, "status": 0, "cached": False,
                                         "error": "network_error", "body": ""})
    r = uicc.UiccProvider().verify(req)
    assert r.status == "unknown" and r.error_kind == "network_error"


def test_extract_issuer():
    from app.services.cert_verify_service import extract_issuer

    assert extract_issuer("发证机构 | 北京联合智业认证有限公司") == "北京联合智业认证有限公司"
    assert extract_issuer("认证机构：北京天一正认证中心有限公司") == "北京天一正认证中心有限公司"
    assert extract_issuer("WIT将在本证书上加贴合格标志 萬泰證") == "杭州万泰认证有限公司"
    assert extract_issuer("普通正文没有机构信息") == ""


def test_quick_links_shape():
    from app.cert_verify.quicklinks import quick_links

    links = quick_links("02521Q31001")
    assert len(links) >= 4
    names = [l["name"] for l in links]
    assert "认E云" in names
    # 编号能预填的预填
    wantai = [l for l in links if l["name"] == "万泰认证"][0]
    assert "02521Q31001" in wantai["url"]


# ---------------------------------------------------------------------------
# P1：天一正 adapter（A 级纯表单 POST，2026-12-15 诚道真案例实测格式）
# ---------------------------------------------------------------------------
def _btcc_record(holder, cert_no, domain, valid_from, valid_until, status):
    return ("<tr><td>企业名称</td><td>%s</td></tr>"
            "<tr><td>统一社会信用代码</td><td>9133010366231659XU</td></tr>"
            "<tr><td>证书编号</td><td>%s</td></tr>"
            "<tr><td>认可机构</td><td>CNAS</td></tr>"
            "<tr><td>省 份</td><td>浙江</td></tr>"
            "<tr><td>认证领域</td><td>%s</td></tr>"
            "<tr><td>证书有效期</td><td>%s ~ %s</td></tr>"
            "<tr><td>证书状态</td><td>%s</td></tr>"
            % (holder, cert_no, domain, valid_from, valid_until, status))


def test_btcc_number_mode_cancelled_and_valid(monkeypatch):
    """编号查询真案例（诚道）：旧证注销→invalid；命中有效证→valid。"""
    from app.cert_verify import outguard
    from app.cert_verify.providers import btcc
    from app.cert_verify.providers.base import CertVerifyRequest

    outguard.reset_state()
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", btcc.HOST)
    domain = "质量管理体系(认证模式：GB/T 19001-2016 / ISO 9001:2015)"

    # 诚道真案例：标书旧证 02623Q30431R5M-HZ 注销 + 现证 02626Q00487R601 有效
    body = "<html>1.有效证书" + _btcc_record(
        "杭州诚道科技股份有限公司", "02626Q00487R601", domain,
        "2026-04-20", "2029-04-19", "有效") + \
        "2.无效证书" + _btcc_record(
        "杭州诚道科技股份有限公司", "02623Q30431R5M-HZ", domain,
        "2023-03-20", "2026-04-19", "注销（2026-04-19）") + "</html>"

    monkeypatch.setattr(outguard, "fetch_json",
                        lambda *a, **k: {"ok": True, "status": 200, "cached": False,
                                         "error": None, "body": body})
    req = CertVerifyRequest(cert_name="ISO9001", cert_number="02623Q30431R5M-HZ",
                            holder_name="杭州诚道科技股份有限公司",
                            normalized="ISO9001", family="iso",
                            issuer="北京天一正认证中心有限公司")
    r = btcc.BtccProvider().verify(req)
    assert r.status == "verified_invalid" and r.mismatch_kind == "status_abnormal"
    assert r.platform_status.startswith("注销")
    assert r.platform_valid_until == "2026-04-19"

    # 现证编号 → valid
    req2 = CertVerifyRequest(cert_name="ISO9001", cert_number="02626Q00487R601",
                             holder_name="杭州诚道科技股份有限公司",
                             normalized="ISO9001", family="iso",
                             issuer="北京天一正认证中心有限公司")
    monkeypatch.setattr(outguard, "fetch_json",
                        lambda *a, **k: {"ok": True, "status": 200, "cached": False,
                                         "error": None, "body": body})
    r = btcc.BtccProvider().verify(req2)
    assert r.status == "verified_valid"
    assert r.platform_valid_until == "2029-04-19"


def test_btcc_company_mode_and_issuer_routing(monkeypatch):
    """企业名模式族匹配 + 发证机构路由（他家不路由、查无分流）。"""
    from app.cert_verify import outguard
    from app.cert_verify.providers import btcc
    from app.cert_verify.providers.base import CertVerifyRequest

    outguard.reset_state()
    monkeypatch.setenv("BID_EVAL_CERT_VERIFY_HOSTS", btcc.HOST)
    domain = "质量管理体系(认证模式：GB/T 19001-2016 / ISO 9001:2015)"
    body = "1.有效证书" + _btcc_record(
        "杭州诚道科技股份有限公司", "02626Q00487R601", domain,
        "2026-04-20", "2029-04-19", "有效")

    monkeypatch.setattr(outguard, "fetch_json",
                        lambda *a, **k: {"ok": True, "status": 200, "cached": False,
                                         "error": None, "body": body})
    req = CertVerifyRequest(cert_name="ISO9001", cert_number="",
                            holder_name="杭州诚道科技股份有限公司",
                            normalized="ISO9001", family="iso", issuer="")
    r = btcc.BtccProvider().verify(req)
    assert r.status == "verified_valid"
    assert r.matched_fields["cert_number"] == "02626Q00487R601"

    # 发证机构明确是联合智业 → 不路由到天一正
    req_other = CertVerifyRequest(cert_name="ISO9001", cert_number="X",
                                  normalized="ISO9001", family="iso",
                                  issuer="北京联合智业认证有限公司")
    assert not btcc.BtccProvider().supported(req_other)

    # 查无 + 机构=天一正 → number_not_found；机构不明 → unknown
    not_found = "<html>alert('没有查询到相关信息！')</html>"
    monkeypatch.setattr(outguard, "fetch_json",
                        lambda *a, **k: {"ok": True, "status": 200, "cached": False,
                                         "error": None, "body": not_found})
    req_n = CertVerifyRequest(cert_name="ISO9001", cert_number="NOCERT123",
                              normalized="ISO9001", family="iso",
                              issuer="北京天一正认证中心有限公司")
    r = btcc.BtccProvider().verify(req_n)
    assert r.status == "verified_invalid" and r.mismatch_kind == "number_not_found"

    req_open = CertVerifyRequest(cert_name="ISO9001", cert_number="NOCERT123",
                                 normalized="ISO9001", family="iso", issuer="")
    r = btcc.BtccProvider().verify(req_open)
    assert r.status == "unknown" and r.error_kind == "not_found_issuer_unconfirmed"


def test_issuer_number_pairing_and_multi_issuer_guard():
    """编号配对优先 + 多机构兜底不猜（2026-12-15 诚道假阴性实证回归）。"""
    from app.services.cert_verify_service import _issuer_for

    # 诚道形态：45页=天一正(ISO9001)，47页=ISO27001副本(无机构)，
    # 48页=认E云截图(编号19924IS00206ROM + 中标华信)。OCR 把 R0M 写成 ROM。
    pages = {
        45: "质量管理体系认证证书 证书编号：02623Q30431R5M-HZ 北京天一正认证中心有限公司",
        47: "信息安全管理体系认证证书 证书编号：19924IS00206R0M 兹证明 杭州诚道科技股份有限公司",
        48: "当前位置：认证结果 证书编号：19924IS00206ROM 有效 "
            "发证机构：中标华信（北京）认证中心有限公司 证书到期日期：2027-05-30",
    }

    # ISO27001 行（编号 19924IS00206R0M）：编号配对命中48页 → 中标华信
    assert _issuer_for([47], pages, "19924IS00206R0M") == "中标华信（北京）认证中心有限公司"
    # ISO9001 行：编号配对命中45页 → 天一正
    assert _issuer_for([45], pages, "02623Q30431R5M-HZ") == "北京天一正认证中心有限公司"

    # 无编号且行级页无机构：全册有两家 → ambiguous 置空不猜
    assert _issuer_for([47], pages, "") == ""
    # 全册只有一家 → 兜底可用
    only_one = {45: pages[45], 47: pages[47]}
    assert _issuer_for([47], only_one, "") == "北京天一正认证中心有限公司"


def test_url_number_overrides_ocr_variant():
    """投标人查询 URL 编号优先（I/1 OCR 错位修正，2026-12-14 致成实证）。"""
    from app.services.cert_verify_service import _bind_cert_number, _extract_rows

    # 证书页文本：I 被 OCR 成 1；投标人 URL：真编号（I）
    pages = [
        {"document_id": 7, "page_no": 43, "text":
         "信息安全管理体系认证证书 注册号：03501231S20097R0M 兹证明 杭州致成电子科技有限公司"},
        {"document_id": 7, "page_no": 44, "text":
         "查询网址： http://cx.cnca.cn/CertECloud/result/skipDetail?rzjgId=CNCA-R-2002-035"
         "&certNumber=0350123IS20097R0M&showtemp=1"},
    ]
    rows = _extract_rows(pages)
    iso = [r for r in rows if r.cert_normalized == "ISO27001"]
    assert iso, f"应抽到 ISO27001：{[(r.cert_name, r.cert_normalized) for r in rows]}"
    # URL 优先（只差 I/1 变体）
    assert iso[0].cert_number == "0350123IS20097R0M", iso[0].cert_number

    # 无 URL 时按页内唯一编号（直接测绑定）
    from app.engine.material_inventory import certificate_numbers
    nums = {1: certificate_numbers("证书编号：ABCDE12345")}
    assert _bind_cert_number([1], nums, set()) == "ABCDE12345"
    # URL 变体不同（非 I/1 O/0 关系）→ 不覆盖
    assert _bind_cert_number([1], nums, {"ZZZZ99999"}) == "ABCDE12345"


def test_stale_auto_result_superseded_on_issuer_reroute(app_env):
    """issuer 变更后旧 auto「查不到」作废回 pending（2026-12-14 致成实证）。"""
    # 前序用例 register 的 mock provider 是模块级全局 → 先清，防泄漏改写路由
    from app.cert_verify import providers as _reg
    _reg._REGISTRY.clear()

    pid = _mk_project("PRJ-CERT-REROUTE")
    bid = _mk_bidder(pid, "杭州致成电子科技有限公司")
    _mk_doc(bid, pid, [ISO_PAGE])
    vid = cvsid = cvs.build_cert_list(bid)[0].id

    # 模拟第一轮：无 issuer 时被 uicc 查过 → unknown
    with session_scope() as s:
        from app.db.models import CertificateVerification as CV
        row = s.get(CV, vid)
        row.provider = "auto:uicc"
        row.status = "unknown"
        row.platform_status = "查无记录"
        row.source_pages_json = {"issuer": "兴原认证中心有限公司",
                                 "pages": [1]}

    change = cvs.auto_verify_row(vid)
    assert change is not None and change["status"] == "pending"
    row2 = cvs.get_verification(vid)
    assert row2.status == "pending"
    assert row2.provider is None
    assert row2.platform_status is None
    # 历史留痕
    hist = (row2.provider_result_json or {}).get("history") or []
    assert any(h.get("status") == "superseded" for h in hist)


def test_quick_links_issuer_priority():
    """发证机构匹配的链接置顶、认E云兜底沉底（2026-12-14 致成实证）。"""
    from app.cert_verify.quicklinks import quick_links

    links = quick_links("17421Q21885R1S", issuer="华信创（北京）认证中心有限公司")
    assert links[0]["name"] == "华信创"
    assert links[-1]["name"] == "认E云"

    links2 = quick_links("0350123IS20097R0M", issuer="兴原认证中心有限公司")
    assert links2[0]["name"] == "兴原认证"

    # 无 issuer：认E云仍沉底，其余固定序
    links3 = quick_links("X1")
    assert links3[-1]["name"] == "认E云"


def test_number_found_on_family_page_not_first_page():
    """首见页无编号→同族扫描页找（2026-12-16 先进数通/龙即实证）。"""
    from app.services.cert_verify_service import _extract_rows

    pages = [
        # 目录页：只列证书名，无编号（首见页）
        {"document_id": 4, "page_no": 5,
         "text": "投标人情况表 ISO9001 ISO27001 ISO20000 目录"},
        # 扫描页：真编号在这
        {"document_id": 4, "page_no": 111,
         "text": "ISO9001 注册号：016ZB25Q30420R7L 质量管理体系认证证书 兹证明 北京先进数通信息技术股份公司"},
    ]
    rows = _extract_rows(pages)
    iso = [r for r in rows if r.cert_normalized == "ISO9001"]
    assert iso, f"应抽到 ISO9001：{[(r.cert_name, r.cert_normalized) for r in rows]}"
    assert iso[0].cert_number == "016ZB25Q30420R7L", iso[0].cert_number


def test_number_gap_labels_and_cmmi_appraisal():
    """无编号标因（scan_unread/cert_copy_missing）+ 英文 CMMI 评估编号（12-17 实证）。"""
    from app.services.cert_verify_service import _extract_rows

    pages = [
        # 先进数通形态：扫描证书页在（兹证明/认证证书）但编号行 OCR 漏识
        {"document_id": 4, "page_no": 109, "text":
         "信息技术服务管理体系认证证书 (正本) 兹证明 北京先进数通信息技术股份公司 "
         "已按照 ISO/IEC 20000-1:2018 标准要求建立"},
        # 龙即形态：仅企业介绍提及，标书未附证书
        {"document_id": 13, "page_no": 711, "text":
         "企业简介 表1 主要荣誉资质 CMMI（软件能力成熟度集成模型）5 级 "
         "ISO14001 环境管理体系认证 ISO45001 职业健康安全管理体系认证"},
        # 先进数通 CMMI 英文证书：评估编号 #64903
        {"document_id": 4, "page_no": 112, "text":
         "CMMI五级 CERTIFICATE OF ACHIEVEMENT Advanced Digital Technology "
         "has successfully achieved CMMI-DEV v2.0 Maturity Level 5 as rated "
         "during a CMMI Benchmark appraisal (#64903) Issue Date: May 13, 2023"},
    ]
    rows = _extract_rows(pages)
    by = {r.cert_normalized: r for r in rows}

    assert by["ISO20000"].cert_number == ""
    assert by["ISO20000"].source_pages.get("number_gap") == "scan_unread"
    assert by["ISO14001"].source_pages.get("number_gap") == "cert_copy_missing"
    # CMMI 英文评估编号
    assert by["CMMI"].cert_number == "64903", by["CMMI"].cert_number


# ---------------------------------------------------------------------------
# 视觉补读（scan_unread 行；2026-12-18 加视觉）
# ---------------------------------------------------------------------------
def test_visual_read_parses_contract():
    from app.cert_verify.visual_read import _parse_number

    assert _parse_number('{"cert_number": "016ZB25Q30420R7L"}') == "016ZB25Q30420R7L"
    assert _parse_number('{"cert_number": null}') is None
    assert _parse_number("编号：038251S2511R2M") == "038251S2511R2M"
    assert _parse_number("看不清") is None
    assert _parse_number('{"cert_number": "无"}') is None
    # 形态不对（无数字/过短）不猜
    assert _parse_number('{"cert_number": "ABCDEFG"}') is None
    assert _parse_number('{"cert_number": "A1"}') is None


def test_visual_read_fills_scan_unread_rows(app_env, monkeypatch):
    """scan_unread 行视觉补读回填；非 scan_unread 不碰；撞键不覆盖。"""
    pid = _mk_project("PRJ-CERT-VL")
    bid = _mk_bidder(pid, "北京先进数通信息技术股份公司")
    doc_id = _mk_doc(bid, pid, [ISO_PAGE])
    rows = cvs.build_cert_list(bid)
    vid = rows[0].id

    # 造 scan_unread 行（ISO 有编号但置空模拟 OCR 漏识）+ 撞键行
    with session_scope() as s:
        from app.db.models import CertificateVerification as CV
        row = s.get(CV, vid)
        row.cert_number = ""
        row.source_pages_json = {"number_gap": "scan_unread", "document_id": doc_id,
                                 "pages": [1]}
        s.add(CV(project_id=pid, bidder_id=bid, cert_name="ISO27001",
                 cert_normalized="ISO27001", family="iso", cert_number="",
                 source_pages_json={"number_gap": "pending", "document_id": doc_id,
                                    "pages": [1]}))

    from sqlalchemy import select

    monkeypatch.setattr(
        "app.cert_verify.visual_read.read_number_from_doc",
        lambda *a, **k: "016ZB25Q30420R7L")
    out = cvs.visual_read_numbers(bid)
    assert out["read"] == 1 and out["filled"] == 1, out  # 只碰 scan_unread
    row2 = cvs.get_verification(vid)
    assert row2.cert_number == "016ZB25Q30420R7L"
    hist = (row2.provider_result_json or {}).get("history") or []
    assert any(h.get("provider") == "visual_read" for h in hist)

    # 撞键：另一行读出同一编号 → 不覆盖已占该编号的行
    with session_scope() as s:
        from app.db.models import CertificateVerification as CV
        other = s.execute(select(CV).where(CV.bidder_id == bid,
                                           CV.cert_normalized == "ISO27001")
                          ).scalars().first()
        other.source_pages_json = {"number_gap": "scan_unread", "document_id": doc_id,
                                   "pages": [1]}
    out2 = cvs.visual_read_numbers(bid)
    assert out2["filled"] == 0 and out2["missed"] == 1, out2
