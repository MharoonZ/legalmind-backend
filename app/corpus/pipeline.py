"""Runs the stages after structure, and moves documents forward between stages.

Every stage calls the service that the command-line script for that stage
calls, so a document processed here is byte-for-byte what the scripts produce.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from app.core.config import Settings
from app.corpus import jobs, state
from app.db.legal_corpus_models import ProcessingJob
from app.db.session import Database
from app.embeddings.encoder import build_embedding_input, encode_texts, input_sha256
from app.embeddings.profiles import ACTIVE_PROFILE
from app.embeddings.repository import EmbeddingRepository
from app.repositories.legal_chunk_repository import ChunkingError, LegalChunkRepository
from app.repositories.legal_structure_repository import LegalStructureRepository, StructureConflict
from app.repositories.publication_repository import PublicationRepository
from app.services.corpus_validation import PublicationValidationError
from app.services.legal_actor import PIPELINE

logger = logging.getLogger(__name__)

# Validation failures that only mean "another writer is active right now".
_BUSY = ("Another publication operation is in progress", "Corpus writers are busy")


class StageError(Exception):
    """The stage cannot succeed for this document until something is changed."""


def auto_review_decision(check: dict, policy: str) -> tuple[bool, list[str]]:
    """Whether a parsed revision may be approved without a person, and if not, why."""
    reasons = list(check["hard_blockers"])
    if policy == "off":
        reasons.append("Automatic approval is switched off; an administrator approves every law.")
    if check["error_count"]:
        reasons.append(f"{check['error_count']} audit finding(s) need a decision.")
    if check["page_review"]:
        reasons.append(f"{len(check['page_review'])} source page(s) need review.")
    if policy == "strict" and check["warning_count"]:
        reasons.append(f"{check['warning_count']} audit warning(s) need a decision.")
    return not reasons, reasons


class Pipeline:
    def __init__(self, db: Database, settings: Settings, *,
                 on_published: Callable[[], Awaitable[None]] | None = None) -> None:
        self.db = db
        self.settings = settings
        self.on_published = on_published
        self.structure = LegalStructureRepository(db)

    # ------------------------------------------------------------ automation
    async def advance(self) -> int:
        """Start the next stage for every document that is not waiting on a person."""
        async with self.db.session() as session:
            documents = await state.awaiting_automation(session)
        moved = 0
        for document in documents:
            try:
                moved += await self._advance_one(document)
            except Exception:  # noqa: BLE001 - one document must not hold up the rest
                logger.exception("corpus_advance_failed version=%s", document["id"])
        return moved

    async def _advance_one(self, document: dict) -> bool:
        stage = document["stage"]
        if stage == "structure" and document["status"] == "queued":
            try:
                await self.structure.create_revision(document["id"], None)
            except StructureConflict as exc:
                logger.info("corpus_structure_not_started version=%s reason=%s", document["id"], exc)
                return False
            return True
        if stage == "structure":
            return await self._auto_review(document)
        if stage == "chunks":
            async with self.db.session() as session, session.begin():
                await jobs.enqueue(session, "chunk", state.chunk_job_key(document["revision_id"]),
                                   revision_id=document["revision_id"], restart=True)
            return True
        if stage == "embeddings":
            async with self.db.session() as session, session.begin():
                await jobs.enqueue(session, "embed", state.embed_job_key(document["chunk_set_id"]),
                                   revision_id=document["revision_id"], total=document["chunk_count"],
                                   restart=True)
            return True
        return False

    async def _auto_review(self, document: dict) -> bool:
        """Approve a clean revision; otherwise record why a person has to look."""
        revision_id = document["revision_id"]
        check = await self.structure.approval_check(revision_id)
        if check is None:
            return False
        approve, reasons = auto_review_decision(check, self.settings.corpus_auto_approve)
        if approve:
            try:
                await self.structure.approve(
                    revision_id, expected_content_sha256=check["content_sha256"],
                    reason="Automatic mode: the persisted audit found no errors and no page needs review.",
                    acknowledge_findings=True, actor=PIPELINE)
            except StructureConflict as exc:
                approve, reasons = False, [str(exc)]
        async with self.db.session() as session, session.begin():
            job = (await session.execute(select(ProcessingJob).where(
                ProcessingJob.id == document["structure_job_id"]).with_for_update())).scalar_one()
            job.payload = {**(job.payload or {}), "auto_review": {
                "decision": "approved" if approve else "needs_review", "reasons": reasons,
                "warnings": check["warning_count"], "checked_at": datetime.now(UTC).isoformat()}}
        return True

    # ---------------------------------------------------------------- stages
    async def run_one(self, *, worker_id: str) -> bool:
        """Claim and run one chunk, embedding or publication job."""
        lease = self.settings.legal_worker_lease_seconds
        claimed = await jobs.claim(self.db, worker_id=worker_id, lease_seconds=lease)
        if claimed is None:
            return False
        runner = {"chunk": self._chunk, "embed": self._embed, "publish": self._publish}[claimed.task_type]
        try:
            result = await runner(claimed)
            await jobs.complete(self.db, claimed, result=result)
            logger.info("corpus_job_completed type=%s job=%s", claimed.task_type, claimed.job_id)
        except asyncio.CancelledError:
            await asyncio.shield(jobs.fail(self.db, claimed, "Worker stopped before the job finished; retry the job."))
            raise
        except jobs.StaleClaim:
            logger.warning("corpus_job_superseded job=%s", claimed.job_id)
        except (StageError, ChunkingError) as exc:
            await jobs.fail(self.db, claimed, str(exc))
        except Exception as exc:  # noqa: BLE001 - recorded on the job, never fatal to the worker
            logger.exception("corpus_job_failed type=%s job=%s", claimed.task_type, claimed.job_id)
            await jobs.fail(self.db, claimed, f"{type(exc).__name__}: {exc}")
            await jobs.retry_transient(self.db, claimed.job_id, exc,
                                       max_attempts=self.settings.corpus_job_max_attempts)
        return True

    async def _chunk(self, claimed: jobs.JobClaim) -> dict:
        outcome = await LegalChunkRepository(self.db).build_for_revision(claimed.revision_id)
        return {"chunk_set_id": str(outcome["chunk_set_id"]), "chunk_count": outcome["chunk_count"],
                "created": outcome["created"]}

    async def _embed(self, claimed: jobs.JobClaim) -> dict:
        """The loop of scripts/pipeline/build_legal_embeddings.py for one revision."""
        profile = ACTIVE_PROFILE
        repo = EmbeddingRepository(self.db)
        profile_id = await repo.ensure_profile(profile)
        stats = await repo.embedding_stats(profile_id, revision_id=claimed.revision_id)
        total = stats["total_eligible_chunks"]
        if not total:
            raise StageError("This revision has no current chunk set to embed. Build the chunks first.")
        lease = self.settings.legal_worker_lease_seconds
        written, previous = 0, None
        while True:
            chunks = await repo.chunks_without_embeddings(
                profile_id, revision_id=claimed.revision_id, batch_size=self.settings.corpus_embed_batch_size)
            if not chunks:
                break
            identifiers = [chunk["chunk_id"] for chunk in chunks]
            if identifiers == previous:
                raise StageError("The encoder returned vectors that fail validation; they were not saved.")
            previous = identifiers
            texts = [build_embedding_input(chunk["canonical_title"], chunk["label"], chunk["heading"],
                                           chunk["chunk_text"], profile) for chunk in chunks]
            # Small batches release the shared model between passes, so a
            # question asked meanwhile waits for one batch at most.
            vectors = await asyncio.to_thread(encode_texts, texts, profile, len(texts))
            written += await repo.upsert_embeddings(profile_id, [
                {"chunk_id": chunk["chunk_id"], "revision_id": chunk["revision_id"],
                 "input_sha256": input_sha256(text), "embedding": vector}
                for chunk, text, vector in zip(chunks, texts, vectors, strict=True)])
            remaining = (await repo.embedding_stats(profile_id, revision_id=claimed.revision_id))["remaining_chunks"]
            await jobs.heartbeat(self.db, claimed, done=total - remaining, total=total, lease_seconds=lease)
            await asyncio.sleep(0)
        return {"profile": profile.name, "model": profile.model_id, "chunks": total, "written": written}

    async def _publish(self, claimed: jobs.JobClaim) -> dict:
        payload = claimed.payload
        repo = PublicationRepository(self.db)
        try:
            if payload.get("activate_publication_id"):
                # Switching back to an earlier sealed publication; it is validated again first.
                switched = await repo.activate(UUID(payload["activate_publication_id"]),
                                               expected_manifest_sha256=payload.get("manifest_sha256"))
                await self._refresh()
                return {"publication_id": str(switched["publication_id"]), "name": switched["name"],
                        "chunk_count": switched["chunk_count"],
                        "instrument_count": switched["instrument_count"], "activated": True}
            created = await repo.create(payload["name"], [UUID(value) for value in payload["chunk_set_ids"]],
                                        notes=payload.get("notes"))
            result = {"publication_id": str(created["publication_id"]), "name": created["name"],
                      "chunk_count": created["chunk_count"], "instrument_count": created["instrument_count"],
                      "manifest_sha256": created["manifest_sha256"], "activated": False}
            if payload.get("activate", True):
                await repo.activate(created["publication_id"],
                                    expected_manifest_sha256=created["manifest_sha256"])
                result["activated"] = True
        except PublicationValidationError as exc:
            if any(issue.startswith(_BUSY) for issue in exc.issues):
                raise TimeoutError(exc.issues[0]) from exc      # retried like any transient failure
            raise StageError("Publication validation failed: " + " | ".join(exc.issues[:20])) from exc
        if result["activated"]:
            await self._refresh()
        return result

    async def _refresh(self) -> None:
        """Tell the question-answering index that a different publication is live."""
        if self.on_published is None:
            return
        try:
            await self.on_published()
        except Exception:  # noqa: BLE001 - the API also re-reads the publication on its own timer
            logger.exception("corpus_publication_refresh_failed")
