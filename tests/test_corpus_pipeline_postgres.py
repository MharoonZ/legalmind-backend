"""The admin library pipeline, end to end, on a disposable PostgreSQL database.

Skipped unless ``LEGALMIND_TEST_DATABASE_URL`` names a database with the
migrations applied (pgvector 0.8 or later). Unlike test_integration_postgres.py this test WRITES: it
uploads generated PDFs and publishes them, so never point it at real data.

    LEGALMIND_TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/scratch \
        pytest tests/test_corpus_pipeline_postgres.py

The encoder is replaced by a deterministic stand-in, so no model is needed.
Stop any API or library worker that uses the same database first: the tests
expect to be the only worker claiming jobs.
"""
import asyncio
import hashlib
import io
import math
import os
import random
import string
from uuid import uuid4

import fitz
import pytest
from fastapi import UploadFile
from sqlalchemy import select, text

URL = os.environ.get("LEGALMIND_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="LEGALMIND_TEST_DATABASE_URL is not set")


def fake_vectors(texts, profile, batch_size=16, **_):
    """Unit vectors that depend only on the text, like a real encoder's would."""
    vectors = []
    for value in texts:
        generator = random.Random(hashlib.sha256(value.encode()).digest())
        vector = [generator.uniform(-1, 1) for _ in range(profile.dimension)]
        norm = math.sqrt(sum(x * x for x in vector))
        vectors.append([x / norm for x in vector])
    return vectors


class FakeTokenizer:
    def encode(self, value, **_):
        return value.split()


def law_pdf(word: str, sections: int = 4) -> tuple[str, bytes]:
    title = f"THE {word} WIDGETS ACT, 2021"
    lines = [title, "(Act V of 2021)", "An Act to regulate the keeping of widgets.", ""]
    lines += [
        f"1. Short title. This Act may be called the {word.title()} Widgets Act, 2021.",
        "2. Definitions. In this Act, widget means any device described in the rules.",
    ]
    lines += [f"{number}. Duty number {number}. Every keeper of a {word.lower()} widget shall record duty "
              f"{number} in the register kept for that purpose." for number in range(3, sections + 1)]
    document = fitz.open()
    page = document.new_page()
    y = 72
    for line in lines:
        page.insert_textbox(fitz.Rect(72, y, 520, y + 40), line, fontsize=11)
        y += 44
    data = document.tobytes()
    document.close()
    return title, data


@pytest.fixture
def environment(tmp_path, monkeypatch):
    from app.core.config import Settings
    from app.corpus import pipeline
    from app.repositories import publication_repository
    from app.services import embedding_audit

    monkeypatch.setattr(pipeline, "encode_texts", fake_vectors)
    monkeypatch.setattr(publication_repository, "get_tokenizer", lambda profile: FakeTokenizer())
    monkeypatch.setattr(embedding_audit, "get_tokenizer", lambda profile: FakeTokenizer())
    return Settings(database_url=URL, db_ssl=False, legal_upload_dir=str(tmp_path / "legal"),
                    corpus_worker="off", corpus_auto_approve="warnings")


def run(settings, work):
    from app.db.session import Database

    async def main():
        db = Database(settings)
        try:
            assert await db.connect(), "the test database is unreachable"
            return await work(db)
        finally:
            await db.dispose()
    return asyncio.run(main())


async def upload(db, settings, data, *, mode, categories, jurisdiction, batch=None, name="law.pdf"):
    from app.corpus import admin
    from app.services.legal_actor import Actor
    from app.services.legal_upload import store_legal_pdf

    stored = await store_legal_pdf(UploadFile(io.BytesIO(data), filename=name),
                                   upload_dir=settings.legal_upload_dir, max_size_bytes=10_000_000, max_pages=50)
    return await admin.register_upload(
        db, settings, stored, actor=Actor("platform", "test-admin", "Test Admin", "admin", True),
        category_ids=categories, jurisdiction_id=jurisdiction, mode=mode, batch_id=batch)


async def taxonomy(db):
    from app.corpus import admin

    suffix = uuid4().hex[:8]
    async with db.session() as session, session.begin():
        category = await admin.save_category(session, name=f"Widget Law {suffix}", description="Test",
                                             parent_id=None)
        jurisdiction = await admin.create_jurisdiction(session, code=f"T-{suffix}", name=f"Testland {suffix}")
    return category["id"], jurisdiction["id"]


def word():
    return "".join(random.choices(string.ascii_uppercase, k=9))


def test_an_automatic_upload_reaches_ready_and_publishing_serves_it(environment):
    from app.corpus import admin, state
    from app.corpus.worker import CorpusWorker
    from app.retrieval.loader import load_snapshot

    settings = environment
    refreshed = []

    async def work(db):
        category, jurisdiction = await taxonomy(db)
        title, data = law_pdf(word())
        first = await upload(db, settings, data, mode="automatic", categories=[category],
                             jurisdiction=jurisdiction)
        assert not first["duplicate"] and first["title_source"] == "document_text"
        document = first["document"]
        assert document["title"].upper() == title and document["instrument_type"] == "act"
        assert (document["stage"], document["status"]) == ("extraction", "queued")

        again = await upload(db, settings, data, mode="automatic", categories=[category],
                             jurisdiction=jurisdiction)
        assert again["duplicate"] and again["document"]["id"] == document["id"]

        async def on_published():
            refreshed.append(True)

        worker = CorpusWorker(db, settings, on_published=on_published)
        await worker.serve(watch=False)
        detail = await admin.document_detail(db, document["id"])
        assert (detail["stage"], detail["status"]) == ("publication", "ready"), detail["auto_review"]
        assert detail["chunk_count"] >= 3 and detail["embedded_count"] == detail["chunk_count"]
        assert "publish" in detail["actions"] and not detail["published"]
        assert {event["stage"] for event in detail["history"]} >= {"extract", "structure", "chunk", "embed"}
        approvals = [e for e in detail["history"] if e["kind"] == "review" and e["status"] == "approve"]
        assert approvals and approvals[0]["actor"] == "Automatic pipeline"

        chunks = await admin.list_chunks(db, document["id"], limit=50, offset=0, query=None)
        assert chunks["total"] == chunks["keyword_indexed"] == chunks["embedded"] == detail["chunk_count"]
        found = await admin.list_chunks(db, document["id"], limit=50, offset=0, query="register duty")
        assert 0 < found["total"] <= chunks["total"]

        job = await admin.request_publication(db, add=[document["id"]], remove=[], name=None, notes=None,
                                              requested_by="Test Admin")
        assert job["added"] == [detail["title"]]
        with pytest.raises(admin.Refused):
            await admin.request_publication(db, add=[document["id"]], remove=[], name=None, notes=None,
                                            requested_by="Test Admin")
        await worker.serve(watch=False)
        overview = await admin.publication_overview(db)
        assert overview["job"]["status"] == "completed", overview["job"]["error_message"]
        assert overview["job"]["result"]["activated"] and refreshed
        published = await admin.document_detail(db, document["id"])
        assert (published["stage"], published["status"], published["published"]) == ("publication", "published", True)

        # The question-answering side reads exactly this publication.
        snapshot = await load_snapshot(db)
        assert any(law.title == detail["title"] for law in snapshot.instruments.values())
        assert sum(chunk.text.count("widget") > 0 for chunk in snapshot.chunks) >= 1

        # A published title cannot change underneath the publication.
        with pytest.raises(admin.Refused):
            await admin.update_metadata(db, document["id"], {"title": "The Renamed Widgets Act, 2021"})
        async with db.session() as session:
            counts = await state.summary(session)
        assert counts["totals"]["published"] >= 1
        return document["id"]

    run(settings, work)


def test_manual_mode_waits_for_each_decision(environment):
    from app.corpus import admin
    from app.corpus.worker import CorpusWorker
    from app.repositories.legal_structure_repository import LegalStructureRepository
    from app.services.legal_actor import Actor

    settings = environment
    reviewer = Actor("platform", "test-admin", "Test Admin", "admin", True)

    async def work(db):
        category, jurisdiction = await taxonomy(db)
        _, data = law_pdf(word())
        document = (await upload(db, settings, data, mode="manual", categories=[category],
                                 jurisdiction=jurisdiction))["document"]
        worker = CorpusWorker(db, settings)

        async def settle():
            await worker.serve(watch=False)
            return await admin.document_detail(db, document["id"])

        detail = await settle()
        assert (detail["stage"], detail["status"]) == ("extraction", "needs_review")
        assert "approve_extraction" in detail["actions"]
        with pytest.raises(admin.Refused):
            await admin.document_action(db, document["id"], "approve_chunks", actor=reviewer)

        await admin.document_action(db, document["id"], "approve_extraction", actor=reviewer)
        detail = await settle()
        assert (detail["stage"], detail["status"]) == ("structure", "needs_review")

        structure = LegalStructureRepository(db)
        check = await structure.approval_check(detail["revision_id"])
        assert check["can_approve"], check["hard_blockers"]
        await structure.approve(detail["revision_id"], expected_content_sha256=check["content_sha256"],
                                reason="Compared with the source PDF.", acknowledge_findings=True, actor=reviewer)
        detail = await settle()
        # Chunks are built as soon as the text is approved, then wait to be looked at.
        assert (detail["stage"], detail["status"]) == ("chunks", "needs_review")
        assert detail["chunk_count"] and detail["embedded_count"] == 0

        await admin.document_action(db, document["id"], "rebuild_chunks", actor=reviewer)
        rebuilt = await settle()
        assert rebuilt["chunk_set_id"] != detail["chunk_set_id"] and rebuilt["status"] == "needs_review"

        await admin.document_action(db, document["id"], "approve_chunks", actor=reviewer)
        detail = await settle()
        assert (detail["stage"], detail["status"]) == ("publication", "ready")
        approvals = [e for e in detail["history"] if e["kind"] == "review" and e["status"] == "approve"]
        assert approvals[0]["actor"] == "Test Admin"

        # An unpublished title can still be corrected; its chunks are rebuilt with the new title.
        await admin.update_metadata(db, document["id"], {"title": "The Corrected Widgets Act, 2021"})
        detail = await settle()
        assert detail["title"] == "The Corrected Widgets Act, 2021"
        chunks = await admin.list_chunks(db, document["id"], limit=5, offset=0, query=None)
        assert chunks["chunks"] and all("Corrected Widgets" in chunk["prefix"] for chunk in chunks["chunks"])

        await admin.document_action(db, document["id"], "archive", actor=reviewer)
        assert (await admin.document_detail(db, document["id"]))["status"] == "archived"

    run(settings, work)


def test_a_failed_stage_is_recorded_and_can_be_retried(environment, monkeypatch):
    from app.corpus import admin, pipeline
    from app.corpus.worker import CorpusWorker
    from app.db.legal_corpus_models import ProcessingJob
    from app.services.legal_actor import Actor

    settings = environment
    reviewer = Actor("platform", "test-admin", "Test Admin", "admin", True)

    async def work(db):
        category, jurisdiction = await taxonomy(db)
        _, good = law_pdf(word())
        _, bad = law_pdf(word())
        batch = uuid4()
        healthy = (await upload(db, settings, good, mode="automatic", categories=[category],
                                jurisdiction=jurisdiction, batch=batch))["document"]
        broken = (await upload(db, settings, bad, mode="automatic", categories=[category],
                               jurisdiction=jurisdiction, batch=batch))["document"]

        def explode(texts, profile, batch_size=16, **_):
            if any(broken["title"] in value for value in texts):
                raise RuntimeError("encoder out of memory")
            return fake_vectors(texts, profile)

        monkeypatch.setattr(pipeline, "encode_texts", explode)
        worker = CorpusWorker(db, settings)
        await worker.serve(watch=False)
        # One document failing does not stop the other.
        assert (await admin.document_detail(db, healthy["id"]))["status"] == "ready"
        failed = await admin.document_detail(db, broken["id"])
        assert (failed["stage"], failed["status"]) == ("embeddings", "failed")
        assert "encoder out of memory" in failed["embed_error"] and "retry" in failed["actions"]
        async with db.session() as session:
            log = await admin.list_jobs(session, status="failed", task_type="embed", limit=50, offset=0)
        assert any(row["document_id"] == broken["id"] for row in log)

        monkeypatch.setattr(pipeline, "encode_texts", fake_vectors)
        await admin.document_action(db, broken["id"], "retry", actor=reviewer)
        await worker.serve(watch=False)
        assert (await admin.document_detail(db, broken["id"]))["status"] == "ready"
        async with db.session() as session:
            attempts = await session.scalar(text(
                "SELECT count(*) FROM job_attempts WHERE job_id = :id"), {"id": failed["embed_job_id"]})
            job = await session.scalar(select(ProcessingJob.status).where(ProcessingJob.id == failed["embed_job_id"]))
        assert attempts == 2 and job == "completed"

    run(settings, work)


def test_retrying_a_structural_chunk_failure_builds_a_new_revision(environment, monkeypatch):
    """A structure that cannot be chunked is parsed again; the old revision is never re-chunked."""
    from app.corpus import admin
    from app.corpus.worker import CorpusWorker
    from app.repositories.legal_chunk_repository import ChunkingError, LegalChunkRepository
    from app.services.legal_actor import Actor

    settings = environment
    reviewer = Actor("platform", "test-admin", "Test Admin", "admin", True)

    async def work(db):
        category, jurisdiction = await taxonomy(db)
        _, data = law_pdf(word())
        document = (await upload(db, settings, data, mode="automatic", categories=[category],
                                 jurisdiction=jurisdiction))["document"]
        build = LegalChunkRepository.build_for_revision
        refused = []

        async def unrooted(self, revision_id):
            # What a revision parsed before the division-reference fix does on every attempt.
            if not refused or revision_id in refused:
                refused.append(revision_id)
                raise ChunkingError("Operative provision f:0/p:aaa has no Section/Rule/Schedule root")
            return await build(self, revision_id)

        monkeypatch.setattr(LegalChunkRepository, "build_for_revision", unrooted)
        worker = CorpusWorker(db, settings)
        await worker.serve(watch=False)
        failed = await admin.document_detail(db, document["id"])
        assert (failed["stage"], failed["status"]) == ("chunks", "failed")
        assert admin.needs_new_structure(failed["chunk_error"])

        await admin.document_action(db, document["id"], "retry", actor=reviewer)
        await worker.serve(watch=False)
        ready = await admin.document_detail(db, document["id"])
        assert (ready["stage"], ready["status"]) == ("publication", "ready")
        assert ready["revision_id"] != failed["revision_id"] and len(refused) == 1

    run(settings, work)
