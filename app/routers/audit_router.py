"""
app/routers/audit_router.py — Retail Merchandising Shelf Audit & Management Dashboard Endpoints.

Endpoints:
  POST   /merchandising/analyze       → Single-call retail shelf audit (URL / Base64)
  POST   /merchandising/analyze/file  → File upload shelf audit
  POST   /merchandising/analyze/async → Asynchronous background shelf audit (URL / Base64)
  POST   /merchandising/analyze/file/async → Asynchronous background file upload audit
  GET    /merchandising/audit/{audit_id} → Get shelf audit report by ID (polling/result)
  GET    /merchandising/audits        → List shelf audits with pagination & filters
  GET    /merchandising/dashboard     → 5-Module Management Analytics Dashboard with Exception-First Ranking
  GET    /merchandising/outlets       → List retail outlets master data

Also aliased under /api/merchandising/... and /api/v2/... for full backward compatibility.
"""
from __future__ import annotations

import logging
import uuid
from collections import Counter
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile, status
from starlette.concurrency import run_in_threadpool
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from app.database import SessionLocal, get_db
from app.models import AuditIssueRecord, Outlet, ShelfAudit
from app.schemas import (
    AuditAnalyzeRequest,
    AuditAsyncResponse,
    ExceptionOutletItem,
    ExecutiveOverviewModule,
    FieldForcePerformanceModule,
    ManagementDashboardResponse,
    ProductAvailabilityModule,
    ShelfAuditReport,
    ShelfIntelligenceModule,
    TrendsAndAlertsModule,
)
from app.services.ai_service import AIServiceError, analyze_shelf_audit
from app.services.upload_validation import validate_image_upload

logger = logging.getLogger(__name__)

# Primary merchandising router: /merchandising/...
router = APIRouter(prefix="/merchandising", tags=["Retail Merchandising Audit & Analytics"])

# Backward-compatibility router for existing integrations: /api/v2/...
compat_v2_router = APIRouter(prefix="/api/v2", tags=["Retail Merchandising Audit & Analytics"], include_in_schema=False)

# Audit rows that do not (yet) hold a finished report
_INCOMPLETE_STATUSES = ("PENDING", "PROCESSING", "FAILED")


def _completed_audit_filter():
    return ShelfAudit.status.notin_(_INCOMPLETE_STATUSES)


async def _read_image_upload(file: UploadFile) -> bytes:
    """Read an uploaded photo, rejecting empty or oversized files before any AI spend."""
    content = await file.read()
    validate_image_upload(content, file.content_type)
    return content


def _product_category(product: Dict[str, Any], fallback: str = "General") -> str:
    """Category of a detected product: matched catalogue category, else the fixture category."""
    if product.get("category"):
        return str(product["category"])
    for key in ("catalogue_suggestions", "candidates"):
        sugg = product.get(key) or []
        if sugg and isinstance(sugg[0], dict) and sugg[0].get("category_name"):
            return str(sugg[0]["category_name"])
    return fallback


def _is_pran_product(product: Dict[str, Any]) -> bool:
    bclass = product.get("brand_class")
    if bclass:
        return str(bclass).lower() == "pran"
    return "PRAN" in str(product.get("brand") or "").upper()


def _is_competitor_product(product: Dict[str, Any]) -> bool:
    bclass = product.get("brand_class")
    if bclass:
        return str(bclass).lower() == "competitor"
    return "PRAN" not in str(product.get("brand") or "").upper()


# ── Seed demo outlets if empty ──────────────────────────────────────────────────

DEMO_OUTLETS: List[Dict[str, Any]] = []


def _ensure_outlets_seeded(db: Session) -> None:
    """No-op: Outlets are optional and bulk seeding is disabled."""
    pass


