"""Administrator operations on the legal library.

Each function is one decision or one read for the admin portal. They call the
existing stage repositories; none of them re-implements a stage.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import Settings
from app.core.errors import LegalUploadValidationError
from app.corpus import jobs, metadata, state
from app.db.legal_corpus_models import (
    Category, ChunkSet, CorpusRevision, FileBlock, FileExtraction, FilePage, InstrumentCategory,
    Jurisdiction, LegalChunk, LegalFile, LegalFileAssignment, LegalInstrument, LegalVersion,
    ProcessingJob, ReviewEvent,
)
from app.db.publication_models import CorpusPublication, PublicationItem
from app.db.session import Database
from app.embeddings.models import LegalChunkEmbedding
from app.embeddings.profiles import ACTIVE_PROFILE
from app.repositories.legal_chunk_repository import LegalChunkRepository
from app.repositories.legal_extraction_repository import LegalExtractionRepository
from app.repositories.legal_ingestion_repository import LegalIngestionRepository, LegalRegistration
from app.repositories.legal_structure_repository import LegalStructureRepository, StructureConflict
from app.services.legal_actor import Actor, ensure_actor
from app.services.legal_extraction import ExtractedBlock, ExtractedPage, apply_reviewed_edits
from app.services.legal_upload import StoredLegalPdf

INSTRUMENT_TYPES = ("act", "ordinance", "rule", "regulation", "other")
MODES = ("automatic", "manual")


class Refused(Exception):
    """The request is understood but not allowed in the document's current state."""


class Missing(Exception):
    pass


# ------------------------------------------------------------------ categories
async def list_categories(session) -> list[dict]:
    rows = (await session.execute(
        select(Category, func.count(InstrumentCategory.instrument_id))
        .outerjoin(InstrumentCategory, InstrumentCategory.category_id == Category.id)
        .group_by(Category.id).order_by(Category.name))).all()
    return [{"id": c.id, "slug": c.slug, "name": c.name, "description": c.description,
             "parent_id": c.parent_id, "law_count": count} for c, count in rows]


async def save_category(session, *, name: str, description: str | None, parent_id: UUID | None,
                        category_id: UUID | None = None) -> dict:
    name = " ".join(name.split())
    if not 2 <= len(name) <= 200:
        raise LegalUploadValidationError("A category name needs 2 to 200 characters.")
    if parent_id is not None:
        if parent_id == category_id:
            raise LegalUploadValidationError("A category cannot be its own parent.")
        parent = await session.get(Category, parent_id)
        if parent is None:
            raise Missing("Parent category not found.")
        if parent.parent_id is not None:
            raise LegalUploadValidationError("Categories nest one level deep; choose a top-level parent.")
    duplicate = await session.scalar(select(Category.id).where(
        func.lower(Category.name) == name.lower(), Category.id != (category_id or uuid4())))
    if duplicate:
        raise Refused("A category with this name already exists.")
    if category_id is None:
        slug = metadata.slugify(name, 100)
        if await session.scalar(select(Category.id).where(Category.slug == slug)):
            slug = f"{slug[:91]}-{uuid4().hex[:8]}"
        row = Category(id=uuid4(), slug=slug, name=name, description=description or None, parent_id=parent_id)
        session.add(row)
    else:
        row = await session.get(Category, category_id)
        if row is None:
            raise Missing("Category not found.")
        if parent_id is not None and await session.scalar(
                select(Category.id).where(Category.parent_id == category_id).limit(1)):
            raise LegalUploadValidationError("A category that has sub-categories cannot become one itself.")
        # The slug is the stable identifier; only the label and placement change.
        row.name, row.description, row.parent_id = name, description or None, parent_id
    await session.flush()
    return {"id": row.id, "slug": row.slug, "name": row.name, "description": row.description,
            "parent_id": row.parent_id}


async def delete_category(session, category_id: UUID) -> None:
    row = await session.get(Category, category_id)
    if row is None:
        raise Missing("Category not found.")
    if await session.scalar(select(func.count()).select_from(InstrumentCategory).where(
            InstrumentCategory.category_id == category_id)):
        raise Refused("Move this category's laws to another category before deleting it.")
    if await session.scalar(select(Category.id).where(Category.parent_id == category_id).limit(1)):
        raise Refused("Delete or move its sub-categories first.")
    await session.delete(row)


async def list_jurisdictions(session) -> list[dict]:
    rows = (await session.scalars(select(Jurisdiction).order_by(Jurisdiction.name))).all()
    return [{"id": j.id, "code": j.code, "name": j.name} for j in rows]


async def create_jurisdiction(session, *, code: str, name: str) -> dict:
    code, name = code.strip().upper(), " ".join(name.split())
    if not code or not all(part.isalnum() for part in code.split("-")) or len(code) > 50:
        raise LegalUploadValidationError("A jurisdiction code uses letters, numbers and hyphens, such as PK-PB.")
    if not 2 <= len(name) <= 200:
        raise LegalUploadValidationError("A jurisdiction name needs 2 to 200 characters.")
    if await session.scalar(select(Jurisdiction.id).where(Jurisdiction.code == code)):
        raise Refused("This jurisdiction code is already in use.")
    row = Jurisdiction(id=uuid4(), code=code, name=name)
    session.add(row)
    await session.flush()
    return {"id": row.id, "code": row.code, "name": row.name}


