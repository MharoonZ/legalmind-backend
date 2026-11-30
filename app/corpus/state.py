"""Where each document is in the pipeline, derived from the records the stages write.

Nothing here is stored. A document's stage and status are read from its
extraction jobs, revisions, chunk sets, vectors and the active publication, so
the admin portal cannot drift from what the pipeline really did, and laws
ingested before the portal existed show their true state without a backfill.
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, text

from app.embeddings.models import EmbeddingProfileModel
from app.embeddings.profiles import ACTIVE_PROFILE
from app.services.legal_chunking import ChunkConfig

STAGES = ("upload", "extraction", "structure", "chunks", "embeddings", "publication")
STATUSES = ("queued", "processing", "needs_review", "failed", "ready", "published", "archived")


def chunk_job_key(revision_id, config: ChunkConfig | None = None) -> str:
    return f"chunk:{revision_id}:{(config or ChunkConfig()).config_sha256[:16]}"


def embed_job_key(chunk_set_id) -> str:
    return f"embed:{chunk_set_id}:{ACTIVE_PROFILE.name}"


# One row per legal edition. A page still "needs review" unless an administrator
# marked it blank, which is the same rule the structure stage applies.
_DOCUMENTS = """
WITH latest_ext AS (
    SELECT DISTINCT ON (file_id) file_id, id AS extraction_id, created_at
    FROM file_extractions WHERE processing_status = 'completed'
    ORDER BY file_id, created_at DESC, id DESC
), page_stats AS (
    SELECT le.file_id, count(*) FILTER (
        WHERE p.outcome IN ('failed', 'excluded_with_reason')
           OR (p.outcome = 'needs_review' AND coalesce(rv.decision, '') <> 'mark_blank')) AS page_issues
    FROM latest_ext le
    JOIN file_pages p ON p.extraction_id = le.extraction_id
    LEFT JOIN LATERAL (
        SELECT e.decision FROM review_events e
        WHERE e.file_extraction_id = le.extraction_id AND e.page_id = p.id
        ORDER BY e.created_at DESC, e.id DESC LIMIT 1) rv ON true
    GROUP BY le.file_id
), files AS (
    SELECT a.legal_version_id,
        count(*) AS file_count,
        sum(f.page_count) AS page_count,
        sum(f.byte_size) AS byte_size,
        (array_agg(f.original_filename ORDER BY a.created_at, f.id))[1] AS filename,
        (array_agg(f.id ORDER BY a.created_at, f.id))[1] AS file_id,
        min(a.created_at) AS uploaded_at,
        count(*) FILTER (WHERE j.status = 'queued') AS ext_queued,
        count(*) FILTER (WHERE j.status = 'running') AS ext_running,
        count(*) FILTER (WHERE j.status = 'failed') AS ext_failed,
        count(*) FILTER (WHERE le.extraction_id IS NULL) AS ext_missing,
        coalesce(sum(j.progress_done) FILTER (WHERE j.status = 'running'), 0) AS ext_done,
        coalesce(sum(j.progress_total) FILTER (WHERE j.status = 'running'), 0) AS ext_total,
        max(j.error_message) FILTER (WHERE j.status = 'failed') AS ext_error,
        coalesce(sum(ps.page_issues), 0) AS page_issues
    FROM legal_file_assignments a
    JOIN legal_files f ON f.id = a.file_id
    LEFT JOIN processing_jobs j ON j.target_file_id = f.id AND j.task_type = 'extract'
    LEFT JOIN latest_ext le ON le.file_id = f.id
    LEFT JOIN page_stats ps ON ps.file_id = f.id
    GROUP BY a.legal_version_id
), rev AS (
    SELECT DISTINCT ON (r.legal_version_id) r.legal_version_id, r.id, r.revision_number,
        r.review_state, r.content_sha256, r.approved_at,
        j.id AS job_id, j.status AS job_status, j.error_message AS job_error,
        j.payload -> 'auto_review' AS auto_review,
        (r.parser_report -> 'coverage' ->> 'provisions')::int AS provision_count
    FROM corpus_revisions r
    LEFT JOIN processing_jobs j ON j.target_revision_id = r.id AND j.task_type = 'structure'
    ORDER BY r.legal_version_id, r.revision_number DESC
), live AS (
    SELECT pi.legal_version_id, pi.revision_id, pi.chunk_set_id
    FROM publication_items pi
    JOIN corpus_publications p ON p.id = pi.publication_id AND p.status = 'active'
), doc AS (
    SELECT v.id, v.instrument_id, i.canonical_title AS title, i.instrument_type, i.citation_key,
        v.edition_key, v.publication_date, v.effective_from, v.effective_to,
        jd.id AS jurisdiction_id, jd.code AS jurisdiction_code, jd.name AS jurisdiction_name,
        v.pipeline_mode AS mode, v.metadata_confirmed, v.ingest_batch_id, v.archived_at, v.created_at,
        f.file_count, f.page_count, f.byte_size, f.filename, f.file_id, f.uploaded_at,
        f.ext_queued, f.ext_running, f.ext_failed, f.ext_missing, f.ext_done, f.ext_total,
        f.ext_error, f.page_issues,
        rev.id AS revision_id, rev.revision_number, rev.review_state, rev.job_id AS structure_job_id,
        rev.job_status AS structure_job_status, rev.job_error AS structure_error,
        rev.auto_review, rev.provision_count, rev.approved_at,
        (rev.id IS NOT NULL AND EXISTS (
            SELECT 1 FROM legal_file_assignments a
            JOIN latest_ext le ON le.file_id = a.file_id
            WHERE a.legal_version_id = v.id AND NOT EXISTS (
                SELECT 1 FROM revision_sources rs
                WHERE rs.revision_id = rev.id AND rs.extraction_id = le.extraction_id))) AS revision_stale,
        cs.id AS chunk_set_id, cs.chunk_count,
        cj.id AS chunk_job_id, cj.status AS chunk_job_status, cj.error_message AS chunk_error,
        ej.id AS embed_job_id, ej.status AS embed_job_status, ej.error_message AS embed_error,
        ej.progress_done AS embed_done, ej.progress_total AS embed_total,
        live.revision_id AS live_revision_id, live.chunk_set_id AS live_chunk_set_id,
        CASE WHEN cs.id IS NULL THEN 0
             WHEN live.chunk_set_id = cs.id OR ej.status = 'completed' THEN cs.chunk_count
             ELSE emb.n END AS embedded_count,
        ARRAY(SELECT c.name FROM instrument_categories ic JOIN categories c ON c.id = ic.category_id
              WHERE ic.instrument_id = i.id ORDER BY c.name) AS categories,
        ARRAY(SELECT ic.category_id::text FROM instrument_categories ic
              WHERE ic.instrument_id = i.id) AS category_ids
    FROM legal_versions v
    JOIN legal_instruments i ON i.id = v.instrument_id
    JOIN jurisdictions jd ON jd.id = i.jurisdiction_id
    LEFT JOIN files f ON f.legal_version_id = v.id
    LEFT JOIN rev ON rev.legal_version_id = v.id
    LEFT JOIN LATERAL (
        SELECT c.id, (c.chunk_report ->> 'chunk_count')::int AS chunk_count FROM chunk_sets c
        WHERE rev.review_state = 'approved' AND c.revision_id = rev.id
          AND c.content_sha256 = rev.content_sha256
          AND c.chunker_version = :chunker_version AND c.config_sha256 = :config_sha256
        LIMIT 1) cs ON true
    LEFT JOIN processing_jobs cj ON cj.task_type = 'chunk' AND cj.target_revision_id = rev.id
        AND cj.idempotency_key = 'chunk:' || rev.id::text || ':' || :config_key
    LEFT JOIN processing_jobs ej ON ej.task_type = 'embed' AND ej.target_revision_id = rev.id
        AND ej.idempotency_key = 'embed:' || cs.id::text || ':' || :profile_name
    LEFT JOIN live ON live.legal_version_id = v.id
    LEFT JOIN LATERAL (
        SELECT count(*) AS n FROM legal_chunks c
        JOIN legal_chunk_embeddings e ON e.chunk_id = c.id AND e.profile_id = CAST(:profile_id AS uuid)
        WHERE c.chunk_set_id = cs.id AND live.chunk_set_id IS DISTINCT FROM cs.id
          AND ej.status IS DISTINCT FROM 'completed') emb ON true
), state AS (
    SELECT d.*, CASE
        WHEN d.archived_at IS NOT NULL THEN 'publication:archived'
        WHEN d.file_count IS NULL THEN 'upload:failed'
        WHEN d.ext_failed > 0 THEN 'extraction:failed'
        WHEN d.ext_running > 0 THEN 'extraction:processing'
        WHEN d.ext_queued > 0 THEN 'extraction:queued'
        WHEN d.ext_missing > 0 THEN 'extraction:failed'
        WHEN d.revision_id IS NULL OR d.revision_stale THEN
            CASE WHEN d.mode = 'automatic' AND d.page_issues = 0 THEN 'structure:queued'
                 ELSE 'extraction:needs_review' END
        WHEN d.structure_job_status = 'failed' THEN 'structure:failed'
        WHEN d.structure_job_status = 'running' THEN 'structure:processing'
        WHEN d.structure_job_status = 'queued' THEN 'structure:queued'
        WHEN d.review_state <> 'approved' THEN
            CASE WHEN d.mode = 'automatic' AND d.review_state = 'draft' AND d.auto_review IS NULL
                 THEN 'structure:processing' ELSE 'structure:needs_review' END
        WHEN d.chunk_set_id IS NULL THEN
            CASE WHEN d.chunk_job_status = 'failed' THEN 'chunks:failed'
                 WHEN d.chunk_job_status = 'running' THEN 'chunks:processing'
                 WHEN NOT d.metadata_confirmed THEN 'chunks:needs_review'
                 ELSE 'chunks:queued' END
        WHEN d.embedded_count < d.chunk_count THEN
            CASE WHEN d.embed_job_status = 'failed' THEN 'embeddings:failed'
                 WHEN d.embed_job_status = 'running' THEN 'embeddings:processing'
                 WHEN d.embed_job_status = 'queued' THEN 'embeddings:queued'
                 WHEN d.mode = 'manual' THEN 'chunks:needs_review'
                 ELSE 'embeddings:queued' END
        WHEN d.live_chunk_set_id = d.chunk_set_id THEN 'publication:published'
        ELSE 'publication:ready' END AS state
    FROM doc d
)
SELECT s.*, split_part(s.state, ':', 1) AS stage, split_part(s.state, ':', 2) AS status,
       (s.live_revision_id IS NOT NULL) AS published
