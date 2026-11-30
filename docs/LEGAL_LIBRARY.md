# Legal library: admin-managed document ingestion

An administrator uploads law PDFs in the web portal, follows each one through
processing, reviews or retries any stage, and publishes. No backend script or
SQL is needed for day-to-day ingestion. This document describes how that is
built on the existing pipeline; the stages themselves are described in
[ARCHITECTURE.md](ARCHITECTURE.md).

## What changed, in one table

| Stage | Before | Now |
|---|---|---|
| Upload | Loopback-only form; title, citation key, edition key, category slug and jurisdiction typed by hand for each PDF | `POST /platform/admin/corpus/uploads` for signed-in administrators; one request per file; title, type and keys are suggested from the PDF; duplicates are detected by SHA-256 |
| Page extraction | `python -m app.workers.legal_extract --watch` | The library worker, started with the API |
| Extraction review | Local inspector; corrections as hand-written JSON manifests passed on the command line | Portal: original page beside extracted text; mark blank, confirm a glyph, correct characters. Corrections are stored on the extraction job and applied by the same extractor code |
| Legal structure | `POST …/revisions`, then `python -m app.workers.legal_structure` | Started on approval of the extraction (manual) or automatically; parsed by the worker |
| Structure approval | Local inspector or `approve_latest_legal_revisions.py --apply`, recorded against an unverified local identity | Portal, recorded against the administrator's account. Automatic mode approves only a clean audit |
| Chunks | `python -m scripts.pipeline.build_legal_chunks` | `chunk` job, queued when a revision is approved |
| Keyword index | Generated column, built with the chunks | Unchanged; the portal shows coverage and lets the administrator test it |
| Embeddings | `python -m scripts.pipeline.build_legal_embeddings` | `embed` job per revision, with progress |
| Publication | `manage_publications plan`, `validate`, `create`, `activate` with a manifest file | `publish` job: what is live now, plus the selected laws, validated, sealed and activated |
| Serving | API re-reads the active publication every 60 s | Unchanged, and refreshed at once after an in-process publish |

The command-line scripts and the `/local-admin` routes still work and write the
same records.

## Design

**No second pipeline.** Every stage calls the function its script calls:
`legal_extract.process_one`, `legal_structure.process_one`,
`LegalChunkRepository.build_for_revision`, the embedding loop of
`build_legal_embeddings.py`, and `PublicationRepository.create` / `activate`.
Publication validation, the snapshot loader, retrieval and `/ask` are untouched.

**Status is derived, not stored.** `app/corpus/state.py` computes each
document's stage and status in SQL from the rows the stages already write
(extraction jobs, extractions, revisions, chunk sets, vectors, the active
publication). It cannot drift from reality, and the laws ingested before the
portal existed appear with their true state without a backfill.

| Status | Meaning |
|---|---|
| `queued`, `processing` | A stage is waiting for, or held by, the worker |
| `needs_review` | A person has to decide: approve an extraction, a structure or chunks, or confirm a guessed title |
| `failed` | The stage's job failed; the error is shown and the stage can be retried |
| `ready` | Chunked, keyword-indexed and fully embedded; not in the live publication |
| `published` | This revision's chunk set is in the active publication |
| `archived` | Hidden by an administrator; never published |

A document is one legal edition (`legal_versions`). A published law that is
being reprocessed keeps `published = true` while its new revision moves through
the stages; the live revision keeps serving until the new one is published.

**One job table.** `processing_jobs` already held `extract` and `structure`
jobs with leases and attempt history. `chunk`, `embed` and `publish` are added
to it, so every stage shares one status, one retry path and one log.

**One worker.** `app/corpus/worker.py` drains every queue, later stages first,
so documents finish instead of piling up half-processed. After each job it asks
which documents can move without a person and starts their next stage.

## Modes

| | Automatic | Manual review |
|---|---|---|
| After extraction | Continues if every page was read; otherwise waits | Waits for "Approve extraction" |
| After structure | Approves if the saved audit has no error, no page needs review and nothing blocks approval; otherwise waits and records why | Waits for "Approve structure" |
| After chunking | Continues | Waits for "Approve chunks" |
| Publication | Always an administrator's decision | Always an administrator's decision |