# ---------------------------------------------------------------------- upload
async def register_upload(database: Database, settings: Settings, stored: StoredLegalPdf, *,
                          actor: Actor, category_ids: list[UUID], jurisdiction_id: UUID, mode: str,
                          batch_id: UUID | None, title: str | None = None,
                          instrument_type: str | None = None) -> dict:
    """Register one stored PDF as a document and queue its extraction.

    The same bytes are never registered twice: a repeated upload returns the
    document that already owns them.
    """
    async with database.session() as session:
        owner = (await session.execute(
            select(LegalFileAssignment.legal_version_id)
            .join(LegalFile, LegalFile.id == LegalFileAssignment.file_id)
            .where(LegalFile.sha256 == stored.sha256)
            .order_by(LegalFileAssignment.created_at).limit(1))).scalar_one_or_none()
        if owner is not None:
            return {"duplicate": True, "existing_law": True, "title_source": None,
                    "document": await state.get_document(session, owner)}
        jurisdiction = await session.get(Jurisdiction, jurisdiction_id)
        categories = (await session.scalars(select(Category).where(Category.id.in_(category_ids)))).all()
        if jurisdiction is None or len(categories) != len(set(category_ids)) or not categories:
            raise LegalUploadValidationError("Choose a jurisdiction and at least one existing category.")
        suggestion = await asyncio.to_thread(
            metadata.suggest, Path(settings.legal_upload_dir).resolve() / stored.object_key,
            stored.original_filename)
        chosen_title = " ".join((title or "").split()) or suggestion.title
        chosen_type = instrument_type or suggestion.instrument_type
        key = metadata.citation_key(chosen_title)
        existing = (await session.execute(select(LegalInstrument).where(
            LegalInstrument.jurisdiction_id == jurisdiction.id,
            LegalInstrument.citation_key == key))).scalar_one_or_none()
        same_law = existing is not None and (
            " ".join(existing.canonical_title.split()).casefold() == chosen_title.casefold())
        if same_law:
            # Another edition of a law that is already in the library.
            chosen_type, chosen_title = existing.instrument_type, existing.canonical_title
        elif existing is not None:
            key = f"{key[:147]}-{stored.sha256[:12]}"
        primary = sorted(categories, key=lambda c: category_ids.index(c.id))[0]
        registration = LegalRegistration(
            jurisdiction_code=jurisdiction.code, jurisdiction_name=jurisdiction.name,
            category_slug=primary.slug, category_name=primary.name,
            instrument_type=chosen_type, canonical_title=chosen_title[:500], citation_key=key,
            edition_key=f"local-source-{stored.sha256[:12]}")
    async with database.session() as session:
        record = await LegalIngestionRepository(session).register_upload(registration, stored)
    async with database.session() as session, session.begin():
        actor_id = await ensure_actor(session, actor)
        await session.execute(update(LegalVersion).where(LegalVersion.id == record.legal_version_id).values(
            pipeline_mode=mode, ingest_batch_id=batch_id,
            metadata_confirmed=bool(title) or suggestion.confident))
        await session.execute(update(LegalFile).where(
            LegalFile.id == record.file_id, LegalFile.uploaded_by.is_(None)).values(uploaded_by=actor_id))
        await session.execute(update(LegalFileAssignment).where(
            LegalFileAssignment.file_id == record.file_id,
            LegalFileAssignment.legal_version_id == record.legal_version_id).values(assigned_by=actor_id))
        for category in categories:
            await session.execute(insert(InstrumentCategory).values(
                instrument_id=record.instrument_id, category_id=category.id).on_conflict_do_nothing())
        document = await state.get_document(session, record.legal_version_id)
    return {"duplicate": False, "existing_law": same_law,
            "title_source": "administrator" if title else suggestion.source, "document": document}


# ------------------------------------------------------------------- documents
async def _document(session, version_id: UUID) -> dict:
    document = await state.get_document(session, version_id)
    if document is None:
        raise Missing("Document not found.")
    return document


# Chunk failures caused by the stored structure itself. Running the chunk job again
# reads the same structure and fails the same way; only a new revision helps.
_STRUCTURE_FAULTS = ("has no Section/Rule/Schedule root", "No source spans for operative provision")


def needs_new_structure(error: str | None) -> bool:
    return any(fault in (error or "") for fault in _STRUCTURE_FAULTS)