FROM state s
"""

_SORTS = {
    "newest": "created_at DESC, id",
    "oldest": "created_at, id",
    "title": "lower(title), id",
    "pages": "page_count DESC NULLS LAST, id",
}


async def _parameters(session) -> dict:
    config = ChunkConfig()
    profile_id = await session.scalar(select(EmbeddingProfileModel.id).where(
        EmbeddingProfileModel.name == ACTIVE_PROFILE.name))
    return {
        "chunker_version": config.chunker_version, "config_sha256": config.config_sha256,
        "config_key": config.config_sha256[:16], "profile_name": ACTIVE_PROFILE.name,
        "profile_id": str(profile_id) if profile_id else None,
    }


def _document(row) -> dict:
    item = dict(row)
    item.pop("state", None)
    item["update_pending"] = bool(item["published"]) and item["status"] != "published"
    return item


def _filters(*, status=None, stage=None, category_id=None, query=None, batch_id=None,
             mode=None, published=None, archived=False, ids=None) -> tuple[str, dict]:
    clauses, values = [], {}
    if not archived and status != "archived":
        clauses.append("status <> 'archived'")
    if status:
        clauses.append("status = :f_status")
        values["f_status"] = status
    if stage:
        clauses.append("stage = :f_stage")
        values["f_stage"] = stage
    if category_id:
        clauses.append(":f_category = ANY(category_ids)")
        values["f_category"] = str(category_id)
    if batch_id:
        clauses.append("ingest_batch_id = CAST(:f_batch AS uuid)")
        values["f_batch"] = str(batch_id)
    if mode:
        clauses.append("mode = :f_mode")
        values["f_mode"] = mode
    if published is not None:
        clauses.append("published" if published else "NOT published")
    if query:
        clauses.append("(title ILIKE :f_query OR filename ILIKE :f_query OR citation_key ILIKE :f_query)")
        values["f_query"] = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    if ids is not None:
        clauses.append("id = ANY(CAST(:f_ids AS uuid[]))")
        values["f_ids"] = [str(value) for value in ids]
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", values


async def list_documents(session, *, limit: int = 50, offset: int = 0, sort: str = "newest",
                         **filters) -> dict:
    where, values = _filters(**filters)
    parameters = {**await _parameters(session), **values}
    source = f"SELECT * FROM ({_DOCUMENTS}) documents{where}"
    total = await session.scalar(text(f"SELECT count(*) FROM ({source}) counted"), parameters)
    rows = (await session.execute(
        text(f"{source} ORDER BY {_SORTS.get(sort, _SORTS['newest'])} LIMIT :limit OFFSET :offset"),
        {**parameters, "limit": limit, "offset": offset})).mappings().all()
    return {"total": total, "documents": [_document(row) for row in rows]}


async def get_document(session, version_id: UUID) -> dict | None:
    result = await list_documents(session, limit=1, archived=True, ids=[version_id])
    return result["documents"][0] if result["documents"] else None


async def documents_by_ids(session, ids: list[UUID]) -> list[dict]:
    if not ids:
        return []
    return (await list_documents(session, limit=len(ids), archived=True, ids=ids))["documents"]


async def summary(session) -> dict:
    """Counts for the dashboard, from the same derivation as the document list."""
    parameters = await _parameters(session)
    rows = (await session.execute(text(
        f"SELECT stage, status, published, count(*) AS n, coalesce(sum(page_count), 0) AS pages, "
        f"coalesce(sum(chunk_count), 0) AS chunks FROM ({_DOCUMENTS}) documents GROUP BY 1, 2, 3"),
        parameters)).mappings().all()
    by_status = {name: 0 for name in STATUSES}
    by_stage = {name: {} for name in STAGES}
    totals = {"documents": 0, "published": 0, "pages": 0, "chunks": 0}
    for row in rows:
        by_status[row["status"]] = by_status.get(row["status"], 0) + row["n"]
        by_stage[row["stage"]][row["status"]] = by_stage[row["stage"]].get(row["status"], 0) + row["n"]
        if row["status"] != "archived":
            totals["documents"] += row["n"]
            totals["pages"] += int(row["pages"])
            totals["chunks"] += int(row["chunks"])
            if row["published"]:
                totals["published"] += row["n"]
    categories = (await session.execute(text(f"""
        SELECT c.id, c.name, count(d.id) AS documents,
               count(d.id) FILTER (WHERE d.published) AS published,
               count(d.id) FILTER (WHERE d.status = 'failed') AS failed,
               count(d.id) FILTER (WHERE d.status = 'needs_review') AS needs_review
        FROM categories c
        LEFT JOIN ({_DOCUMENTS}) d ON c.id::text = ANY(d.category_ids) AND d.status <> 'archived'
        GROUP BY c.id, c.name ORDER BY count(d.id) DESC, c.name"""), parameters)).mappings().all()
    return {"totals": totals, "by_status": by_status, "by_stage": by_stage,
            "by_category": [dict(row) for row in categories]}


async def awaiting_automation(session, *, limit: int = 50) -> list[dict]:
    """Documents whose next step needs no person: the pipeline may act on them now."""
    parameters = await _parameters(session)
    rows = (await session.execute(text(f"""
        SELECT * FROM ({_DOCUMENTS}) documents
        WHERE (state = 'structure:queued' AND (revision_id IS NULL OR revision_stale))
           OR (state = 'structure:processing' AND structure_job_status = 'completed')
           OR (state = 'chunks:queued' AND chunk_job_status IS DISTINCT FROM 'queued')
           OR (state = 'embeddings:queued' AND embed_job_status IS DISTINCT FROM 'queued')
        ORDER BY created_at LIMIT :limit"""), {**parameters, "limit": limit})).mappings().all()
    return [_document(row) for row in rows]


async def batches(session, *, limit: int = 6) -> list[dict]:
    """Progress of the most recent bulk uploads."""
    parameters = await _parameters(session)
    rows = (await session.execute(text(f"""
        SELECT ingest_batch_id AS id, count(*) AS documents, min(created_at) AS created_at,
               count(*) FILTER (WHERE status IN ('ready', 'published')) AS finished,
               count(*) FILTER (WHERE status IN ('queued', 'processing')) AS moving,
               count(*) FILTER (WHERE status = 'needs_review') AS needs_review,
               count(*) FILTER (WHERE status = 'failed') AS failed
        FROM ({_DOCUMENTS}) documents
        WHERE ingest_batch_id IS NOT NULL AND status <> 'archived'
        GROUP BY ingest_batch_id ORDER BY min(created_at) DESC LIMIT :limit"""),
        {**parameters, "limit": limit})).mappings().all()
    return [dict(row) for row in rows]