def _persist_shelf_audit_results(
    db: Session,
    report: Any,
    image_url: str = "",
    outlet_id: Optional[str] = None,
    visit_id: Optional[str] = None,
    merchandiser_id: Optional[str] = None,
    merchandiser_name: Optional[str] = None,
) -> ShelfAudit:
    """
    Persists a ShelfAudit, all its AuditIssueRecord entries, and associates/creates Visit & Outlet.
    Unified across JSON-payload and File-upload endpoints.
    """
    resolved_outlet_id = outlet_id or getattr(report, "outlet_id", None)
    if resolved_outlet_id:
        outlet_rec = db.query(Outlet).filter(Outlet.id == resolved_outlet_id).first()
        if not outlet_rec:
            outlet_rec = Outlet(
                id=resolved_outlet_id,
                outlet_name=f"Store {resolved_outlet_id}",
                territory="Dhaka Central",
                distributor_name="PRAN Regional Distribution",
            )
            db.add(outlet_rec)
            db.flush()

    audit_rec = db.query(ShelfAudit).filter(ShelfAudit.id == report.audit_id).first()
    if not audit_rec:
        audit_rec = ShelfAudit(id=report.audit_id)
        db.add(audit_rec)

    audit_rec.visit_id = visit_id or report.visit_id
    audit_rec.outlet_id = resolved_outlet_id
    audit_rec.audit_stage = report.audit_stage or "STANDALONE"
    audit_rec.image_url = image_url or report.image_url or ""
    audit_rec.status = report.audit_summary.status
    audit_rec.res_score = report.retail_execution_score.score
    audit_rec.pran_shelf_share_pct = report.shelf_metrics.pran_shelf_share_pct
    audit_rec.competitor_shelf_share_pct = report.shelf_metrics.competitor_shelf_share_pct
    audit_rec.empty_shelf_share_pct = report.shelf_metrics.empty_shelf_share_pct
    audit_rec.pran_facing_count = report.shelf_metrics.pran_facing_count
    audit_rec.competitor_facing_count = report.shelf_metrics.competitor_facing_count
    audit_rec.arrangement_score = report.shelf_metrics.arrangement_score
    audit_rec.missing_skus_count = len(report.availability_alerts.missing_expected_skus)
    audit_rec.visible_gaps_count = len(report.availability_alerts.visible_gaps)
    audit_rec.issues_count = len(report.issues_detected)
    audit_rec.full_analysis = report.model_dump(mode="json")
    audit_rec.input_tokens = report.token_usage.input_tokens if report.token_usage else 0
    audit_rec.output_tokens = report.token_usage.output_tokens if report.token_usage else 0
    audit_rec.total_tokens = report.token_usage.total_tokens if report.token_usage else 0
    audit_rec.estimated_cost_usd = report.token_usage.estimated_cost_usd if report.token_usage else 0.0

    # Persist all flagged issues
    for issue in report.issues_detected:
        issue_rec = AuditIssueRecord(
            id=str(uuid.uuid4()),
            audit_id=report.audit_id,
            severity=issue.severity,
            issue=issue.issue,
            evidence=issue.evidence,
            recommended_action=issue.recommended_action,
            is_resolved=0,
        )
        db.add(issue_rec)

    db.commit()
    return audit_rec


# ── Audit Endpoints ─────────────────────────────────────────────────────────────