def allowed_actions(document: dict) -> list[str]:
    """What an administrator may do next, so the portal offers only valid buttons."""
    stage, status = document["stage"], document["status"]
    if status == "archived":
        return ["restore"]
    actions = ["edit"]
    busy = status in {"queued", "processing"}
    if stage == "extraction":
        if status == "failed":
            actions.append("retry")
        if status == "needs_review":
            actions += ["approve_extraction", "reextract"]
    elif stage == "structure":
        if status == "failed":
            actions.append("retry")
        if status == "needs_review":
            actions += ["approve_structure", "reject_structure", "rebuild_structure", "reextract"]
    elif stage == "chunks":
        if status == "failed":
            # When the structure itself cannot be chunked, a retry repeats the failure:
            # the remedy is a new revision.
            actions += ["retry", "rebuild_structure", "reextract"]
        if status == "needs_review":
            if not document["metadata_confirmed"]:
                actions.append("confirm_metadata")
            if document["chunk_set_id"]:
                actions += ["approve_chunks", "rebuild_chunks"]
            actions.append("rebuild_structure")
    elif stage == "embeddings":
        if status == "failed":
            actions.append("retry")
        if not busy:
            actions.append("rebuild_chunks")
    elif stage == "publication":
        if status == "ready":
            actions += ["publish", "rebuild_embeddings", "rebuild_chunks", "rebuild_structure", "reextract"]
        if status == "published":
            actions += ["unpublish", "rebuild_structure", "reextract"]
    if document["published"] and status != "published" and "unpublish" not in actions:
        actions.append("unpublish")
    if not document["published"]:
        actions.append("archive")
    return actions


async def document_detail(database: Database, version_id: UUID) -> dict:
    async with database.session() as session:
        document = await _document(session, version_id)
        files = (await session.execute(text("""
            SELECT f.id AS file_id, f.original_filename AS filename, f.page_count, f.byte_size, f.sha256,
                   f.source_url, f.publisher, f.created_at, a.assignment_role AS role,
                   j.id AS job_id, j.status AS job_status, j.progress_done, j.progress_total,
                   j.error_message, j.payload -> 'review_manifest' -> 'pages' AS pending_corrections,
                   e.id AS extraction_id, e.completed_at AS extracted_at, e.engine_name, e.engine_version,
                   u.display_name AS uploaded_by,
                   (SELECT jsonb_object_agg(outcome, n) FROM (
                        SELECT p.outcome, count(*) AS n FROM file_pages p
                        WHERE p.extraction_id = e.id GROUP BY p.outcome) o) AS outcomes,
                   (SELECT jsonb_object_agg(extraction_method, n) FROM (
                        SELECT p.extraction_method, count(*) AS n FROM file_pages p
                        WHERE p.extraction_id = e.id GROUP BY p.extraction_method) m) AS methods,
                   (SELECT count(*) FROM file_extractions x WHERE x.file_id = f.id) AS extraction_attempts
            FROM legal_file_assignments a
            JOIN legal_files f ON f.id = a.file_id
            LEFT JOIN app_users u ON u.id = f.uploaded_by
            LEFT JOIN processing_jobs j ON j.target_file_id = f.id AND j.task_type = 'extract'
            LEFT JOIN LATERAL (
                SELECT * FROM file_extractions x WHERE x.file_id = f.id AND x.processing_status = 'completed'
                ORDER BY x.created_at DESC, x.id DESC LIMIT 1) e ON true
            WHERE a.legal_version_id = :id ORDER BY a.created_at, f.id"""), {"id": version_id})).mappings().all()
        revisions = (await session.execute(text("""
            SELECT r.id, r.revision_number, r.review_state, r.parser_version, r.created_at, r.approved_at,
                   u.display_name AS approved_by, j.status AS job_status, j.error_message,
                   (r.parser_report -> 'coverage' ->> 'provisions')::int AS provision_count,
                   jsonb_array_length(coalesce(r.parser_report -> 'warnings', '[]'::jsonb)) AS parser_warnings
            FROM corpus_revisions r
            LEFT JOIN app_users u ON u.id = r.approved_by
            LEFT JOIN processing_jobs j ON j.target_revision_id = r.id AND j.task_type = 'structure'
            WHERE r.legal_version_id = :id ORDER BY r.revision_number DESC LIMIT 20"""),
            {"id": version_id})).mappings().all()
        history = await _history(session, version_id)
    return {**document, "actions": allowed_actions(document), "files": [dict(row) for row in files],
            "revisions": [dict(row) for row in revisions], "history": history,
            "embedding_profile": {"name": ACTIVE_PROFILE.name, "model": ACTIVE_PROFILE.model_id,
                                  "dimension": ACTIVE_PROFILE.dimension}}


async def _history(session, version_id: UUID, limit: int = 80) -> list[dict]:
    """Every attempt and decision for one document, newest first."""
    rows = (await session.execute(text("""
        WITH doc_jobs AS (
            SELECT j.* FROM processing_jobs j
            WHERE j.target_file_id IN (SELECT file_id FROM legal_file_assignments WHERE legal_version_id = :id)
               OR j.target_revision_id IN (SELECT id FROM corpus_revisions WHERE legal_version_id = :id)
        )
        SELECT * FROM (
            SELECT a.started_at AS at, 'job' AS kind, j.task_type AS stage, a.status,
                   a.attempt_number AS attempt, a.error_message AS detail, a.completed_at,
                   NULL::text AS actor
            FROM job_attempts a JOIN doc_jobs j ON j.id = a.job_id
            UNION ALL
            SELECT e.created_at, 'review', CASE WHEN e.corpus_revision_id IS NOT NULL THEN 'structure'
                   ELSE 'extraction' END, e.decision, NULL, e.reason, NULL, u.display_name
            FROM review_events e JOIN app_users u ON u.id = e.actor_id
            WHERE e.corpus_revision_id IN (SELECT id FROM corpus_revisions WHERE legal_version_id = :id)
               OR e.file_extraction_id IN (
                    SELECT x.id FROM file_extractions x
                    JOIN legal_file_assignments fa ON fa.file_id = x.file_id WHERE fa.legal_version_id = :id)
            UNION ALL
            SELECT p.created_at, 'admin', 'library', p.action, NULL, p.detail, NULL, acc.name
            FROM platform_audit p LEFT JOIN platform_accounts acc ON acc.id = p.actor_id
            WHERE p.resource_id = :id AND p.action LIKE 'corpus\\_%'
        ) events ORDER BY at DESC LIMIT :limit"""), {"id": version_id, "limit": limit})).mappings().all()
    return [dict(row) for row in rows]