`CORPUS_AUTO_APPROVE` sets how strict automatic approval is: `warnings`
(default; warning-level findings are tolerated and counted), `strict` (no
findings at all) or `off` (every law waits for a person). An automatic approval
is recorded as a review event by the actor "Automatic pipeline".

In both modes chunking waits while a title was only guessed from the file name
(`legal_versions.metadata_confirmed = false`), because the title opens every
chunk and appears in every citation.

## Database

Migration `20261201_24_corpus_admin.py`. No new tables.

| Change | Why |
|---|---|
| `processing_jobs.task_type` also allows `chunk`, `embed`, `publish` | The three stages that were scripts become durable jobs |
| `processing_jobs.payload` (JSONB) | Input that is not a row: reviewed page corrections for an extraction, the manifest of a publication, the outcome of an automatic review |
| `processing_jobs`: a `publish` job has no target; other jobs still have exactly one | A publication covers the whole library |
| `legal_versions.pipeline_mode` | `automatic` or `manual`; existing rows are `manual` |
| `legal_versions.metadata_confirmed` | False while the title is a file-name guess |
| `legal_versions.ingest_batch_id` | Groups the files of one bulk upload |
| `legal_versions.archived_at` | Hides a document without deleting anything |
| `categories.description` | Shown to administrators assigning categories |
| Three indexes on `processing_jobs`, one on `legal_versions` | Queue claims and per-document job lookups |

Categories were already rows (`categories`, `instrument_categories`), so a new
legal domain is a row, not a code change. Decisions use the existing
`app_users` and `review_events`; a platform administrator is mapped to an
`app_users` row with `auth_provider = 'platform'`. Admin actions are also
written to `platform_audit` with a `corpus_` prefix.

### How the tables connect

```
jurisdictions ─< legal_instruments >─ instrument_categories ─ categories
                      │
                 legal_versions (edition = one library document)
                      │
        legal_file_assignments ─ legal_files (PDF on disk, by SHA-256)
                                      │
                          file_extractions ─< file_pages ─< file_blocks
                                      │
   corpus_revisions ─< revision_sources (which extraction a revision was parsed from)
        │   └─< provisions ─< provision_spans (provision text → page, block, characters)
        │
   chunk_sets ─< legal_chunks (search_vector) ─< legal_chunk_provisions (chunk → provision span)
                      └─< legal_chunk_embeddings (per embedding profile)
        │
   publication_items >─ corpus_publications (one is active)

   processing_jobs ─< job_attempts          review_events (page and revision decisions)
```

## Reliability

- **Independent documents.** Each file is its own upload request and its own
  chain of jobs. A failure is recorded on that document's job and nothing else stops.
- **Duplicates.** A PDF is stored under its SHA-256; uploading the same bytes
  again returns the existing document. A different PDF of a law that is already
  in the library becomes another edition of that law.
- **Idempotent stages.** Job keys are unique per target, chunk sets are unique
  per revision and configuration, vectors per chunk and profile, publication
  items per law. Running a stage twice cannot duplicate its output.
- **Interrupted work.** A job is held under a lease that the worker renews. If
  the worker stops, the job is released on shutdown or reclaimed when the lease
  expires, and a new attempt is recorded.
- **Automatic retries.** A job that fails for a reason unrelated to the document
  (lost connection, timeout, serialization failure, a busy publication lock) is
  queued again, up to `CORPUS_JOB_MAX_ATTEMPTS`. Anything else waits for an
  administrator's Retry.
- **Published text never changes underneath a publication.** A published
  title cannot be edited, published chunks cannot be regenerated, and vectors in
  the live publication cannot be deleted. The way to change a published law is a
  new revision, which is then published.
- **Publishing is all or nothing.** The existing validator rebuilds every chunk
  from its approved source spans and audits the vectors before sealing. If it
  fails, the previous publication stays live and the job shows the reason.

## Running it

```
alembic upgrade head            # applies 20261201_24
uvicorn app.main:app            # the worker starts with the API (CORPUS_WORKER=inline)
```

