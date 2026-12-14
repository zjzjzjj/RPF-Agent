"""API 路由聚合。"""
from __future__ import annotations

from fastapi import APIRouter

from app.api import bidders, cert_verify, documents, imports, jobs, material, projects, reports, rules, runs, scores

api_router = APIRouter()
api_router.include_router(projects.router)
api_router.include_router(imports.router)
api_router.include_router(documents.router)
api_router.include_router(material.router)
api_router.include_router(rules.router)
api_router.include_router(bidders.router)
api_router.include_router(runs.router)
api_router.include_router(scores.router)
api_router.include_router(reports.router)
api_router.include_router(cert_verify.router)
api_router.include_router(jobs.router)