async def update_metadata(database: Database, version_id: UUID, changes: dict) -> dict:
    """Edit a document's descriptive fields. A title change rebuilds what quotes the title."""
    restart_structure = False
    async with database.session() as session, session.begin():
        version = (await session.execute(select(LegalVersion).where(
            LegalVersion.id == version_id).with_for_update())).scalar_one_or_none()
        if version is None:
            raise Missing("Document not found.")
        instrument = (await session.execute(select(LegalInstrument).where(
            LegalInstrument.id == version.instrument_id).with_for_update())).scalar_one()
        if changes.get("instrument_type"):
            instrument.instrument_type = changes["instrument_type"]
        title = " ".join((changes.get("title") or "").split())
        if title and title != instrument.canonical_title:
            if not 3 <= len(title) <= 500:
                raise LegalUploadValidationError("A title needs 3 to 500 characters.")
            published = (await session.execute(
                select(CorpusPublication.status).join(PublicationItem,
                    PublicationItem.publication_id == CorpusPublication.id)
                .where(PublicationItem.instrument_id == instrument.id))).scalars().all()
            if "active" in published:
                raise Refused("This law is published and its title is part of the published text. "
                              "Unpublish it first, then correct the title.")
            # The title opens every chunk, so chunks built with the old one are replaced.
            unpublished = select(ChunkSet.id).join(CorpusRevision, CorpusRevision.id == ChunkSet.revision_id) \
                .join(LegalVersion, LegalVersion.id == CorpusRevision.legal_version_id) \
                .where(LegalVersion.instrument_id == instrument.id,
                       ChunkSet.id.not_in(select(PublicationItem.chunk_set_id)))
            await session.execute(delete(ChunkSet).where(ChunkSet.id.in_(unpublished)))
            restart_structure = bool(published)
            instrument.canonical_title = title
        if title or changes.get("confirm"):
            version.metadata_confirmed = True
        for field in ("publication_date", "effective_from", "effective_to"):
            if field in changes:
                setattr(version, field, changes[field])
        if version.effective_from and version.effective_to and version.effective_to <= version.effective_from:
            raise LegalUploadValidationError("The effective-to date must be later than the effective-from date.")
        if changes.get("mode"):
            version.pipeline_mode = changes["mode"]
        if "category_ids" in changes:
            wanted = set(changes["category_ids"])
            found = set((await session.scalars(select(Category.id).where(Category.id.in_(wanted)))).all())
            if not wanted or found != wanted:
                raise LegalUploadValidationError("Choose at least one existing category.")
            await session.execute(delete(InstrumentCategory).where(
                InstrumentCategory.instrument_id == instrument.id,
                InstrumentCategory.category_id.not_in(wanted)))
            for category_id in wanted:
                await session.execute(insert(InstrumentCategory).values(
                    instrument_id=instrument.id, category_id=category_id).on_conflict_do_nothing())
        if "source_url" in changes or "publisher" in changes:
            values = {k: (changes[k] or None) for k in ("source_url", "publisher") if k in changes}
            await session.execute(update(LegalFile).where(LegalFile.id.in_(
                select(LegalFileAssignment.file_id).where(
                    LegalFileAssignment.legal_version_id == version_id))).values(**values))
    if restart_structure:
        try:
            await LegalStructureRepository(database).create_revision(version_id, None)
        except StructureConflict:
            pass
    return await document_detail(database, version_id)


async def _chunk_set_published(session, chunk_set_id: UUID, *, active_only: bool = False) -> bool:
    query = select(PublicationItem.chunk_set_id).where(PublicationItem.chunk_set_id == chunk_set_id)
    if active_only:
        query = query.join(CorpusPublication, CorpusPublication.id == PublicationItem.publication_id) \
            .where(CorpusPublication.status == "active")
    return await session.scalar(query.limit(1)) is not None


