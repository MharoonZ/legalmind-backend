"""Durable jobs for the stages that used to be command-line scripts.

Extraction and structure already claim rows in ``processing_jobs`` with a
lease; chunking, embedding and publishing now use the same table, so every
stage has one status, one retry path and one attempt history.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from app.db.legal_corpus_models import JobAttempt, ProcessingJob
from app.db.session import Database

PIPELINE_TASKS = ("chunk", "embed", "publish")
# Failures of these kinds say nothing about the document, so the job is tried again.
_TRANSIENT = (OperationalError, InterfaceError, ConnectionError, TimeoutError, asyncio.TimeoutError)


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, _TRANSIENT):
        return True
    if isinstance(exc, DBAPIError):
        # Class 08 connection errors, 40 serialization/deadlock, 53 resources, 57 operator intervention.
        state = getattr(exc.orig, "sqlstate", None) or ""
        return exc.connection_invalidated or state[:2] in {"08", "40", "53", "57"}
    return False


@dataclass(frozen=True, slots=True)
class JobClaim:
    job_id: UUID
    attempt_id: UUID
    task_type: str
    revision_id: UUID | None
    payload: dict = field(default_factory=dict)


def _reset(job: ProcessingJob) -> None:
    job.status = "queued"
    job.progress_done = 0
    job.error_message = None
    job.lease_until = None
    job.started_at = None
    job.completed_at = None


async def enqueue(session, task_type: str, key: str, *, revision_id: UUID | None = None,
                  payload: dict | None = None, total: int | None = None,
                  restart: bool = False) -> ProcessingJob:
    """Create the job once. ``restart`` re-queues a finished one; a live job is left alone."""
    await session.execute(insert(ProcessingJob).values(
        id=uuid4(), task_type=task_type, target_revision_id=revision_id, idempotency_key=key,
        status="queued", progress_total=total, payload=payload or {},
    ).on_conflict_do_nothing(index_elements=[ProcessingJob.task_type, ProcessingJob.idempotency_key]))
    job = (await session.execute(select(ProcessingJob).where(
        ProcessingJob.task_type == task_type, ProcessingJob.idempotency_key == key,
    ).with_for_update())).scalar_one()
    if restart and job.status in {"failed", "completed", "cancelled"}:
        _reset(job)
        job.progress_total = total
        if payload is not None:
            job.payload = payload
    return job


async def claim(db: Database, *, worker_id: str, lease_seconds: int,
                task_types: tuple[str, ...] = PIPELINE_TASKS) -> JobClaim | None:
    """Lock one queued job, or one whose worker stopped renewing its lease."""
    now = datetime.now(UTC)
    async with db.session() as session, session.begin():
        job = (await session.execute(select(ProcessingJob).where(
            ProcessingJob.task_type.in_(task_types),
            or_(ProcessingJob.status == "queued", and_(
                ProcessingJob.status == "running",
                or_(ProcessingJob.lease_until < now, ProcessingJob.lease_until.is_(None)),
            )),
        ).order_by(ProcessingJob.created_at).limit(1).with_for_update(skip_locked=True))).scalar_one_or_none()
        if job is None:
            return None
        previous = (await session.execute(select(JobAttempt).where(JobAttempt.job_id == job.id)
                    .order_by(JobAttempt.attempt_number.desc()).limit(1))).scalar_one_or_none()
        if previous is not None and previous.status == "running":
            previous.status = "failed"
            previous.error_message = "Worker lease expired; a new attempt took over."
            previous.completed_at = now
        attempt = JobAttempt(id=uuid4(), job_id=job.id,
                             attempt_number=(previous.attempt_number if previous else 0) + 1,
                             worker_id=worker_id, status="running", started_at=now, heartbeat_at=now)
        session.add(attempt)
        job.status = "running"
        job.started_at = now
        job.completed_at = None
        job.error_message = None
        job.progress_done = 0
        job.lease_until = now + timedelta(seconds=lease_seconds)
        await session.flush()
        return JobClaim(job.id, attempt.id, job.task_type, job.target_revision_id, dict(job.payload or {}))


async def _owned(session, job_claim: JobClaim):
    job = (await session.execute(select(ProcessingJob).where(
        ProcessingJob.id == job_claim.job_id).with_for_update())).scalar_one()
    attempt = await session.get(JobAttempt, job_claim.attempt_id)
    live = job.status == "running" and attempt is not None and attempt.status == "running"
    return job, attempt, live


class StaleClaim(Exception):
    """Another attempt owns this job now."""


async def heartbeat(db: Database, job_claim: JobClaim, *, done: int, total: int | None,
                    lease_seconds: int) -> None:
    now = datetime.now(UTC)
    async with db.session() as session, session.begin():
        job, attempt, live = await _owned(session, job_claim)
        if not live:
            raise StaleClaim("The job is no longer owned by this attempt.")
        job.progress_total = total
        job.progress_done = min(done, total) if total is not None else done
        job.lease_until = now + timedelta(seconds=lease_seconds)
        attempt.heartbeat_at = now


async def complete(db: Database, job_claim: JobClaim, *, result: dict | None = None) -> None:
    now = datetime.now(UTC)
    async with db.session() as session, session.begin():
        job, attempt, live = await _owned(session, job_claim)
        if not live:
            raise StaleClaim("The job is no longer owned by this attempt.")
        if result:
            job.payload = {**(job.payload or {}), "result": result}
        if job.progress_total is not None:
            job.progress_done = job.progress_total
        job.status = "completed"
        job.lease_until = None
        job.completed_at = now
        attempt.status = "completed"
        attempt.heartbeat_at = now
        attempt.completed_at = now


async def fail(db: Database, job_claim: JobClaim, message: str) -> None:
    now = datetime.now(UTC)
    async with db.session() as session, session.begin():
        job, attempt, live = await _owned(session, job_claim)
        if not live:
            return
        job.status = "failed"
        job.error_message = message[:2000]
        job.lease_until = None
        job.completed_at = now
        attempt.status = "failed"
        attempt.error_message = message[:2000]
        attempt.completed_at = now


async def retry_transient(db: Database, job_id: UUID, exc: BaseException, *, max_attempts: int) -> bool:
    """Queue a failed job again when the failure was not about the document itself."""
    if not is_transient(exc) or max_attempts < 2:
        return False
    async with db.session() as session, session.begin():
        job = (await session.execute(select(ProcessingJob).where(
            ProcessingJob.id == job_id).with_for_update())).scalar_one_or_none()
        if job is None or job.status != "failed":
            return False
        attempts = await session.scalar(select(func.count(JobAttempt.id)).where(JobAttempt.job_id == job_id))
        if attempts >= max_attempts:
            return False
        _reset(job)
        return True


async def requeue(session, job: ProcessingJob) -> bool:
    """An administrator's retry of a job that is not currently running."""
    if job.status not in {"failed", "cancelled", "completed"}:
        return False
    _reset(job)
    return True