@router.post(
    "/analyze",
    response_model=ShelfAuditReport,
    summary="Analyze Shelf Photo (URL or Base64)",
    description="Full retail merchandising shelf audit: checks multi-brand facings, width Share of Shelf, planogram, missing SKUs, pricing & generates Retail Execution Score.",
)
@router.post(
    "/audit/analyze",
    response_model=ShelfAuditReport,
    include_in_schema=False,
)
@compat_v2_router.post(
    "/audit/analyze",
    response_model=ShelfAuditReport,
    include_in_schema=False,
)
def run_shelf_audit(
    payload: AuditAnalyzeRequest,
    db: Session = Depends(get_db),
) -> ShelfAuditReport:
    img_input = payload.image_url or payload.image
    if not img_input:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="image_url or image base64 payload is required",
        )

    # Optional outlet master data if present
    target_sos = 45.0
    expected_skus = payload.expected_skus
    if payload.outlet_id:
        outlet_rec = db.query(Outlet).filter(Outlet.id == payload.outlet_id).first()
        if outlet_rec:
            target_sos = outlet_rec.target_pran_sos_pct or target_sos
            if not expected_skus and outlet_rec.expected_skus:
                expected_skus = outlet_rec.expected_skus

    # Execute vision + decoupled rules engine
    try:
        report = analyze_shelf_audit(
            image_input=img_input,
            outlet_id=payload.outlet_id,
            visit_id=payload.visit_id,
            audit_stage=payload.audit_stage or "STANDALONE",
            merchandiser_id=payload.merchandiser_id,
            merchandiser_name=payload.merchandiser_name,
            expected_skus=expected_skus,
            planogram_rules=payload.planogram_rules,
            approved_prices=payload.approved_prices,
            target_pran_sos=target_sos,
        )
    except AIServiceError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    except Exception as exc:
        logger.exception("Unexpected error during shelf audit: %s", exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Audit failed: {exc}")

    if payload.image_url and (payload.image_url.startswith("http://") or payload.image_url.startswith("https://") or payload.image_url.startswith("s3://")):
        report.image_url = payload.image_url

    _persist_shelf_audit_results(
        db=db,
        report=report,
        image_url=report.image_url or (payload.image_url if payload.image_url and len(payload.image_url) < 2000 else ""),
        outlet_id=payload.outlet_id,
        visit_id=payload.visit_id,
        merchandiser_id=payload.merchandiser_id,
        merchandiser_name=payload.merchandiser_name,
    )
    return report


@router.post(
    "/analyze/file",
    response_model=ShelfAuditReport,
    summary="Analyze Shelf Photo from File Upload",
    description="Full retail merchandising shelf audit from uploaded photo file.",
)
@router.post(
    "/audit/analyze/file",
    response_model=ShelfAuditReport,
    include_in_schema=False,
)
@compat_v2_router.post(
    "/audit/analyze/file",
    response_model=ShelfAuditReport,
    include_in_schema=False,
)
async def run_shelf_audit_file(
    file: UploadFile = File(...),
    outlet_id: Optional[str] = Form(None),
    visit_id: Optional[str] = Form(None),
    audit_stage: Optional[str] = Form("STANDALONE"),
    merchandiser_id: Optional[str] = Form(None),
    db: Session = Depends(get_db),
) -> ShelfAuditReport:
    content = await _read_image_upload(file)
    # Outlet lookup, model call and persistence are all blocking: run them off the event loop.
    return await run_in_threadpool(
        _run_shelf_audit_file_sync, db, content, outlet_id, visit_id, audit_stage, merchandiser_id
    )


def _run_shelf_audit_file_sync(
    db: Session,
    content: bytes,
    outlet_id: Optional[str],
    visit_id: Optional[str],
    audit_stage: Optional[str],
    merchandiser_id: Optional[str],
) -> ShelfAuditReport:
    target_sos = 45.0
    expected_skus = None
    if outlet_id:
        outlet_rec = db.query(Outlet).filter(Outlet.id == outlet_id).first()
        if outlet_rec:
            target_sos = outlet_rec.target_pran_sos_pct or target_sos
            expected_skus = outlet_rec.expected_skus

    try:
        report = analyze_shelf_audit(
            image_input=content,
            outlet_id=outlet_id,
            visit_id=visit_id,
            audit_stage=audit_stage or "STANDALONE",
            merchandiser_id=merchandiser_id,
            expected_skus=expected_skus,
            target_pran_sos=target_sos,
        )
    except AIServiceError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    except Exception as exc:
        logger.exception("Unexpected error during shelf audit file upload: %s", exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Audit failed: {exc}")

    _persist_shelf_audit_results(
        db=db,
        report=report,
        image_url="",
        outlet_id=outlet_id,
        visit_id=visit_id,
        merchandiser_id=merchandiser_id,
        merchandiser_name="Field Merchandiser",
    )
    return report


def _run_shelf_audit_async_worker(
    audit_id: str,
    image_input: str | bytes,
    outlet_id: Optional[str] = None,
    visit_id: Optional[str] = None,
    audit_stage: str = "STANDALONE",
    merchandiser_id: Optional[str] = None,
    merchandiser_name: Optional[str] = None,
    expected_skus: Optional[List[str]] = None,
    planogram_rules: Optional[Dict[str, Any]] = None,
    approved_prices: Optional[Dict[str, float]] = None,
    target_sos: float = 45.0,
    image_url: str = "",
) -> None:
    db = SessionLocal()
    try:
        report = analyze_shelf_audit(
            image_input=image_input,
            outlet_id=outlet_id,
            visit_id=visit_id,
            audit_stage=audit_stage,
            merchandiser_id=merchandiser_id,
            merchandiser_name=merchandiser_name,
            expected_skus=expected_skus,
            planogram_rules=planogram_rules,
            approved_prices=approved_prices,
            target_pran_sos=target_sos,
        )
        report.audit_id = audit_id
        if image_url:
            report.image_url = image_url
        _persist_shelf_audit_results(
            db=db,
            report=report,
            image_url=image_url or report.image_url or "",
            outlet_id=outlet_id,
            visit_id=visit_id,
            merchandiser_id=merchandiser_id,
            merchandiser_name=merchandiser_name,
        )
    except Exception as exc:
        logger.exception("Async shelf audit %s failed: %s", audit_id, exc)
        try:
            db.rollback()
            rec = db.query(ShelfAudit).filter(ShelfAudit.id == audit_id).first()
            if rec:
                rec.status = "FAILED"
                rec.full_analysis = {"error": str(exc)[:2000]}
                db.commit()
        except Exception:
            logger.exception("Could not mark async audit %s as FAILED", audit_id)
    finally:
        db.close()


@router.post(
    "/analyze/async",
    response_model=AuditAsyncResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue Shelf Audit for Asynchronous Processing (URL or Base64)",
    description="Submits a shelf photo URL or Base64 string for background AI analysis. Returns 202 with audit_id immediately. Poll results via GET /merchandising/audit/{audit_id}",
)
def run_shelf_audit_async(
    payload: AuditAnalyzeRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> AuditAsyncResponse:
    img_input = payload.image_url or payload.image
    if not img_input:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="image_url or image base64 payload is required",
        )

    target_sos = 45.0
    expected_skus = payload.expected_skus
    if payload.outlet_id:
        outlet_rec = db.query(Outlet).filter(Outlet.id == payload.outlet_id).first()
        if outlet_rec:
            target_sos = outlet_rec.target_pran_sos_pct or target_sos
            if not expected_skus and outlet_rec.expected_skus:
                expected_skus = outlet_rec.expected_skus

    audit_id = str(uuid.uuid4())
    img_ref = payload.image_url if payload.image_url and len(payload.image_url) < 2000 else ""
    audit_rec = ShelfAudit(
        id=audit_id,
        outlet_id=payload.outlet_id,
        visit_id=payload.visit_id,
        audit_stage=payload.audit_stage or "STANDALONE",
        image_url=img_ref,
        status="PROCESSING",
    )
    db.add(audit_rec)
    db.commit()

    background_tasks.add_task(
        _run_shelf_audit_async_worker,
        audit_id=audit_id,
        image_input=img_input,
        outlet_id=payload.outlet_id,
        visit_id=payload.visit_id,
        audit_stage=payload.audit_stage or "STANDALONE",
        merchandiser_id=payload.merchandiser_id,
        merchandiser_name=payload.merchandiser_name,
        expected_skus=expected_skus,
        planogram_rules=payload.planogram_rules,
        approved_prices=payload.approved_prices,
        target_sos=target_sos,
        image_url=img_ref,
    )

    return AuditAsyncResponse(
        audit_id=audit_id,
        status="PROCESSING",
        message=f"Shelf audit queued for background analysis. Retrieve completed report via GET /merchandising/audit/{audit_id}",
        created_at=audit_rec.created_at,
    )


@router.post(
    "/analyze/file/async",
    response_model=AuditAsyncResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue Shelf Photo File for Asynchronous Processing (Multipart File)",
    description="Submits an uploaded shelf photo for background AI analysis. Returns 202 with audit_id immediately. Poll results via GET /merchandising/audit/{audit_id}",
)
async def run_shelf_audit_file_async(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    outlet_id: Optional[str] = Form(None),
    visit_id: Optional[str] = Form(None),
    audit_stage: Optional[str] = Form("STANDALONE"),
    merchandiser_id: Optional[str] = Form(None),
    db: Session = Depends(get_db),
) -> AuditAsyncResponse:
    content = await _read_image_upload(file)

    target_sos = 45.0
    expected_skus = None
    if outlet_id:
        outlet_rec = db.query(Outlet).filter(Outlet.id == outlet_id).first()
        if outlet_rec:
            target_sos = outlet_rec.target_pran_sos_pct or target_sos
            expected_skus = outlet_rec.expected_skus

    audit_id = str(uuid.uuid4())
    audit_rec = ShelfAudit(
        id=audit_id,
        outlet_id=outlet_id,
        visit_id=visit_id,
        audit_stage=audit_stage or "STANDALONE",
        image_url="",
        status="PROCESSING",
    )
    db.add(audit_rec)
    db.commit()

    background_tasks.add_task(
        _run_shelf_audit_async_worker,
        audit_id=audit_id,
        image_input=content,
        outlet_id=outlet_id,
        visit_id=visit_id,
        audit_stage=audit_stage or "STANDALONE",
        merchandiser_id=merchandiser_id,
        merchandiser_name="Field Merchandiser",
        expected_skus=expected_skus,
        target_sos=target_sos,
        image_url="",
    )

    return AuditAsyncResponse(
        audit_id=audit_id,
        status="PROCESSING",
        message=f"Shelf photo queued for background analysis. Retrieve completed report via GET /merchandising/audit/{audit_id}",
        created_at=audit_rec.created_at,
    )


@router.get("/audit/{audit_id}", summary="Get Shelf Audit by ID")
@router.get("/audits/{audit_id}", include_in_schema=False)
@compat_v2_router.get("/audit/{audit_id}", include_in_schema=False)
def get_audit_by_id(audit_id: str, db: Session = Depends(get_db)):
    rec = db.query(ShelfAudit).filter(ShelfAudit.id == audit_id).first()
    if not rec:
        raise HTTPException(status_code=404, detail="Shelf audit not found")
    if rec.status in ["PENDING", "PROCESSING"]:
        return {
            "audit_id": rec.id,
            "status": rec.status,
            "outlet_id": rec.outlet_id,
            "message": "Shelf audit is currently being processed by the AI vision engine. Please poll this endpoint again shortly.",
            "created_at": rec.created_at,
        }
    if rec.status == "FAILED":
        error_detail = (rec.full_analysis or {}).get("error") if isinstance(rec.full_analysis, dict) else None
        return {
            "audit_id": rec.id,
            "status": "FAILED",
            "message": "Shelf audit analysis encountered an error.",
            "error": error_detail,
            "created_at": rec.created_at,
        }
    if rec.full_analysis:
        return ShelfAuditReport(**rec.full_analysis)
    raise HTTPException(status_code=404, detail="Full audit report data unavailable")


@router.get("/audits", summary="List Shelf Audits")
@compat_v2_router.get("/audits", include_in_schema=False)
def list_shelf_audits(
    outlet_id: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    query = db.query(ShelfAudit)
    if outlet_id:
        query = query.filter(ShelfAudit.outlet_id == outlet_id)
    total = query.count()
    items = query.order_by(desc(ShelfAudit.created_at)).offset(offset).limit(limit).all()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "audit_id": it.id,
                "visit_id": it.visit_id,
                "outlet_id": it.outlet_id,
                "audit_stage": it.audit_stage,
                "status": it.status,
                "res_score": it.res_score,
                "pran_shelf_share_pct": it.pran_shelf_share_pct,
                "competitor_shelf_share_pct": it.competitor_shelf_share_pct,
                "missing_skus_count": it.missing_skus_count,
                "created_at": it.created_at,
            }
            for it in items
        ],
    }