async def document_action(database: Database, version_id: UUID, action: str, *, actor: Actor,
                          mode: str | None = None) -> None:
    """One lifecycle decision. Raises ``Refused`` when the document is not in a state for it."""
    async with database.session() as session:
        document = await _document(session, version_id)
    structure = LegalStructureRepository(database)
    if action == "set_mode":
        if mode not in MODES:
            raise LegalUploadValidationError("Choose automatic or manual processing.")
        async with database.session() as session, session.begin():
            await session.execute(update(LegalVersion).where(LegalVersion.id == version_id).values(pipeline_mode=mode))
        return
    if action in {"archive", "restore"}:
        if action == "archive" and document["published"]:
            raise Refused("Unpublish this law before archiving it.")
        async with database.session() as session, session.begin():
            await session.execute(update(LegalVersion).where(LegalVersion.id == version_id).values(
                archived_at=datetime.now(UTC) if action == "archive" else None))
        return
    if action not in allowed_actions(document) and action != "retry":
        raise Refused("This action is not available at the document's current stage. Refresh and try again.")
    if action == "confirm_metadata":
        async with database.session() as session, session.begin():
            await session.execute(update(LegalVersion).where(LegalVersion.id == version_id).values(
                metadata_confirmed=True))
    elif action in {"approve_extraction", "rebuild_structure"}:
        if document["ext_queued"] or document["ext_running"] or document["ext_failed"]:
            raise Refused("Wait until every page of this document has been extracted.")
        if document["structure_job_status"] in {"queued", "running"} and not document["revision_stale"]:
            raise Refused("The structure of this document is already being built.")
        try:
            await structure.create_revision(version_id, None)
        except StructureConflict as exc:
            raise Refused(str(exc)) from exc
    elif action == "reextract":
        await _requeue_extraction(database, version_id, only_failed=False)
    elif action == "approve_chunks":
        async with database.session() as session, session.begin():
            await jobs.enqueue(session, "embed", state.embed_job_key(document["chunk_set_id"]),
                               revision_id=document["revision_id"], total=document["chunk_count"], restart=True)
    elif action == "rebuild_chunks":
        async with database.session() as session, session.begin():
            if document["chunk_set_id"]:
                if await _chunk_set_published(session, document["chunk_set_id"]):
                    raise Refused("These chunks belong to a publication and cannot change. "
                                  "Rebuild the structure to create a new revision instead.")
                await session.execute(delete(ChunkSet).where(ChunkSet.id == document["chunk_set_id"]))
            await jobs.enqueue(session, "chunk", state.chunk_job_key(document["revision_id"]),
                               revision_id=document["revision_id"], restart=True)
    elif action == "rebuild_embeddings":
        async with database.session() as session, session.begin():
            if await _chunk_set_published(session, document["chunk_set_id"], active_only=True):
                raise Refused("These vectors are being served. Publish a new revision instead.")
            await session.execute(delete(LegalChunkEmbedding).where(LegalChunkEmbedding.chunk_id.in_(
                select(LegalChunk.id).where(LegalChunk.chunk_set_id == document["chunk_set_id"]))))
            await jobs.enqueue(session, "embed", state.embed_job_key(document["chunk_set_id"]),
                               revision_id=document["revision_id"], total=document["chunk_count"], restart=True)
    elif action == "retry":
        await _retry(database, document, structure)
    else:
        raise Refused("Unknown action.")


async def _requeue_extraction(database: Database, version_id: UUID, *, only_failed: bool) -> int:
    extraction = LegalExtractionRepository(database)
    async with database.session() as session:
        rows = (await session.execute(
            select(ProcessingJob.id, ProcessingJob.status)
            .join(LegalFileAssignment, LegalFileAssignment.file_id == ProcessingJob.target_file_id)
            .where(LegalFileAssignment.legal_version_id == version_id,
                   ProcessingJob.task_type == "extract"))).all()
    if any(status in {"queued", "running"} for _, status in rows):
        raise Refused("This document is already being extracted.")
    count = 0
    for job_id, status in rows:
        if only_failed and status != "failed":
            continue
        count += await extraction.requeue(job_id)
    if not count:
        raise Refused("There is no finished extraction to run again.")
    return count


async def _retry(database: Database, document: dict, structure: LegalStructureRepository) -> None:
    if document["status"] != "failed":
        raise Refused("Only a failed stage can be retried.")
    stage = document["stage"]
    if stage == "extraction":
        await _requeue_extraction(database, document["id"], only_failed=True)
    elif stage == "structure":
        if not await structure.retry(document["revision_id"]):
            try:
                await structure.create_revision(document["id"], None)
            except StructureConflict as exc:
                raise Refused(str(exc)) from exc
    elif stage == "chunks" and needs_new_structure(document.get("chunk_error")):
        # Retry re-reads the law with the current parser instead of repeating the failure.
        try:
            await structure.create_revision(document["id"], None)
        except StructureConflict as exc:
            raise Refused(str(exc)) from exc
    elif stage in {"chunks", "embeddings"}:
        job_id = document["chunk_job_id"] if stage == "chunks" else document["embed_job_id"]
        async with database.session() as session, session.begin():
            job = (await session.execute(select(ProcessingJob).where(
                ProcessingJob.id == job_id).with_for_update())).scalar_one()
            await jobs.requeue(session, job)
    else:
        raise Refused("This stage has nothing to retry.")


