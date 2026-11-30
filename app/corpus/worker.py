"""One worker for the whole pipeline: extraction, structure, chunks, embeddings, publication.

Inside the API it runs on its own thread with its own event loop and database
pool, so reading a PDF or encoding passages never stalls a request:

    CORPUS_WORKER=inline      (default) started with the API
    CORPUS_WORKER=external    run `python -m app.corpus.worker --watch` beside the API
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import threading
import time
from collections.abc import Awaitable, Callable

from app.core.config import Settings, get_settings
from app.corpus.pipeline import Pipeline
from app.db.session import Database
from app.repositories.legal_extraction_repository import LegalExtractionRepository
from app.repositories.legal_structure_repository import LegalStructureRepository
from app.services.legal_extraction import ExtractionConfig
from app.workers import legal_extract, legal_structure
from app.workers.runner import run_until_stopped

logger = logging.getLogger(__name__)

_ADVANCE_EVERY_SECONDS = 30.0
_MAX_BACKOFF_SECONDS = 60.0


class CorpusWorker:
    def __init__(self, db: Database, settings: Settings, *,
                 on_published: Callable[[], Awaitable[None]] | None = None) -> None:
        self.db = db
        self.settings = settings
        self.pipeline = Pipeline(db, settings, on_published=on_published)
        self.extraction = LegalExtractionRepository(db)
        self.structure = LegalStructureRepository(db)
        self.config = ExtractionConfig(tessdata_dir=settings.legal_ocr_tessdata_dir,
                                       languages=settings.legal_ocr_languages, dpi=settings.legal_ocr_dpi)
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}"
        self.wake = asyncio.Event()
        self.last_seen = 0.0
        self._advanced = 0.0
        self._moved = False

    async def step(self) -> bool:
        """Do one unit of work. Later stages go first so documents finish instead of piling up."""
        self.last_seen = time.time()
        settings = self.settings
        lease, attempts = settings.legal_worker_lease_seconds, settings.corpus_job_max_attempts
        worked = await self.pipeline.run_one(worker_id=self.worker_id)
        if not worked:
            worked = await legal_structure.process_one(self.structure, lease_seconds=lease, max_attempts=attempts)
        if not worked:
            worked = await legal_extract.process_one(
                self.extraction, upload_dir=settings.legal_upload_dir, config=self.config,
                lease_seconds=lease, max_attempts=attempts)
        woken = self.wake.is_set()
        self.wake.clear()
        if worked or woken or self._moved or time.monotonic() - self._advanced >= _ADVANCE_EVERY_SECONDS:
            self._advanced = time.monotonic()
            # A step that moved a document may have unlocked its next one (approve, then chunk).
            self._moved = bool(await self.pipeline.advance())
            worked = worked or self._moved
        return worked

    async def _idle(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.wake.wait(), seconds)
        except TimeoutError:
            pass

    async def serve(self, *, watch: bool = True) -> None:
        poll = self.settings.corpus_worker_poll_seconds
        failures = 0
        self._advanced = 0.0        # look for documents to move as soon as serving starts
        while True:
            try:
                worked = await self.step()
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep serving through database or network trouble
                failures += 1
                delay = min(_MAX_BACKOFF_SECONDS, poll * 2 ** min(failures, 6))
                logger.warning("corpus_worker_iteration_failed error=%s retry_in=%.0fs", type(exc).__name__, delay,
                               exc_info=failures == 1)
                if not watch:
                    raise
                await self._idle(delay)
                continue
            if not worked:
                if not watch:
                    return
                await self._idle(poll)


class InlineWorker:
    """Runs a CorpusWorker on a daemon thread of the API process."""

    def __init__(self, settings: Settings, *, refresh_index: Callable[[], Awaitable[None]] | None = None) -> None:
        self.settings = settings
        self._refresh_index = refresh_index
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._worker: CorpusWorker | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def last_seen(self) -> float:
        return self._worker.last_seen if self._worker else 0.0

    def start(self) -> None:
        self._main_loop = asyncio.get_running_loop()
        self._thread = threading.Thread(target=self._run, name="corpus-worker", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("corpus_worker_stopped_unexpectedly")

    async def _published(self) -> None:
        """Ask the API's own loop to load the new publication at once."""
        if self._refresh_index is None or self._main_loop is None:
            return
        future = asyncio.run_coroutine_threadsafe(self._refresh_index(), self._main_loop)
        await asyncio.wrap_future(future)

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        db = Database(self.settings)
        try:
            self._worker = CorpusWorker(db, self.settings, on_published=self._published)
            logger.info("corpus_worker_started mode=inline")
            await self._worker.serve(watch=True)
        finally:
            await db.dispose()

    def wake(self) -> None:
        """Called after an admin action so new work starts without waiting for the poll."""
        if self._loop is not None and self._worker is not None and self.running:
            self._loop.call_soon_threadsafe(self._worker.wake.set)

    async def stop(self) -> None:
        if self._loop is not None and self._task is not None and self.running:
            self._loop.call_soon_threadsafe(self._task.cancel)
            await asyncio.to_thread(self._thread.join, 15)


async def _main(*, watch: bool) -> None:
    settings = get_settings()
    db = Database(settings)
    try:
        if not await db.connect():
            raise RuntimeError("Cannot process the legal library while the database is unavailable.")
        await CorpusWorker(db, settings).serve(watch=watch)
    finally:
        await db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Process queued legal-library jobs of every stage")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Drain the queues, then exit (default)")
    mode.add_argument("--watch", action="store_true", help="Keep polling for queued jobs")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run_until_stopped(lambda: _main(watch=args.watch))


if __name__ == "__main__":
    main()