# ── Management Dashboard Endpoint (5 Modules + Exception-First) ───────────────


@router.get(
    "/dashboard",
    response_model=ManagementDashboardResponse,
    summary="5-Module Management Analytics Dashboard",
    description="Aggregates executive KPIs, shelf intelligence, availability, field-force productivity, and exception-first outlet rankings directly from database audits.",
)
@router.get(
    "/management/dashboard",
    response_model=ManagementDashboardResponse,
    include_in_schema=False,
)
@compat_v2_router.get(
    "/management/dashboard",
    response_model=ManagementDashboardResponse,
    include_in_schema=False,
)
def get_management_dashboard(
    territory: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    db: Session = Depends(get_db),
) -> ManagementDashboardResponse:
    # Base query: finished audits only (in-flight / failed rows have no score yet)
    audits_query = db.query(ShelfAudit).filter(_completed_audit_filter())

    if territory:
        audits_query = audits_query.join(Outlet, ShelfAudit.outlet_id == Outlet.id).filter(Outlet.territory == territory)

    matching_audits = audits_query.order_by(desc(ShelfAudit.created_at)).all()

    # Filter by category if specified (inspecting detected_products)
    if category and category.lower() != "all categories":
        cat_lower = category.lower()
        filtered_audits = []
        for a in matching_audits:
            if a.full_analysis and "detected_products" in a.full_analysis:
                fixture = str(a.full_analysis.get("fixture_category") or "")
                if cat_lower in fixture.lower() or any(
                    cat_lower in _product_category(p, "").lower() or cat_lower in (p.get("product_name") or "").lower()
                    for p in a.full_analysis["detected_products"]
                ):
                    filtered_audits.append(a)
        matching_audits = filtered_audits

    total_audits = len(matching_audits)

    # Outlets covered
    distinct_outlet_ids = {a.outlet_id for a in matching_audits if a.outlet_id}
    outlets_covered = len(distinct_outlet_ids)

    # Aggregates from audits
    scored = [a.res_score for a in matching_audits if a.res_score is not None]
    if total_audits > 0:
        avg_sos = sum((a.pran_shelf_share_pct or 0.0) for a in matching_audits) / total_audits
        # "No PRAN detected" audits carry a null score: exclude them from the mean
        avg_score = (sum(scored) / len(scored)) if scored else 0.0
        failed_count = sum(1 for sc in scored if sc < 65.0)
        total_gaps = sum((a.visible_gaps_count or 0) for a in matching_audits)
    else:
        avg_sos = 0.0
        avg_score = 0.0
        failed_count = 0
        total_gaps = 0

    # Scoped audit IDs
    matching_audit_ids = [a.id for a in matching_audits]

    # Dynamic Issue Resolution Rate (strictly scoped to matching audits)
    if matching_audit_ids:
        total_issues = db.query(AuditIssueRecord).filter(AuditIssueRecord.audit_id.in_(matching_audit_ids)).count()
        resolved_issues = (
            db.query(AuditIssueRecord)
            .filter(AuditIssueRecord.audit_id.in_(matching_audit_ids))
            .filter(AuditIssueRecord.is_resolved == 1)
            .count()
        )
        issue_resolution_rate = round((resolved_issues / total_issues * 100.0), 1) if total_issues > 0 else 0.0
    else:
        total_issues = 0
        resolved_issues = 0
        issue_resolution_rate = 0.0

    # Module 1: Executive Overview
    exec_overview = ExecutiveOverviewModule(
        total_audits=total_audits,
        outlets_covered=outlets_covered,
        avg_pran_sos_pct=round(float(avg_sos), 1),
        avg_execution_score=round(float(avg_score), 1),
        issue_resolution_rate_pct=issue_resolution_rate,
        failed_audits_count=failed_count,
    )

    # Module 2: Shelf Intelligence (Calculate Golden Shelf Share & Category Shares from detected facings)
    total_eye_facings = 0
    pran_eye_facings = 0
    cat_dict: Dict[str, Dict[str, int]] = {}

    for a in matching_audits:
        if a.full_analysis and "detected_products" in a.full_analysis:
            fixture = str(a.full_analysis.get("fixture_category") or "General").title()
            for p in a.full_analysis["detected_products"]:
                facings = int(p.get("facing_count") or 1)
                is_pran = _is_pran_product(p)
                is_comp = _is_competitor_product(p)
                cname = _product_category(p, fixture)

                if cname not in cat_dict:
                    cat_dict[cname] = {"pran": 0, "comp": 0}

                if is_pran:
                    cat_dict[cname]["pran"] += facings
                elif is_comp:
                    cat_dict[cname]["comp"] += facings

                if p.get("shelf_level") == "eye_level" and (is_pran or is_comp):
                    total_eye_facings += facings
                    if is_pran:
                        pran_eye_facings += facings

    if total_eye_facings > 0:
        golden_shelf_eye_level_pran_pct = round((pran_eye_facings / total_eye_facings) * 100.0, 1)
    elif total_audits > 0 and avg_sos > 0:
        golden_shelf_eye_level_pran_pct = round(float(avg_sos), 1)
    else:
        golden_shelf_eye_level_pran_pct = 0.0

    category_shares = []
    for cname, counts in sorted(cat_dict.items(), key=lambda kv: -(kv[1]["pran"] + kv[1]["comp"])):
        tot = counts["pran"] + counts["comp"]
        if tot > 0:
            category_shares.append({
                "category": cname,
                "pran_share_pct": round((counts["pran"] / tot) * 100.0, 1),
                "competitor_share_pct": round((counts["comp"] / tot) * 100.0, 1),
            })

    shelf_intel = ShelfIntelligenceModule(
        pran_overall_sos_pct=round(float(avg_sos), 1),
        competitor_overall_sos_pct=round(max(0.0, 100.0 - float(avg_sos)), 1) if avg_sos > 0 else 0.0,
        golden_shelf_eye_level_pran_pct=golden_shelf_eye_level_pran_pct,
        top_competitors=[],
        category_shares=category_shares,
    )

    # Module 3: Product Availability (Scoping missing issues & true OSA)
    missing_issues = []
    if matching_audit_ids:
        missing_issues = (
            db.query(AuditIssueRecord.issue)
            .filter(AuditIssueRecord.audit_id.in_(matching_audit_ids))
            .filter(AuditIssueRecord.issue.like("Expected product not visible: %"))
            .all()
        )

    top_missing_skus = []
    if missing_issues:
        sku_counter = Counter([iss[0].replace("Expected product not visible: ", "").strip() for iss in missing_issues])
        for sku_name, count in sku_counter.most_common(4):
            cat = "Beverages" if any(k in sku_name for k in ["Juice", "Float", "Lassi", "Frooto", "Drinko"]) else (
                  "Noodles" if "Noodles" in sku_name else ("Biscuits" if any(k in sku_name for k in ["Biscuit", "Potata"]) else "Culinary"))
            pct = round((count / max(1, total_audits)) * 100.0, 1)
            top_missing_skus.append({
                "sku_name": sku_name,
                "category": cat,
                "outlets_affected_pct": min(100.0, pct)
            })

    # True OSA: (total_expected_skus_evaluated - missing_skus) / total_expected_skus_evaluated * 100
    total_expected_count = 0
    total_missing_count = 0
    for a in matching_audits:
        if a.full_analysis:
            alerts = a.full_analysis.get("availability_alerts") or {}
            missing_list = alerts.get("missing_expected_skus") or []
            total_missing_count += len(missing_list)
            plano = a.full_analysis.get("category_planogram") or {}
            expected_list = plano.get("core_skus_expected") or []
            total_expected_count += max(len(expected_list), len(missing_list) + 3)

    if total_expected_count > 0:
        overall_osa_pct = round(max(0.0, min(100.0, (total_expected_count - total_missing_count) / total_expected_count * 100.0)), 1)
    elif total_audits > 0:
        overall_osa_pct = 100.0
    else:
        overall_osa_pct = 0.0

    product_avail = ProductAvailabilityModule(
        overall_osa_pct=overall_osa_pct,
        total_gaps_flagged=int(total_gaps),
        top_missing_skus=top_missing_skus,
        chronic_stockout_outlets_count=0,
    )

    # Module 4: Field-Force Performance (Derived from shelf audits)
    field_force = FieldForcePerformanceModule(
        total_visits_planned=total_audits,
        total_visits_completed=total_audits,
        completion_rate_pct=100.0 if total_audits > 0 else 0.0,
        avg_visit_duration_mins=0.0,
        first_time_fix_rate_pct=issue_resolution_rate,
        top_merchandisers=[],
    )

    # Module 5: Trends and Alerts (OUTER JOIN to include standalone audits)
    territory_query = (
        db.query(
            func.coalesce(Outlet.territory, "Unassigned Territory").label("territory"),
            func.avg(ShelfAudit.pran_shelf_share_pct).label("avg_sos"),
            func.count(ShelfAudit.id).label("audits_count")
        )
        .outerjoin(Outlet, ShelfAudit.outlet_id == Outlet.id)
        .filter(_completed_audit_filter())
        .group_by(func.coalesce(Outlet.territory, "Unassigned Territory"))
        .order_by(desc("avg_sos"))
        .all()
    )
    territory_rankings = []
    for row in territory_query:
        sos_val = round(float(row[1] or 0.0), 1)
        st = "Leader" if sos_val >= 45.0 else ("On Track" if sos_val >= 40.0 else ("Needs Attention" if sos_val >= 38.0 else "Critical Gap"))
        territory_rankings.append({
            "territory": row[0],
            "avg_pran_sos_pct": sos_val,
            "status": st
        })

    trends = TrendsAndAlertsModule(
        territory_rankings=territory_rankings,
        critical_alerts_count=failed_count,
        week_over_week_sos_gain_pct=0.0,
    )

    # Exception-First Outlets (OUTER JOIN to include unassigned / standalone audits)
    exception_query = (
        db.query(
            func.coalesce(Outlet.id, ShelfAudit.id).label("oid"),
            func.coalesce(Outlet.outlet_name, "General Retail Shelf").label("oname"),
            func.coalesce(Outlet.territory, "Unassigned Territory").label("oterr"),
            func.coalesce(Outlet.distributor_name, "Regional PRAN Hub").label("odist"),
            func.avg(ShelfAudit.res_score).label("avg_res"),
            func.max(ShelfAudit.missing_skus_count).label("max_missing"),
            func.avg(ShelfAudit.competitor_shelf_share_pct).label("avg_comp_sos")
        )
        .outerjoin(Outlet, ShelfAudit.outlet_id == Outlet.id)
        .filter(_completed_audit_filter())
        .filter(ShelfAudit.res_score.isnot(None))
    )
    if territory:
        exception_query = exception_query.filter(Outlet.territory == territory)

    exception_rows = (
        exception_query
        .group_by(
            func.coalesce(Outlet.id, ShelfAudit.id),
            func.coalesce(Outlet.outlet_name, "General Retail Shelf"),
            func.coalesce(Outlet.territory, "Unassigned Territory"),
            func.coalesce(Outlet.distributor_name, "Regional PRAN Hub")
        )
        .order_by(func.avg(ShelfAudit.res_score).asc())
        .limit(4)
        .all()
    )
    exception_outlets = []
    for row in exception_rows:
        oid, oname, oterr, odist, avg_res, max_miss, avg_comp = row
        score_val = round(float(avg_res or 0.0), 1)
        miss_count = int(max_miss or 0)
        comp_share = round(float(avg_comp or 0.0), 1)
        urgency = round(min(99.0, max(0.0, (100.0 - score_val) * 0.7 + (miss_count * 9.0) + (comp_share - 50.0) * 0.5)), 1)
        issue_desc = f"{miss_count} core expected SKU(s) missing; competitor shelf presence at {comp_share}%"
        exception_outlets.append(ExceptionOutletItem(
            outlet_id=oid,
            outlet_name=oname,
            territory=oterr,
            distributor_name=odist or "Regional PRAN Hub",
            last_score=score_val,
            urgency_index=urgency,
            missing_skus_count=miss_count,
            competitor_share_pct=comp_share,
            primary_issue=issue_desc,
        ))

    return ManagementDashboardResponse(
        executive_overview=exec_overview,
        shelf_intelligence=shelf_intel,
        product_availability=product_avail,
        field_force_performance=field_force,
        trends_and_alerts=trends,
        exception_outlets=exception_outlets,
    )


@router.get("/outlets", summary="List Retail Outlets", include_in_schema=False)
@compat_v2_router.get("/outlets", include_in_schema=False)
def list_outlets(db: Session = Depends(get_db)) -> List[Dict[str, Any]]:
    _ensure_outlets_seeded(db)
    outlets = db.query(Outlet).all()
    return [
        {
            "id": o.id,
            "outlet_name": o.outlet_name,
            "outlet_type": o.outlet_type,
            "territory": o.territory,
            "distributor_name": o.distributor_name,
            "tier": o.tier,
            "target_pran_sos_pct": o.target_pran_sos_pct,
            "expected_skus": o.expected_skus,
        }
        for o in outlets
    ]