# ------------------------------------------------------------------ page review
async def review_page(database: Database, extraction_id: UUID, page_index: int, *, actor: Actor,
                      decision: str, reason: str = "", block_ordinal: int | None = None,
                      original: str = "", replacement: str = "") -> dict:
    """Record a page decision, or save a reviewed correction for the next extraction run.

    Saved text is never edited in place. A correction is stored with the
    extraction job and applied by the extractor, exactly like a command-line
    review manifest, so the raw text and every earlier attempt are kept.
    """
    extraction = LegalExtractionRepository(database)
    if decision == "mark_blank":
        try:
            if not await extraction.mark_blank(extraction_id, page_index, reason, actor=actor):
                raise Missing("Page not found.")
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        return {"recorded": True, "pending": False}
    async with database.session() as session, session.begin():
        row = (await session.execute(
            select(FilePage, FileExtraction, LegalFile)
            .join(FileExtraction, FileExtraction.id == FilePage.extraction_id)
            .join(LegalFile, LegalFile.id == FileExtraction.file_id)
            .where(FilePage.extraction_id == extraction_id, FilePage.page_index == page_index))).one_or_none()
        if row is None:
            raise Missing("Page not found.")
        page, _, source = row
        blocks = (await session.scalars(select(FileBlock).where(FileBlock.page_id == page.id)
                                        .order_by(FileBlock.block_ordinal))).all()
        if decision == "correct":
            edit = {"text_replacements": [{"block_ordinal": block_ordinal, "original": original,
                                           "replacement": replacement}]}
        elif decision == "confirm_glyph":
            edit = {"confirm_numbering_glyph_blocks": [block_ordinal]}
        else:
            raise LegalUploadValidationError("Unknown page decision.")
        saved = ExtractedPage(
            page_index=page.page_index, width_pt=None, height_pt=None, rotation_deg=page.rotation_deg,
            raw_text=page.raw_text, normalized_text=page.normalized_text,
            extraction_method=page.extraction_method, outcome=page.outcome, warnings=list(page.warnings or []),
            blocks=[ExtractedBlock(b.block_ordinal, b.block_kind, b.raw_text, b.normalized_text,
                                   b.page_char_start, b.page_char_end, b.bbox or {}, list(b.warnings or []))
                    for b in blocks],
            table_regions=list(page.table_regions or []))
        try:
            # Checked against the saved page now, so a bad correction is refused
            # here instead of failing the whole extraction run later.
            apply_reviewed_edits(saved, edit, reviewer=actor.display_name)
        except (ValueError, KeyError, TypeError) as exc:
            raise Refused(str(exc) or "The correction does not match the saved page.") from exc
        job = (await session.execute(select(ProcessingJob).where(
            ProcessingJob.task_type == "extract", ProcessingJob.target_file_id == source.id,
        ).with_for_update())).scalar_one()
        manifest = dict((job.payload or {}).get("review_manifest") or {})
        pages = {key: dict(value) for key, value in (manifest.get("pages") or {}).items()}
        entry = pages.setdefault(str(page_index), {})
        for key, values in edit.items():
            merged = list(entry.get(key, []))
            merged += [value for value in values if value not in merged]
            entry[key] = merged
        job.payload = {**(job.payload or {}), "review_manifest": {
            "source_sha256": source.sha256, "reviewer": actor.display_name, "pages": pages}}
    return {"recorded": True, "pending": True}


async def discard_corrections(database: Database, file_id: UUID) -> None:
    async with database.session() as session, session.begin():
        job = (await session.execute(select(ProcessingJob).where(
            ProcessingJob.task_type == "extract", ProcessingJob.target_file_id == file_id,
        ).with_for_update())).scalar_one_or_none()
        if job is None:
            raise Missing("File not found.")
        job.payload = {k: v for k, v in (job.payload or {}).items() if k != "review_manifest"}


async def reject_revision(database: Database, revision_id: UUID, *, actor: Actor, reason: str) -> None:
    async with database.session() as session, session.begin():
        revision = (await session.execute(select(CorpusRevision).where(
            CorpusRevision.id == revision_id).with_for_update())).scalar_one_or_none()
        if revision is None:
            raise Missing("Revision not found.")
        if revision.review_state not in {"draft", "needs_review"}:
            raise Refused("Only a draft revision can be rejected.")
        revision.review_state = "rejected"
        session.add(ReviewEvent(id=uuid4(), actor_id=await ensure_actor(session, actor),
                                corpus_revision_id=revision_id, decision="reject", reason=reason))


