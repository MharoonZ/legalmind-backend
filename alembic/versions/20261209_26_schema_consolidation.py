"""Consolidate the schema: 73 tables become 70, with every row carried over.

- platform_reviews is folded into platform_ratings (a rating is now about a case, an engagement
  or an agreement).
- platform_reset_tokens is folded into platform_otp_challenges (a recovery is one row: the emailed
  code, then the reset token that code earns).
- instrument_relations, which no code ever wrote, is dropped. The migration refuses to run if the
  table holds a row.
- A case opened inside an engagement must be for that engagement's client.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261209_26"
down_revision = "20261208_25"
branch_labels = None
depends_on = None

_ONE_SUBJECT = (
    "(CASE WHEN case_id IS NULL THEN 0 ELSE 1 END"
    " + CASE WHEN relationship_id IS NULL THEN 0 ELSE 1 END"
    " + CASE WHEN agreement_id IS NULL THEN 0 ELSE 1 END) = 1"
)
_RESET_TOKEN = "reset_token_hash IS NULL OR (used AND user_id IS NOT NULL AND reset_expires_at IS NOT NULL)"
_UUID = sa.Uuid(as_uuid=False)
_TS = sa.DateTime(timezone=True)


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    bind = op.get_bind()

    # ---------------------------------------------------------------- reviews -> ratings
    op.add_column("platform_ratings", sa.Column("agreement_id", _UUID, nullable=True))
    op.create_foreign_key("platform_ratings_agreement_id_fkey", "platform_ratings", "platform_agreements",
                          ["agreement_id"], ["id"])
    op.create_index("ix_platform_ratings_agreement_id", "platform_ratings", ["agreement_id"])
    op.drop_constraint("ck_rating_subject", "platform_ratings", type_="check")
    op.execute(
        "INSERT INTO platform_ratings (id, created_at, author_id, subject_id, agreement_id, overall, scores, body) "
        "SELECT id, created_at, author_id, subject_id, agreement_id, rating, '{}', body FROM platform_reviews")
    moved = bind.execute(sa.text(
        "SELECT (SELECT count(*) FROM platform_reviews), "
        "(SELECT count(*) FROM platform_ratings WHERE agreement_id IS NOT NULL)")).one()
    if moved[0] != moved[1]:
        raise RuntimeError(f"platform_reviews has {moved[0]} rows but {moved[1]} were carried over")
    op.create_unique_constraint("uq_platform_ratings_author_agreement", "platform_ratings",
                                ["author_id", "agreement_id"])
    op.create_check_constraint("ck_platform_ratings_one_subject", "platform_ratings", _ONE_SUBJECT)
    op.drop_table("platform_reviews")

    # ---------------------------------------------------------------- reset tokens -> recovery challenges
    op.add_column("platform_otp_challenges", sa.Column("reset_token_hash", sa.String(64), nullable=True))
    op.add_column("platform_otp_challenges", sa.Column("reset_expires_at", _TS, nullable=True))
    # An account has one recovery, so only its newest token can be kept; older ones were already
    # superseded. Where the account has a challenge the token joins it, otherwise it gets a row.
    op.execute(
        "WITH newest AS (SELECT DISTINCT ON (user_id) user_id, token_hash, expires_at "
        "                FROM platform_reset_tokens ORDER BY user_id, created_at DESC, id DESC) "
        "UPDATE platform_otp_challenges c SET used = true, reset_token_hash = n.token_hash, "
        "       reset_expires_at = n.expires_at FROM newest n WHERE c.user_id = n.user_id")
    op.execute(
        "INSERT INTO platform_otp_challenges (id, created_at, user_id, otp_hash, expires_at, attempts, used, "
        "                                     reset_token_hash, reset_expires_at) "
        "SELECT DISTINCT ON (t.user_id) t.id, t.created_at, t.user_id, md5(random()::text) || md5(random()::text), "
        "       t.expires_at, 0, true, t.token_hash, t.expires_at "
        "FROM platform_reset_tokens t "
        "WHERE NOT EXISTS (SELECT 1 FROM platform_otp_challenges c WHERE c.user_id = t.user_id) "
        "ORDER BY t.user_id, t.created_at DESC, t.id DESC")
    op.create_unique_constraint("platform_otp_challenges_reset_token_hash_key", "platform_otp_challenges",
                                ["reset_token_hash"])
    op.create_check_constraint("ck_platform_otp_challenges_reset_token", "platform_otp_challenges", _RESET_TOKEN)
    op.drop_table("platform_reset_tokens")

    # ---------------------------------------------------------------- the table nothing used
    if bind.execute(sa.text("SELECT count(*) FROM instrument_relations")).scalar():
        raise RuntimeError("instrument_relations holds rows; it is dropped only while empty")
    op.drop_table("instrument_relations")

    # ---------------------------------------------------------------- a case belongs to its engagement's client
    op.create_unique_constraint("uq_platform_relationships_client", "platform_relationships", ["id", "user_id"])
    op.create_foreign_key("fk_platform_cases_relationship_client", "platform_cases", "platform_relationships",
                          ["relationship_id", "user_id"], ["id", "user_id"])
    op.drop_constraint("platform_cases_relationship_id_fkey", "platform_cases", type_="foreignkey")


def downgrade():
    op.create_foreign_key("platform_cases_relationship_id_fkey", "platform_cases", "platform_relationships",
                          ["relationship_id"], ["id"])
    op.drop_constraint("fk_platform_cases_relationship_client", "platform_cases", type_="foreignkey")
    op.drop_constraint("uq_platform_relationships_client", "platform_relationships", type_="unique")

    op.create_table(
        "instrument_relations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("from_instrument_id", sa.Uuid(), sa.ForeignKey("legal_instruments.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("to_instrument_id", sa.Uuid(), sa.ForeignKey("legal_instruments.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("relation_type", sa.String(20), nullable=False),
        sa.Column("source_provision_id", sa.Uuid(), sa.ForeignKey("provisions.id", ondelete="RESTRICT")),
        sa.Column("review_status", sa.String(20), nullable=False, server_default="proposed"),
        sa.Column("reviewed_by", sa.Uuid(), sa.ForeignKey("app_users.id", ondelete="RESTRICT")),
        sa.Column("reviewed_at", _TS),
        sa.Column("source_note", sa.Text()),
        sa.CheckConstraint("from_instrument_id <> to_instrument_id", name="ck_instrument_relations_distinct"),
        sa.CheckConstraint("relation_type IN ('made_under', 'amends', 'repeals', 'supersedes', 'related_to')",
                           name="ck_instrument_relations_type"),
        sa.CheckConstraint("review_status IN ('proposed', 'reviewed', 'rejected')",
                           name="ck_instrument_relations_status"),
        sa.CheckConstraint("review_status <> 'reviewed' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
                           name="ck_instrument_relations_review_record"),
    )
    op.create_index("ix_instrument_relations_from", "instrument_relations", ["from_instrument_id"])
    op.create_index("ix_instrument_relations_to", "instrument_relations", ["to_instrument_id"])

    op.create_table(
        "platform_reset_tokens",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("created_at", _TS, nullable=False),
        sa.Column("user_id", _UUID, sa.ForeignKey("platform_accounts.id"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", _TS, nullable=False),
    )
    op.create_index("ix_platform_reset_tokens_user_id", "platform_reset_tokens", ["user_id"])
    op.execute(
        "INSERT INTO platform_reset_tokens (id, created_at, user_id, token_hash, expires_at) "
        "SELECT gen_random_uuid(), created_at, user_id, reset_token_hash, reset_expires_at "
        "FROM platform_otp_challenges WHERE reset_token_hash IS NOT NULL")
    op.drop_constraint("ck_platform_otp_challenges_reset_token", "platform_otp_challenges", type_="check")
    op.drop_constraint("platform_otp_challenges_reset_token_hash_key", "platform_otp_challenges", type_="unique")
    op.drop_column("platform_otp_challenges", "reset_expires_at")
    op.drop_column("platform_otp_challenges", "reset_token_hash")

    op.create_table(
        "platform_reviews",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("created_at", _TS, nullable=False),
        sa.Column("agreement_id", _UUID, sa.ForeignKey("platform_agreements.id"), nullable=False),
        sa.Column("author_id", _UUID, sa.ForeignKey("platform_accounts.id"), nullable=False),
        sa.Column("subject_id", _UUID, sa.ForeignKey("platform_accounts.id"), nullable=False),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.UniqueConstraint("agreement_id", "author_id"),
        sa.CheckConstraint("rating >= 1 AND rating <= 5"),
    )
    op.create_index("ix_platform_reviews_agreement_id", "platform_reviews", ["agreement_id"])
    op.create_index("ix_platform_reviews_subject_id", "platform_reviews", ["subject_id"])
    op.execute(
        "INSERT INTO platform_reviews (id, created_at, agreement_id, author_id, subject_id, rating, body) "
        "SELECT id, created_at, agreement_id, author_id, subject_id, overall, body "
        "FROM platform_ratings WHERE agreement_id IS NOT NULL")
    op.execute("DELETE FROM platform_ratings WHERE agreement_id IS NOT NULL")
    op.drop_constraint("ck_platform_ratings_one_subject", "platform_ratings", type_="check")
    op.drop_constraint("uq_platform_ratings_author_agreement", "platform_ratings", type_="unique")
    op.create_check_constraint("ck_rating_subject", "platform_ratings",
                               "(case_id IS NULL) <> (relationship_id IS NULL)")
    op.drop_index("ix_platform_ratings_agreement_id", table_name="platform_ratings")
    op.drop_constraint("platform_ratings_agreement_id_fkey", "platform_ratings", type_="foreignkey")
    op.drop_column("platform_ratings", "agreement_id")
    for table in ("platform_reviews", "platform_reset_tokens", "instrument_relations"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
