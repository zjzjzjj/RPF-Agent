"""证书核验 API（查验线，与评分完全独立）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app import config
from app.deps import get_actor
from app.errors import NotFound, ValidationFailed
from app.schemas.cert_verify import (
    CertManualVerifyOut,
    CertRefreshOut,
    CertSummaryItem,
    CertVerificationOut,
)
from app.cert_verify.quicklinks import quick_links
from app.services import cert_verify_service as cvs
from app.services import audit_service

router = APIRouter(tags=["cert-verify"])


def _enabled_or_404() -> None:
    if not cvs.enabled():
        raise NotFound("证书核验功能未启用")


def _to_out(row) -> CertVerificationOut:
    return CertVerificationOut(
        id=row.id,
        project_id=row.project_id,
        bidder_id=row.bidder_id,
        cert_name=row.cert_name,
        cert_normalized=row.cert_normalized,
        family=row.family,
        cert_number=row.cert_number,
        valid_until=row.valid_until,
        source_pages=row.source_pages_json,
        stale=bool(row.stale),
        provider=row.provider,
        status=row.status,
        mismatch_kind=row.mismatch_kind,
        platform_status=row.platform_status,
        holder_name=row.holder_name,
        platform_valid_until=row.platform_valid_until,
        screenshot_path=row.screenshot_path,
        note=row.note,
        operator=row.operator,
        queried_at=row.queried_at.isoformat() if row.queried_at else None,
        quick_links=quick_links(
            row.cert_number, row.cert_name,
            issuer=str((row.source_pages_json or {}).get("issuer") or "")),
    )


@router.get("/projects/{project_id}/certs/summary",
            response_model=list[CertSummaryItem])
def get_cert_summary(project_id: str) -> list[CertSummaryItem]:
    _enabled_or_404()
    return [CertSummaryItem(**item) for item in cvs.summary_for_project(project_id)]


@router.get("/bidders/{bidder_id}/certs", response_model=list[CertVerificationOut])
def get_bidder_certs(bidder_id: int) -> list[CertVerificationOut]:
    _enabled_or_404()
    return [_to_out(row) for row in cvs.list_for_bidder(bidder_id)]


@router.post("/bidders/{bidder_id}/certs/refresh", response_model=CertRefreshOut)
def refresh_bidder_certs(bidder_id: int, actor: str = Depends(get_actor)) -> CertRefreshOut:
    _enabled_or_404()
    rows = cvs.build_cert_list(bidder_id)
    audit_service.log(rows[0].project_id if rows else None, actor,
                      "cert.list_refresh", "bidder", str(bidder_id),
                      {"rows": len(rows)})
    return CertRefreshOut(bidder_id=bidder_id, rows=[_to_out(r) for r in rows])


@router.post("/certs/{vid}/manual", response_model=CertManualVerifyOut)
def manual_verify(
    vid: int,
    status: str = Form(...),
    note: str = Form(...),
    platform_status: str | None = Form(None),
    holder_name: str | None = Form(None),
    platform_valid_until: str | None = Form(None),
    screenshot: UploadFile | None = File(None),
    actor: str = Depends(get_actor),
) -> CertManualVerifyOut:
    _enabled_or_404()
    shot: tuple[str, bytes] | None = None
    if screenshot is not None:
        content = screenshot.file.read()
        if content:
            shot = (screenshot.filename or "screenshot.png", content)
    result = cvs.manual_verify(
        vid,
        status=status.strip(),
        note=note,
        operator=actor,
        platform_status=(platform_status or "").strip() or None,
        holder_name=(holder_name or "").strip() or None,
        platform_valid_until=(platform_valid_until or "").strip() or None,
        screenshot=shot,
    )
    return CertManualVerifyOut(**result)


class CertVerifyJobOut(BaseModel):
    job_id: int


@router.post("/bidders/{bidder_id}/certs/verify", response_model=CertVerifyJobOut)
def start_auto_verify(bidder_id: int, actor: str = Depends(get_actor)) -> CertVerifyJobOut:
    """P1 自动查验：对 pending 证书逐本走机构查询 Provider（限速+缓存+熔断）。
    与评分并行、互不阻塞；查不到的留人工栏。"""
    _enabled_or_404()
    from app.jobs.queue import submit

    job_id = submit("verify_certificates", {"bidder_id": bidder_id})
    audit_service.log(None, actor, "cert.verify_auto_start", "bidder", str(bidder_id),
                      {"job_id": job_id})
    return CertVerifyJobOut(job_id=job_id)


class CertVisualReadOut(BaseModel):
    job_id: int


@router.post("/bidders/{bidder_id}/certs/visual-read", response_model=CertVisualReadOut)
def start_visual_read(bidder_id: int, actor: str = Depends(get_actor)) -> CertVisualReadOut:
    """视觉补读：对 scan_unread（扫描件 OCR 漏识编号）行渲染页图走 VL 补读编号。"""
    _enabled_or_404()
    from app.jobs.queue import submit

    job_id = submit("cert_visual_read", {"bidder_id": bidder_id})
    audit_service.log(None, actor, "cert.visual_read_start", "bidder", str(bidder_id),
                      {"job_id": job_id})
    return CertVisualReadOut(job_id=job_id)


@router.get("/certs/{vid}/screenshot")
def get_cert_screenshot(vid: int) -> FileResponse:
    _enabled_or_404()
    if not config.cert_verify_enabled():
        raise NotFound("证书核验功能未启用")
    path = cvs.replace_screenshot(vid)
    media = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "max-age=86400"})