# ---------------------------------------------------------------------- chunks
async def list_chunks(database: Database, version_id: UUID, *, limit: int, offset: int,
                      query: str | None) -> dict:
    async with database.session() as session:
        document = await _document(session, version_id)
        chunk_set_id = document["chunk_set_id"] or document["live_chunk_set_id"]
        if chunk_set_id is None:
            return {"chunk_set_id": None, "total": 0, "chunks": [], "keyword_indexed": 0, "embedded": 0}
        chunk_set = await session.get(ChunkSet, chunk_set_id)
        condition = [LegalChunk.chunk_set_id == chunk_set_id]
        if query:
            # The same full-text index the keyword stage builds, so this doubles as a test of it.
            condition.append(LegalChunk.search_vector.op("@@")(func.plainto_tsquery("english", query)))
        total = await session.scalar(select(func.count(LegalChunk.id)).where(*condition))
        rows = (await session.execute(
            select(LegalChunk, LegalChunkEmbedding.created_at)
            .outerjoin(LegalChunkEmbedding, LegalChunkEmbedding.chunk_id == LegalChunk.id)
            .where(*condition).order_by(LegalChunk.ordinal).limit(limit).offset(offset))).all()
        sources = await LegalChunkRepository.source_refs_for_ids(session, [chunk.id for chunk, _ in rows])
        indexed, embedded = (await session.execute(
            select(func.count(LegalChunk.id).filter(LegalChunk.search_vector.is_not(None)),
                   func.count(LegalChunkEmbedding.chunk_id))
            .select_from(LegalChunk)
            .outerjoin(LegalChunkEmbedding, LegalChunkEmbedding.chunk_id == LegalChunk.id)
            .where(LegalChunk.chunk_set_id == chunk_set_id))).one()
    return {
        "chunk_set_id": chunk_set_id, "total": total, "keyword_indexed": indexed, "embedded": embedded,
        "report": chunk_set.chunk_report, "chunker_version": chunk_set.chunker_version,
        "created_at": chunk_set.created_at,
        "chunks": [{
            "id": chunk.id, "ordinal": chunk.ordinal, "kind": chunk.kind, "label": chunk.label,
            "heading": chunk.heading, "reference_path": chunk.reference_path,
            "sequence_in_root": chunk.sequence_in_root, "root_total_chunks": chunk.root_total_chunks,
            "prefix": chunk.prefix, "text": chunk.chunk_text, "char_count": chunk.char_count,
            "embedded_at": embedded_at,
            "pages": sorted({ref["page_index"] for ref in sources.get(chunk.id, []) if ref["page_index"]}),
        } for chunk, embedded_at in rows],
    }


# ----------------------------------------------------------------- publication
async def publication_overview(database: Database) -> dict:
    async with database.session() as session:
        publications = (await session.scalars(
            select(CorpusPublication).order_by(CorpusPublication.created_at.desc()).limit(30))).all()
        ready = await state.list_documents(session, limit=500, status="ready", sort="title")
        job = (await session.scalars(select(ProcessingJob).where(ProcessingJob.task_type == "publish")
                                     .order_by(ProcessingJob.created_at.desc()).limit(1))).first()
    return {
        "publications": [{
            "id": p.id, "name": p.name, "status": p.status, "chunk_count": p.chunk_count,
            "law_count": len(p.validation_report.get("items", [])), "notes": p.notes,
            "manifest_sha256": p.manifest_sha256, "created_at": p.created_at, "activated_at": p.activated_at,
        } for p in publications],
        "ready": ready["documents"], "ready_total": ready["total"],
        "job": _job_summary(job) if job else None,
    }


def _job_summary(job: ProcessingJob) -> dict:
    payload = job.payload or {}
    return {"id": job.id, "status": job.status, "error_message": job.error_message,
            "created_at": job.created_at, "started_at": job.started_at, "completed_at": job.completed_at,
            "name": payload.get("name"), "law_count": len(payload.get("chunk_set_ids", [])),
            "added": payload.get("added", []), "removed": payload.get("removed", []),
            "result": payload.get("result")}


async def request_publication(database: Database, *, add: list[UUID], remove: list[UUID],
                              name: str | None, notes: str | None, requested_by: str) -> dict:
    """Queue a new publication: what is live now, plus ``add``, minus ``remove``.

    A publication is a sealed snapshot of the whole library, so publishing one
    law means sealing a new snapshot that also contains everything already live.
    """
    async with database.session() as session, session.begin():
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('corpus_publish_request'))"))
        if await session.scalar(select(ProcessingJob.id).where(
                ProcessingJob.task_type == "publish", ProcessingJob.status.in_(["queued", "running"])).limit(1)):
            raise Refused("A publication is already being prepared. Wait for it to finish.")
        live = (await session.execute(
            select(PublicationItem.instrument_id, PublicationItem.chunk_set_id, PublicationItem.legal_version_id)
            .join(CorpusPublication, CorpusPublication.id == PublicationItem.publication_id)
            .where(CorpusPublication.status == "active"))).all()
        selection = {instrument_id: chunk_set_id for instrument_id, chunk_set_id, _ in live}
        documents = {d["id"]: d for d in await state.documents_by_ids(session, [*add, *remove])}
        if len(documents) != len({*add, *remove}):
            raise Missing("A selected document no longer exists.")
        added, removed = [], []
        for version_id in remove:
            document = documents[version_id]
            if selection.pop(document["instrument_id"], None) is not None:
                removed.append(document["title"])
        for version_id in add:
            document = documents[version_id]
            if document["stage"] != "publication" or document["status"] not in {"ready", "published"}:
                raise Refused(f"“{document['title']}” has not finished processing and cannot be published yet.")
            if selection.get(document["instrument_id"]) != document["chunk_set_id"]:
                selection[document["instrument_id"]] = document["chunk_set_id"]
                added.append(document["title"])
        if not added and not removed:
            raise Refused("Nothing would change: these laws are already in the live publication.")
        if not selection:
            raise Refused("A publication must contain at least one law.")
        stamp = datetime.now(UTC)
        name = " ".join((name or "").split()) or f"library-{stamp:%Y%m%d-%H%M%S}"
        if await session.scalar(select(CorpusPublication.id).where(CorpusPublication.name == name)):
            raise Refused("A publication with this name already exists. Choose another name.")
        job = await jobs.enqueue(session, "publish", f"publish:{uuid4()}", payload={
            "name": name[:160], "notes": notes or f"Requested by {requested_by}.",
            "chunk_set_ids": sorted(str(value) for value in selection.values()),
            "added": added, "removed": removed, "activate": True})
        return _job_summary(job)


