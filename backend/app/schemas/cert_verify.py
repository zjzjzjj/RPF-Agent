"""证书核验契约。"""
from __future__ import annotations

from pydantic import BaseModel


class CertVerificationOut(BaseModel):
    id: int
    project_id: str
    bidder_id: int
    cert_name: str
    cert_normalized: str
    family: str
    cert_number: str
    valid_until: str | None = None
    source_pages: dict | None = None
    stale: bool = False
    provider: str | None = None
    status: str
    mismatch_kind: str | None = None
    platform_status: str | None = None
    holder_name: str | None = None
    platform_valid_until: str | None = None
    screenshot_path: str | None = None
    note: str | None = None
    operator: str | None = None
    queried_at: str | None = None
    quick_links: list[dict] = []


class CertSummaryItem(BaseModel):
    bidder_id: int
    name: str
    total: int
    pending: int
    valid: int
    invalid: int
    unknown: int
    not_supported: int
    stale: int


class CertRefreshOut(BaseModel):
    bidder_id: int
    rows: list[CertVerificationOut]


class CertManualVerifyOut(BaseModel):
    id: int
    status: str
    mismatch_kind: str | None = None
    corrected: bool = False
