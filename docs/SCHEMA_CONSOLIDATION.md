# Schema consolidation (migration 20261209_26)

The database had 73 tables. Every one was reviewed for whether it could be removed or merged
without weakening the design. Three could; the database now has 70. This note records the
decision for every table, so the question does not have to be asked again.

## What changed

| Change | Why |
|---|---|
| `platform_reviews` folded into `platform_ratings` | Both stored a 1 to 5 score and a comment by one account about another. They differed only in what the feedback was about (an agreement, or a case or engagement). `platform_ratings` now has `agreement_id`, and exactly one of `case_id`, `relationship_id`, `agreement_id` is set. |
| `platform_reset_tokens` folded into `platform_otp_challenges` | A reset token exists only because a recovery code was verified, and an account has one recovery at a time. Two tables allowed a token with no recovery behind it. The challenge row now carries `reset_token_hash` and `reset_expires_at`. |
| `instrument_relations` dropped | No code ever read or wrote it and it was empty. The migration refuses to run if it holds a row. |
| `platform_cases` tied to its engagement's client | A case opened inside an engagement repeats the client. A foreign key on `(relationship_id, user_id)` now keeps the copy correct. |

No API request or response changed: the generated OpenAPI document is identical before and
after (110 paths, 122 operations). The frontend therefore needs no change.

The migration carries every row over and has a full downgrade. One caveat: an account can
hold one reset token, so if an account had several, only the newest is kept. Older ones had
already been superseded.

Also fixed on this branch: five queries compared a UUID column with an empty string, which
PostgreSQL rejects. `GET /documents`, the engagement page and the admin dispute page failed
when the list they filtered by was empty. SQLite, which the tests used, accepted it.

## Tables kept, and why

**Accounts and access (9).** `platform_accounts`, `platform_wakeels`, `platform_sessions`,
`platform_socket_tickets`, `platform_otp_challenges`, `platform_rate_buckets`,
`platform_notifications`, `platform_mail_outbox`, `platform_audit`.
`platform_wakeels` stays separate because only lawyers have a profile; merging it would put
ten always-empty columns on every other account. Sessions and socket tickets have different
lifetimes and a session has many tickets. Notifications, the mail queue and the audit log
record three different things with different readers.

**Legal question answering (6).** `platform_chats`, `platform_chat_messages`, `qa_runs`,
`retrieval_hits`, `answer_claims`, `answer_evidence`. The four audit tables are one-to-many
at each step (a run has many hits and many claims; a claim has many quotations). They are
empty only because `QA_RECORD_RUNS` is off.

**Contract uploads (5).** `documents`, `document_versions`, `contract_pages`,
`contract_clauses`, `contract_clause_spans`. A standard document, version, page, clause
chain. The feature is unfinished; the structure is sound.

**Consultation and engagements (4).** `platform_conversations`, `platform_messages`,
`platform_hiring_requests`, `platform_relationships`. A thread outlives requests and
engagements, and a pair can have several of each over time, so none can absorb another.

**Case records (6).** `platform_cases`, `platform_case_updates`, `platform_case_fees`,
`platform_case_payments`, `platform_case_deadlines`, `platform_attachments`. Each child is a
separate one-to-many list with its own lifecycle.

**Agreements and feedback (10).** `platform_agreements`, `platform_agreement_versions`,
`platform_agreement_events`, `platform_agreement_parties`, `platform_acceptances`,
`platform_agreement_drafts`, `platform_preparations`, `platform_case_agreements`,
`platform_ratings`, `platform_reports`. Versions, events, parties and signatures are each
one-to-many. `platform_preparations` exists before any agreement does, and
`platform_agreement_drafts` holds unsent work, so neither can live in `platform_agreements`
without rows that are not yet agreements. `platform_case_agreements` is a many-to-many link.

**Legal sources and extraction (12).** `app_users`, `jurisdictions`, `categories`,
`legal_instruments`, `instrument_categories`, `legal_versions`, `legal_files`,
`legal_file_assignments`, `file_extractions`, `file_pages`, `file_blocks`, `review_events`.
`app_users` is not merged into `platform_accounts` because two of its four identities are
not people who can sign in (`system`, `local_development`); merging would need fake accounts.

**Reviewed legal structure (8).** `corpus_revisions`, `revision_sources`, `provisions`,
`provision_spans`, `source_note_marker_links`, `provision_references`,
`instrument_relation_candidates`, `revision_block_coverage`. These are the chain that lets an
answer cite a page. `provision_references` and `instrument_relation_candidates` both describe
links to other laws but at different levels (a printed reference; a proposed relation with
its evidence span), and both are shown in the review screens.

**Search index, publication and jobs (9).** `chunk_sets`, `legal_chunks`,
`legal_chunk_provisions`, `embedding_profiles`, `legal_chunk_embeddings`,
`corpus_publications`, `publication_items`, `processing_jobs`, `job_attempts`.

**System (1).** `alembic_version`.

## Normalization

Fourteen tables repeat a parent's key (for example `legal_chunks.revision_id`). That breaks
second or third normal form on paper. It is deliberate: the repeated column is what lets a
composite foreign key guarantee that, say, a passage and its provision belong to the same
revision. Removing the columns would remove the guarantee, so they stay. Every such copy is
enforced by the database. Full detail is in the normalization report.