async def request_activation(database: Database, publication_id: UUID) -> dict:
    """Queue a switch back to an earlier sealed publication (a rollback)."""
    async with database.session() as session, session.begin():
        publication = await session.get(CorpusPublication, publication_id)
        if publication is None:
            raise Missing("Publication not found.")
        if publication.status == "active":
            raise Refused("This publication is already live.")
        if await session.scalar(select(ProcessingJob.id).where(
                ProcessingJob.task_type == "publish", ProcessingJob.status.in_(["queued", "running"])).limit(1)):
            raise Refused("A publication is already being prepared. Wait for it to finish.")
        job = await jobs.enqueue(session, "publish", f"publish:{uuid4()}", payload={
            "name": publication.name, "activate_publication_id": str(publication.id),
            "manifest_sha256": publication.manifest_sha256, "activate": True})
        return _job_summary(job)


# ------------------------------------------------------------------ monitoring
_JOBS = """
    SELECT j.id, j.task_type, j.status, j.progress_done, j.progress_total, j.error_message,
           j.created_at, j.started_at, j.completed_at,
           (SELECT count(*) FROM job_attempts a WHERE a.job_id = j.id) AS attempts,
           coalesce(r.legal_version_id, fa.legal_version_id) AS document_id,
           coalesce(i.canonical_title, j.payload ->> 'name') AS title, f.original_filename AS filename
    FROM processing_jobs j
    LEFT JOIN corpus_revisions r ON r.id = j.target_revision_id
    LEFT JOIN legal_files f ON f.id = j.target_file_id
    LEFT JOIN LATERAL (
        SELECT a.legal_version_id FROM legal_file_assignments a WHERE a.file_id = j.target_file_id
        ORDER BY a.created_at LIMIT 1) fa ON true
    LEFT JOIN legal_versions v ON v.id = coalesce(r.legal_version_id, fa.legal_version_id)
    LEFT JOIN legal_instruments i ON i.id = v.instrument_id
"""


async def list_jobs(session, *, status: str | None, task_type: str | None, limit: int, offset: int) -> list[dict]:
    clauses, values = [], {"limit": limit, "offset": offset}
    if status:
        clauses.append("j.status = :status")
        values["status"] = status
    if task_type:
        clauses.append("j.task_type = :task_type")
        values["task_type"] = task_type
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = (await session.execute(text(
        f"{_JOBS}{where} ORDER BY coalesce(j.completed_at, j.started_at, j.created_at) DESC "
        "LIMIT :limit OFFSET :offset"), values)).mappings().all()
    return [dict(row) for row in rows]


async def retry_job(database: Database, job_id: UUID) -> None:
    async with database.session() as session, session.begin():
        job = (await session.execute(select(ProcessingJob).where(
            ProcessingJob.id == job_id).with_for_update())).scalar_one_or_none()
        if job is None:
            raise Missing("Job not found.")
        if job.status != "failed":
            raise Refused("Only a failed job can be retried.")
        if job.task_type == "structure":
            raise Refused("Open the document to retry its structure stage.")
        await jobs.requeue(session, job)


async def overview(database: Database, *, worker: dict) -> dict:
    async with database.session() as session:
        counts = await state.summary(session)
        queue = (await session.execute(text("""
            SELECT task_type, status, count(*) AS n, min(created_at) AS oldest
            FROM processing_jobs WHERE status IN ('queued', 'running', 'failed')
            GROUP BY 1, 2"""))).mappings().all()
        active = (await session.scalars(select(CorpusPublication).where(
            CorpusPublication.status == "active"))).first()
        recent = await list_jobs(session, status=None, task_type=None, limit=12, offset=0)
        failures = await list_jobs(session, status="failed", task_type=None, limit=8, offset=0)
        batches = await state.batches(session)
        last_heartbeat = await session.scalar(text("SELECT max(heartbeat_at) FROM job_attempts"))
    queued = [row for row in queue if row["status"] == "queued"]
    return {
        **counts,
        "queue": [dict(row) for row in queue],
        "worker": {**worker, "last_job_activity": last_heartbeat,
                   "oldest_queued": min((row["oldest"] for row in queued), default=None)},
        "active_publication": {"id": active.id, "name": active.name, "chunk_count": active.chunk_count,
                               "law_count": len(active.validation_report.get("items", [])),
                               "activated_at": active.activated_at} if active else None,
        "recent": recent, "failures": failures, "batches": batches,
    }


def parse_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None
