"""Who made a corpus decision: a signed-in administrator, the pipeline, or a local tool."""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.db.legal_corpus_models import AppUser


@dataclass(frozen=True, slots=True)
class Actor:
    provider: str
    subject: str
    display_name: str
    role: str = "user"
    # True when the identity comes from an authenticated session.
    verified: bool = False


LOCAL_PAGE_REVIEWER = Actor("local_development", "unauthenticated_visual_review",
                            "Local visual reviewer (identity not verified)")
LOCAL_APPROVER = Actor("local_development", "unauthenticated_corpus_approval",
                       "Local corpus approver (identity not verified)")
PIPELINE = Actor("system", "corpus_pipeline", "Automatic pipeline", verified=True)


def platform_admin(account) -> Actor:
    """The corpus identity of a signed-in platform administrator."""
    return Actor("platform", str(account.id), account.name[:200], role="admin", verified=True)


async def ensure_actor(session, actor: Actor) -> UUID:
    await session.execute(insert(AppUser).values(
        id=uuid4(), auth_provider=actor.provider, auth_subject=actor.subject,
        display_name=actor.display_name, role=actor.role,
    ).on_conflict_do_nothing(index_elements=["auth_provider", "auth_subject"]))
    return (await session.execute(select(AppUser.id).where(
        AppUser.auth_provider == actor.provider, AppUser.auth_subject == actor.subject))).scalar_one()
