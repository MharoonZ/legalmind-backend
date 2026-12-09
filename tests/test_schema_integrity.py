"""Rules added by the schema review (migration 20261208_25)."""
import asyncio
import os
from uuid import uuid4

import pytest

import app.db.legal_corpus_models  # noqa: F401 - registers the tables
import app.platform.models  # noqa: F401
from app.db.base import Base

URL = os.environ.get("LEGALMIND_TEST_DATABASE_URL", "")


def _foreign_keys(table):
    return {(tuple(e.parent.name for e in fk.elements), fk.referred_table.name)
            for fk in Base.metadata.tables[table].foreign_key_constraints}


def test_models_declare_the_reviewed_constraints():
    pair = ("conversation_id", "user_id", "wakeel_id")
    assert (pair, "platform_conversations") in _foreign_keys("platform_hiring_requests")
    assert (pair, "platform_conversations") in _foreign_keys("platform_relationships")
    assert (("hiring_request_id",), "platform_hiring_requests") in _foreign_keys("platform_relationships")
    checks = {c.name for c in Base.metadata.tables["platform_attachments"].constraints}
    assert "ck_platform_attachments_one_parent" in checks
    uniques = {c.name for c in Base.metadata.tables["legal_chunk_provisions"].constraints}
    assert "uq_legal_chunk_provisions_chunk_ordinal" not in uniques


def test_consolidated_tables_are_gone_and_their_rules_remain():
    tables = Base.metadata.tables
    assert not {"platform_reviews", "platform_reset_tokens", "instrument_relations"} & set(tables)
    ratings = {c.name for c in tables["platform_ratings"].constraints}
    assert {"ck_platform_ratings_one_subject", "uq_platform_ratings_author_agreement"} <= ratings
    assert "ck_platform_otp_challenges_reset_token" in {c.name for c in tables["platform_otp_challenges"].constraints}
    assert (("relationship_id", "user_id"), "platform_relationships") in _foreign_keys("platform_cases")


@pytest.mark.skipif(not URL, reason="LEGALMIND_TEST_DATABASE_URL is not set")
def test_the_database_refuses_rows_that_break_them():
    import asyncpg

    request = ("INSERT INTO platform_hiring_requests (id, created_at, user_id, wakeel_id, conversation_id, category, "
               "requirements, description, communication, notes, status, response_reason, updated_at) "
               "VALUES ($1, now(), $2, $3, $4, 'c', 'r', 'd', 'chat', '', 'PENDING', '', now())")

    async def main():
        db = await asyncpg.connect(URL)
        outer = db.transaction()
        await outer.start()
        try:
            client, wakeel, other, thread = (uuid4() for _ in range(4))
            for account in (client, wakeel, other):
                await db.execute(
                    "INSERT INTO platform_accounts (id, created_at, email, password_hash, name, role, active, city, "
                    "email_preferences) VALUES ($1, now(), $2, 'x', 'n', 'user', true, '', '{}')",
                    account, f"{account}@example.test")
            await db.execute("INSERT INTO platform_conversations (id, created_at, user_id, wakeel_id, updated_at) "
                             "VALUES ($1, now(), $2, $3, now())", thread, client, wakeel)
            await db.execute(request, uuid4(), client, wakeel, thread)
            refused = (
                # a request whose client is not the client of its conversation
                (request, (uuid4(), other, wakeel, thread)),
                # an engagement that names a request which does not exist
                ("INSERT INTO platform_relationships (id, created_at, user_id, wakeel_id, hiring_request_id, "
                 "conversation_id, status, termination_reason, termination_note, updated_at) "
                 "VALUES ($1, now(), $2, $3, $4, $5, 'ACTIVE', '', '', now())",
                 (uuid4(), client, wakeel, uuid4(), thread)),
                # a stored file with no parent at all
                ("INSERT INTO platform_attachments (id, created_at, uploader_id, filename, content_type, content, "
                 "title, kind, description, size) VALUES ($1, now(), $2, 'a.pdf', 'application/pdf', 'x', 'a', "
                 "'other', '', 1)", (uuid4(), client)),
            )
            for statement, values in refused:
                with pytest.raises(asyncpg.IntegrityConstraintViolationError):
                    async with db.transaction():
                        await db.execute(statement, *values)
        finally:
            await outer.rollback()
            await db.close()

    asyncio.run(main())