| Setting | Default | Meaning |
|---|---|---|
| `CORPUS_WORKER` | `inline` | `inline`: a thread of the API process. `external`: run `python -m app.corpus.worker --watch` beside the API. `off`: nothing is processed here |
| `CORPUS_WORKER_POLL_SECONDS` | 5 | Idle wait between queue checks |
| `CORPUS_AUTO_APPROVE` | `warnings` | See Modes |
| `CORPUS_JOB_MAX_ATTEMPTS` | 3 | Attempts before a transient failure is final |
| `CORPUS_EMBED_BATCH_SIZE` | 4 | Passages per encoder pass |

The upload size and page limits are the existing `LEGAL_UPLOAD_MAX_SIZE_BYTES`
and `LEGAL_UPLOAD_MAX_PAGES`.

Things to know before a large ingestion:

- **PDFs live on the API server's disk** (`LEGAL_UPLOAD_DIR`), as before. Page
  previews, re-extraction and the worker all read them, so in a container this
  directory must be a persistent volume shared by the API and any external worker.
- **The inline worker shares the embedding model with `/ask`.** Encoding holds
  the model for one small batch at a time, so a question asked during a large
  embedding run may fall back to keyword-only retrieval for that request (the
  existing three-second limit). For hundreds of documents on a CPU host, run
  the worker as a separate process (`CORPUS_WORKER=external`) or ingest off-peak.
- **An external worker cannot push a refresh** to the API; the API picks up a
  new publication on its own timer (`PUBLICATION_REFRESH_SECONDS`, 60 s).
- **Several API processes** each start an inline worker. That is safe (jobs are
  claimed with `SKIP LOCKED`), but each loads the embedding model.
- **OCR** needs Tesseract language data at `LEGAL_OCR_TESSDATA_DIR`, as before.
- **Publishing validates the whole library** inside one transaction with a
  120-second statement limit. That is comfortable for hundreds of laws; for
  several thousand it will need to become incremental (validate only what changed).
- **The structure parser is written for statutes** (Acts, Ordinances, Rules,
  Regulations in any legal field). Judgments and other free-form documents will
  parse poorly and stop at review.

## API

All under `/platform/admin/corpus`, administrator session required (cookie,
CSRF header and the platform rate limit apply).

| Route | Purpose |
|---|---|
| `GET /overview` | Dashboard counts, queue, worker state, live publication, recent jobs, failures, bulk uploads |
| `GET /documents`, `GET /documents/{id}` | List with filters; one document with files, revisions, history and the actions allowed now |
| `POST /uploads` | Store and register one PDF |
| `POST /documents/{id}/metadata` | Title, type, categories, dates, source, mode |
| `POST /documents/{id}/action`, `POST /documents/bulk` | approve_extraction, rebuild_structure, reextract, approve_chunks, rebuild_chunks, rebuild_embeddings, retry, confirm_metadata, set_mode, archive, restore |
| `GET /extractions/{id}/pages[/{n}]`, `GET /files/{id}/pages/{n}/preview` | Extracted text and the original page image |
| `POST /extractions/{id}/pages/{n}/review` | mark_blank, correct, confirm_glyph |
| `GET /revisions/{id}`, `GET …/provisions/{id}` | Parsed structure with the approval check |
| `POST /revisions/{id}/approve`, `…/reject` | Structure decisions |
| `GET /documents/{id}/chunks` | Chunks, keyword-index coverage and test search, embedding coverage |
| `GET/POST /categories`, `POST /categories/{id}[/delete]`, `POST /jurisdictions` | Taxonomy |
| `GET/POST /publications`, `POST /publications/{id}/activate` | Publish or unpublish laws; switch back to an earlier publication |
| `GET /jobs`, `POST /jobs/{id}/retry` | Activity and error log |

## Tests

- `tests/test_corpus_admin.py`: title detection, automatic-approval rules,
  allowed actions, transient-failure classification. No database.
- `tests/test_corpus_pipeline_postgres.py`: upload to publication on a real
  PostgreSQL (automatic mode, manual mode with every gate, a failed stage and
  its retry, duplicate upload, title correction, archive). It writes data, so
  it runs only when `LEGALMIND_TEST_DATABASE_URL` names a disposable database.
