"""Legal-library administration for signed-in platform administrators.

Mounted under /platform, so these routes inherit the session cookie, the CSRF
check and the per-account rate limit. They replace the loopback-only
/local-admin tools for day-to-day ingestion.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_database
from app.core.config import get_settings
from app.core.errors import (
    LegalUploadConflictError, LegalUploadStorageError, LegalUploadValidationError,
)
from app.corpus import admin, state
from app.platform.security import DB, User, audit, require_role
from app.repositories.legal_extraction_repository import LegalExtractionRepository
from app.repositories.legal_structure_repository import LegalStructureRepository, StructureConflict
from app.services.legal_actor import platform_admin
from app.services.legal_preview import PdfProblem, render_page_preview
from app.services.legal_upload import store_legal_pdf

logger = logging.getLogger(__name__)


async def administrator(user: User):
    require_role(user, "admin")
    return user


Admin = Annotated[object, Depends(administrator)]
router = APIRouter(prefix="/admin/corpus", tags=["legal library administration"])


def _database(request: Request):
    return get_database(request)


def _wake(request: Request) -> None:
    """Let the worker pick up new work once this request has committed."""
    worker = getattr(request.app.state, "corpus_worker", None)
    if worker is not None:
        asyncio.get_running_loop().call_later(0.3, worker.wake)


def _translate(exc: Exception) -> HTTPException:
    if isinstance(exc, admin.Missing):
        return HTTPException(404, str(exc))
    if isinstance(exc, (admin.Refused, StructureConflict, LegalUploadConflictError)):
        return HTTPException(409, str(exc))
    if isinstance(exc, LegalUploadValidationError):
        return HTTPException(422, str(exc))
    if isinstance(exc, LegalUploadStorageError):
        return HTTPException(503, str(exc))
    raise exc


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ------------------------------------------------------------------ dashboard
@router.get("/overview")
async def overview(request: Request, user: Admin):
    settings = get_settings()
    worker = getattr(request.app.state, "corpus_worker", None)
    return await admin.overview(_database(request), worker={
        "mode": settings.corpus_worker, "running": worker.running if worker else None,
        "last_seen": worker.last_seen if worker else None,
        "auto_approve": settings.corpus_auto_approve,
        "max_upload_mb": settings.legal_upload_max_size_bytes // (1024 * 1024),
        "max_pages": settings.legal_upload_max_pages})


# ------------------------------------------------------------------ documents
@router.get("/documents")
async def documents(
    request: Request, user: Admin,
    status: Literal["queued", "processing", "needs_review", "failed", "ready", "published", "archived"] | None = None,
    stage: Literal["upload", "extraction", "structure", "chunks", "embeddings", "publication"] | None = None,
    category: UUID | None = None, batch: UUID | None = None,
    mode: Literal["automatic", "manual"] | None = None, published: bool | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    sort: Literal["newest", "oldest", "title", "pages"] = "newest",
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
):
    async with _database(request).session() as session:
        return await state.list_documents(
            session, limit=limit, offset=offset, sort=sort, status=status, stage=stage,
            category_id=category, batch_id=batch, mode=mode, published=published, query=(q or "").strip() or None)


@router.get("/documents/{version_id}")
async def document(version_id: UUID, request: Request, user: Admin):
    try:
        return await admin.document_detail(_database(request), version_id)
    except admin.Missing as exc:
        raise _translate(exc) from exc


@router.post("/uploads", status_code=201)
async def upload(
    request: Request, response: Response, user: Admin, db: DB,
    file: Annotated[UploadFile, File()],
    jurisdiction_id: Annotated[UUID, Form()],
    category_ids: Annotated[str, Form(max_length=2000)],
    mode: Annotated[Literal["automatic", "manual"], Form()] = "manual",
    batch_id: Annotated[UUID | None, Form()] = None,
    title: Annotated[str | None, Form(max_length=500)] = None,
    instrument_type: Annotated[Literal["act", "ordinance", "rule", "regulation", "other"] | None, Form()] = None,
):
    """Store one PDF and register it. Bulk uploads call this once per file, so one bad file fails alone."""
    settings = get_settings()
    try:
        categories = [UUID(value) for value in category_ids.split(",") if value.strip()]
    except ValueError:
        raise HTTPException(422, "Choose at least one category.") from None
    try:
        stored = await store_legal_pdf(file, upload_dir=settings.legal_upload_dir,
                                       max_size_bytes=settings.legal_upload_max_size_bytes,
                                       max_pages=settings.legal_upload_max_pages)
        result = await admin.register_upload(
            _database(request), settings, stored, actor=platform_admin(user), category_ids=categories,
            jurisdiction_id=jurisdiction_id, mode=mode, batch_id=batch_id, title=title,
            instrument_type=instrument_type)
    except (admin.Missing, admin.Refused, LegalUploadValidationError, LegalUploadConflictError,
            LegalUploadStorageError) as exc:
        raise _translate(exc) from exc
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        # The PDF is stored under its hash, so repeating the upload reuses it.
        logger.warning("corpus_registration_failed error=%s", type(exc).__name__)
        raise HTTPException(503, "Could not register the PDF. Please try again.") from None
    if result["duplicate"]:
        response.status_code = 200
    else:
        audit(db, user, "corpus_uploaded", str(result["document"]["id"]), stored.original_filename)
        _wake(request)
    return result


class MetadataIn(Model):
    title: str | None = Field(default=None, max_length=500)
    instrument_type: Literal["act", "ordinance", "rule", "regulation", "other"] | None = None
    category_ids: list[UUID] | None = Field(default=None, max_length=20)
    mode: Literal["automatic", "manual"] | None = None
    publication_date: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    source_url: str | None = Field(default=None, max_length=2000, pattern=r"^(https?://\S+)?$")
    publisher: str | None = Field(default=None, max_length=200)
    confirm: bool = False


@router.post("/documents/{version_id}/metadata")
async def update_metadata(version_id: UUID, body: MetadataIn, request: Request, user: Admin, db: DB):
    changes = body.model_dump(exclude_unset=True)
    try:
        result = await admin.update_metadata(_database(request), version_id, changes)
    except (admin.Missing, admin.Refused, LegalUploadValidationError) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_metadata_updated", str(version_id), ", ".join(sorted(changes)))
    _wake(request)
    return result


Action = Literal["approve_extraction", "rebuild_structure", "reextract", "approve_chunks", "rebuild_chunks",
                 "rebuild_embeddings", "retry", "confirm_metadata", "set_mode", "archive", "restore"]


class ActionIn(Model):
    action: Action
    mode: Literal["automatic", "manual"] | None = None


@router.post("/documents/{version_id}/action")
async def act(version_id: UUID, body: ActionIn, request: Request, user: Admin, db: DB):
    try:
        await admin.document_action(_database(request), version_id, body.action,
                                    actor=platform_admin(user), mode=body.mode)
        result = await admin.document_detail(_database(request), version_id)
    except (admin.Missing, admin.Refused, LegalUploadValidationError) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_" + body.action, str(version_id), body.mode or "")
    _wake(request)
    return result


class BulkIn(Model):
    ids: list[UUID] = Field(min_length=1, max_length=500)
    action: Action
    mode: Literal["automatic", "manual"] | None = None


@router.post("/documents/bulk")
async def bulk(body: BulkIn, request: Request, user: Admin, db: DB):
    """Apply one action to many documents. Each is independent: a refusal is reported, not fatal."""
    done, refused = 0, []
    actor = platform_admin(user)
    for version_id in dict.fromkeys(body.ids):
        try:
            await admin.document_action(_database(request), version_id, body.action, actor=actor, mode=body.mode)
            done += 1
        except (admin.Missing, admin.Refused, LegalUploadValidationError) as exc:
            refused.append({"id": version_id, "reason": str(exc)})
    audit(db, user, "corpus_bulk_" + body.action, None, f"{done} applied, {len(refused)} refused")
    _wake(request)
    return {"applied": done, "refused": refused}


# ----------------------------------------------------------------- extraction
@router.get("/extractions/{extraction_id}/pages")
async def pages(extraction_id: UUID, request: Request, user: Admin):
    result = await LegalExtractionRepository(_database(request)).pages(extraction_id)
    if result is None:
        raise HTTPException(404, "Extraction not found.")
    return result


@router.get("/extractions/{extraction_id}/pages/{page_index}")
async def page(extraction_id: UUID, page_index: int, request: Request, user: Admin):
    result = await LegalExtractionRepository(_database(request)).page_detail(extraction_id, page_index) \
        if page_index >= 1 else None
    if result is None:
        raise HTTPException(404, "Page not found.")
    return result


@router.get("/files/{file_id}/pages/{page_index}/preview")
async def preview(file_id: UUID, page_index: int, request: Request, user: Admin):
    settings = get_settings()
    source = await LegalExtractionRepository(_database(request)).get_file(file_id)
    if source is None:
        raise HTTPException(404, "File not found.")
    try:
        png = await run_in_threadpool(
            render_page_preview, settings.legal_upload_dir, object_key=source.object_key,
            sha256=source.sha256, byte_size=source.byte_size, page_index=page_index,
            dpi=settings.legal_preview_dpi)
    except PdfProblem as exc:
        missing = str(exc) in {"page_out_of_range", "source_pdf_missing"}
        raise HTTPException(404 if missing else 503, "The original page could not be shown: "
                            + str(exc).replace("_", " ") + ".") from exc
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


class PageReviewIn(Model):
    decision: Literal["mark_blank", "correct", "confirm_glyph"]
    reason: str = Field(default="", max_length=2000)
    block_ordinal: int | None = Field(default=None, ge=1)
    original: str = Field(default="", max_length=500)
    replacement: str = Field(default="", max_length=500)


@router.post("/extractions/{extraction_id}/pages/{page_index}/review")
async def review_page(extraction_id: UUID, page_index: int, body: PageReviewIn, request: Request,
                      user: Admin, db: DB):
    if body.decision != "mark_blank" and body.block_ordinal is None:
        raise HTTPException(422, "Choose the text block the correction applies to.")
    try:
        result = await admin.review_page(
            _database(request), extraction_id, page_index, actor=platform_admin(user),
            decision=body.decision, reason=body.reason, block_ordinal=body.block_ordinal,
            original=body.original, replacement=body.replacement)
    except (admin.Missing, admin.Refused, LegalUploadValidationError) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_page_" + body.decision, None, f"extraction {extraction_id} page {page_index}")
    return result


@router.post("/files/{file_id}/corrections/discard")
async def discard_corrections(file_id: UUID, request: Request, user: Admin):
    try:
        await admin.discard_corrections(_database(request), file_id)
    except admin.Missing as exc:
        raise _translate(exc) from exc
    return {"ok": True}


# ------------------------------------------------------------------ structure
@router.get("/revisions/{revision_id}")
async def revision(revision_id: UUID, request: Request, user: Admin):
    """The parsed provisions. The audit is a separate, slower read: see ``revision_check``."""
    summary = await LegalStructureRepository(_database(request)).overview(revision_id)
    if summary is None:
        raise HTTPException(404, "Revision not found.")
    return summary


@router.get("/revisions/{revision_id}/check")
async def revision_check(revision_id: UUID, request: Request, user: Admin):
    """Audit findings and whether the revision may be approved."""
    result = await LegalStructureRepository(_database(request)).approval_check(revision_id)
    if result is None:
        raise HTTPException(404, "Revision not found.")
    return result


@router.get("/revisions/{revision_id}/provisions/{provision_id}")
async def provision(revision_id: UUID, provision_id: UUID, request: Request, user: Admin):
    result = await LegalStructureRepository(_database(request)).provision_detail(revision_id, provision_id)
    if result is None:
        raise HTTPException(404, "Provision not found.")
    return result


class ApproveIn(Model):
    expected_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=10, max_length=2000)
    acknowledge_findings: bool = False


@router.post("/revisions/{revision_id}/approve")
async def approve(revision_id: UUID, body: ApproveIn, request: Request, user: Admin, db: DB):
    try:
        result = await LegalStructureRepository(_database(request)).approve(
            revision_id, expected_content_sha256=body.expected_content_sha256, reason=body.reason,
            acknowledge_findings=body.acknowledge_findings, actor=platform_admin(user))
    except StructureConflict as exc:
        raise _translate(exc) from exc
    if result is None:
        raise HTTPException(404, "Revision not found.")
    audit(db, user, "corpus_structure_approved", None, f"revision {revision_id}")
    _wake(request)
    return result


class ReasonIn(Model):
    reason: str = Field(min_length=10, max_length=2000)


@router.post("/revisions/{revision_id}/reject")
async def reject(revision_id: UUID, body: ReasonIn, request: Request, user: Admin, db: DB):
    try:
        await admin.reject_revision(_database(request), revision_id, actor=platform_admin(user), reason=body.reason)
    except (admin.Missing, admin.Refused) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_structure_rejected", None, f"revision {revision_id}")
    return {"ok": True}


# --------------------------------------------------------------------- chunks
@router.get("/documents/{version_id}/chunks")
async def chunks(version_id: UUID, request: Request, user: Admin,
                 q: Annotated[str | None, Query(max_length=200)] = None,
                 limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0)):
    try:
        return await admin.list_chunks(_database(request), version_id, limit=limit, offset=offset,
                                       query=(q or "").strip() or None)
    except admin.Missing as exc:
        raise _translate(exc) from exc


# ----------------------------------------------------------------- categories
class CategoryIn(Model):
    name: str = Field(min_length=2, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    parent_id: UUID | None = None


@router.get("/categories")
async def categories(request: Request, user: Admin):
    async with _database(request).session() as session:
        return {"categories": await admin.list_categories(session),
                "jurisdictions": await admin.list_jurisdictions(session)}


@router.post("/categories", status_code=201)
async def create_category(body: CategoryIn, request: Request, user: Admin, db: DB):
    return await _save_category(body, request, user, db, None)


@router.post("/categories/{category_id}")
async def update_category(category_id: UUID, body: CategoryIn, request: Request, user: Admin, db: DB):
    return await _save_category(body, request, user, db, category_id)


async def _save_category(body, request, user, db, category_id):
    try:
        async with _database(request).session() as session, session.begin():
            result = await admin.save_category(session, name=body.name, description=body.description,
                                               parent_id=body.parent_id, category_id=category_id)
    except (admin.Missing, admin.Refused, LegalUploadValidationError) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_category_saved", str(result["id"]), result["name"])
    return result


@router.post("/categories/{category_id}/delete")
async def delete_category(category_id: UUID, request: Request, user: Admin, db: DB):
    try:
        async with _database(request).session() as session, session.begin():
            await admin.delete_category(session, category_id)
    except (admin.Missing, admin.Refused) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_category_deleted", str(category_id))
    return {"ok": True}


class JurisdictionIn(Model):
    code: str = Field(min_length=2, max_length=50)
    name: str = Field(min_length=2, max_length=200)


@router.post("/jurisdictions", status_code=201)
async def create_jurisdiction(body: JurisdictionIn, request: Request, user: Admin, db: DB):
    try:
        async with _database(request).session() as session, session.begin():
            result = await admin.create_jurisdiction(session, code=body.code, name=body.name)
    except (admin.Refused, LegalUploadValidationError) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_jurisdiction_created", str(result["id"]), result["code"])
    return result


# --------------------------------------------------------------- publications
@router.get("/publications")
async def publications(request: Request, user: Admin):
    return await admin.publication_overview(_database(request))


class PublishIn(Model):
    add: list[UUID] = Field(default_factory=list, max_length=2000)
    remove: list[UUID] = Field(default_factory=list, max_length=2000)
    name: str | None = Field(default=None, max_length=160)
    notes: str | None = Field(default=None, max_length=4000)


@router.post("/publications", status_code=202)
async def publish(body: PublishIn, request: Request, user: Admin, db: DB):
    if not body.add and not body.remove:
        raise HTTPException(422, "Select at least one law to publish or unpublish.")
    try:
        job = await admin.request_publication(_database(request), add=body.add, remove=body.remove,
                                              name=body.name, notes=body.notes, requested_by=user.name)
    except (admin.Missing, admin.Refused) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_publication_requested", None,
          f"{job['name']}: +{len(job['added'])} -{len(job['removed'])}")
    for version_id in (*body.add, *body.remove):
        audit(db, user, "corpus_publish" if version_id in body.add else "corpus_unpublish",
              str(version_id), job["name"])
    _wake(request)
    return job


@router.post("/publications/{publication_id}/activate", status_code=202)
async def activate(publication_id: UUID, request: Request, user: Admin, db: DB):
    try:
        job = await admin.request_activation(_database(request), publication_id)
    except (admin.Missing, admin.Refused) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_publication_rollback_requested", str(publication_id), job["name"] or "")
    _wake(request)
    return job


# ----------------------------------------------------------------------- jobs
@router.get("/jobs")
async def jobs_log(request: Request, user: Admin,
                   status: Literal["queued", "running", "completed", "failed", "cancelled"] | None = None,
                   task_type: Literal["extract", "structure", "chunk", "embed", "publish"] | None = None,
                   limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    async with _database(request).session() as session:
        rows = await admin.list_jobs(session, status=status, task_type=task_type, limit=limit, offset=offset)
    return {"jobs": rows, "has_more": len(rows) == limit}


@router.post("/jobs/{job_id}/retry", status_code=202)
async def retry_job(job_id: UUID, request: Request, user: Admin, db: DB):
    try:
        await admin.retry_job(_database(request), job_id)
    except (admin.Missing, admin.Refused) as exc:
        raise _translate(exc) from exc
    audit(db, user, "corpus_job_retried", None, f"job {job_id}")
    _wake(request)
    return {"queued": True}
