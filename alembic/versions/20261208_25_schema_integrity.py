"""Schema review: enforce rules the application already follows, remove one duplicate constraint.

Nothing is dropped that holds information and no column changes type. Every constraint was
checked against the stored rows before it was written.
"""

from alembic import op

revision = "20261208_25"
down_revision = "20261201_24"
branch_labels = None
depends_on = None

_ONE_PARENT = (
    "(CASE WHEN case_id IS NULL THEN 0 ELSE 1 END"
    " + CASE WHEN relationship_id IS NULL THEN 0 ELSE 1 END"
    " + CASE WHEN hiring_request_id IS NULL THEN 0 ELSE 1 END) = 1"
)
_PAIR = ["conversation_id", "user_id", "wakeel_id"]


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")

    # The primary key (chunk_id, ordinal) already enforces this; the copy only cost writes.
    op.drop_constraint("uq_legal_chunk_provisions_chunk_ordinal", "legal_chunk_provisions", type_="unique")

    # An engagement names the request that created it, but nothing made that a real request.
    op.create_foreign_key("fk_platform_relationships_hiring_request", "platform_relationships",
                          "platform_hiring_requests", ["hiring_request_id"], ["id"])
    op.create_index("ix_platform_relationships_hiring_request_id", "platform_relationships",
                    ["hiring_request_id"])

    # Requests and engagements repeat the client and Wakeel of their conversation. A key over
    # all three columns makes the copy impossible to get wrong; it replaces the one-column key.
    op.create_unique_constraint("uq_platform_conversations_pair", "platform_conversations",
                                ["id", "user_id", "wakeel_id"])
    for table in ("platform_hiring_requests", "platform_relationships"):
        op.create_foreign_key(f"fk_{table}_conversation_pair", table, "platform_conversations",
                              _PAIR, ["id", "user_id", "wakeel_id"])
        op.drop_constraint(f"{table}_conversation_id_fkey", table, type_="foreignkey")
        op.create_index(f"ix_{table}_conversation_id", table, ["conversation_id"])

    # A stored file belongs to exactly one of a case, an engagement or a hiring request.
    op.create_check_constraint("ck_platform_attachments_one_parent", "platform_attachments", _ONE_PARENT)


def downgrade():
    op.drop_constraint("ck_platform_attachments_one_parent", "platform_attachments", type_="check")
    for table in ("platform_relationships", "platform_hiring_requests"):
        op.drop_index(f"ix_{table}_conversation_id", table_name=table)
        op.create_foreign_key(f"{table}_conversation_id_fkey", table, "platform_conversations",
                              ["conversation_id"], ["id"])
        op.drop_constraint(f"fk_{table}_conversation_pair", table, type_="foreignkey")
    op.drop_constraint("uq_platform_conversations_pair", "platform_conversations", type_="unique")
    op.drop_index("ix_platform_relationships_hiring_request_id", table_name="platform_relationships")
    op.drop_constraint("fk_platform_relationships_hiring_request", "platform_relationships", type_="foreignkey")
    op.create_unique_constraint("uq_legal_chunk_provisions_chunk_ordinal", "legal_chunk_provisions",
                                ["chunk_id", "ordinal"])
