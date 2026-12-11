"""Regressions for the platform defects found in the December 2026 backend review."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.platform.models import Account
from app.platform.realtime import RealtimeHub
from app.retrieval.index import PublicationIndex
from tests.corpus import make_snapshot
from tests.test_engagements import CASE, get, hire, people
from tests.test_platform import TestDatabase, admin_token, post, register, request
from tests.test_platform import platform as platform_fixture
from tests.test_workflow_enhancements import email_settings as email_settings_fixture

platform = platform_fixture
email_settings = email_settings_fixture

PDF = b"%PDF-1.4\n% working paper\n"
RATING = {"overall": 1, "professionalism": 1, "communication": 1, "responsiveness": 1, "quality": 1,
          "body": "This lawyer never worked for me."}


def verified_wakeel(client, suffix):
    wakeel, token = register(client, "wakeel", suffix)
    post(client, "/admin/actions", admin_token(client),
         {"action": "verify", "resource_id": wakeel["id"], "reason": "Bar registration checked"})
    return wakeel, token


# ------------------------------------------------------------ case assignment
def test_a_closed_case_takes_no_wakeel_so_it_cannot_be_used_to_rate_one(platform):
    client = platform
    wakeel, _ = verified_wakeel(client, "w")
    _, token = register(client)
    case = post(client, "/cases", token, {"title": "Throwaway", "description": "No real matter"}, 201)
    post(client, f"/cases/{case['id']}/updates", token, {"note": "closing", "status": "CLOSED"})
    assignment = {"wakeel_id": wakeel["id"], "reason": "no reason at all"}
    post(client, f"/cases/{case['id']}/assignment", token, assignment, 409)
    post(client, f"/cases/{case['id']}/rating", token, RATING, 409)
    profile = request(client, "GET", f"/wakeels/{wakeel['id']}").json()
    assert profile["review_count"] == 0 and profile["rating"] is None and profile["reviews"] == []

    # An independent case that is still open is assigned as before.
    waiting = post(client, "/cases", token, {"title": "Real matter", "description": "Needs a lawyer"}, 201)
    assigned = post(client, f"/cases/{waiting['id']}/assignment", token, assignment)
    assert assigned["status"] == "ASSIGNED" and assigned["wakeel_id"] == wakeel["id"]


def test_an_engagement_case_stays_with_its_engaged_wakeel(platform):
    client = platform
    user, ut, wakeel, wt = people(client)
    other, other_token = verified_wakeel(client, "other")
    workspace = hire(client, ut, wt, wakeel)
    case = post(client, "/cases", ut, {**CASE, "relationship_id": workspace}, 201)
    post(client, f"/cases/{case['id']}/actions", wt, {"action": "accept"})
    post(client, f"/cases/{case['id']}/messages", wt, {"body": "Privileged advice", "request_id": str(uuid4())}, 201)

    post(client, f"/cases/{case['id']}/assignment", ut, {"wakeel_id": other["id"], "reason": "changed my mind"}, 409)
    assert get(client, f"/cases/{case['id']}", wt)["wakeel_id"] == wakeel["id"]
    get(client, f"/cases/{case['id']}", other_token, 404)
    get(client, f"/cases/{case['id']}/messages", other_token, 404)


# ---------------------------------------------------------------- saved chats
def saved_chat(client):
    _, token = register(client)
    return token, post(client, "/chats", token, {}, 201)


def chat_ask(client, chat, token, **body):
    return request(client, "POST", f"/chats/{chat['id']}/ask", token, json={"request_id": str(uuid4()), **body})


def test_saved_chat_refuses_a_question_without_letters_like_the_public_endpoint(platform):
    token, chat = saved_chat(platform)
    refused = chat_ask(platform, chat, token, question="???")
    assert refused.status_code == 422 and refused.json()["detail"][0]["loc"] == ["body", "question"]
    assert platform.post("/ask", json={"question": "???"}).status_code == 422
    assert chat_ask(platform, chat, token, question="What is theft?").status_code == 200


def test_saved_chat_reads_a_blank_law_as_no_law(platform):
    token, chat = saved_chat(platform)
    answered = chat_ask(platform, chat, token, question="What is theft?", law="   ")
    assert answered.status_code == 200 and answered.json()["response"]["status"] == "answered"


def test_an_imported_chat_with_a_blank_answer_can_be_continued(platform):
    platform.app.state.services.index = PublicationIndex.from_snapshot(make_snapshot())
    _, token = register(platform)
    turn = {"question": "Hello", "response": {"status": "answered", "question": "Hello", "answer": " "}}
    chat = post(platform, "/chats/import", token, {"messages": [turn]}, 201)
    answered = chat_ask(platform, chat, token, question="What is theft?")
    assert answered.status_code == 200
    # The imported question is the only earlier turn: a blank answer is not one.
    assert answered.json()["response"]["answer"] == "Answer with context: 1"


# -------------------------------------------------------------- draft privacy
def test_a_case_draft_and_its_documents_stay_private_to_the_author(platform):
    client = platform
    user, ut, wakeel, wt = people(client)
    workspace = hire(client, ut, wt, wakeel)
    draft = post(client, "/cases", ut, {**CASE, "title": "Not shared yet", "relationship_id": workspace, "draft": True}, 201)
    upload = request(client, "POST", f"/cases/{draft['id']}/attachments", ut,
                     files={"file": ("notes.pdf", PDF, "application/pdf")}, data={"title": "Private notes"})
    assert upload.status_code == 201, upload.text
    document = upload.json()["id"]

    # The author sees the draft and its document in the workspace and the library.
    own = get(client, f"/relationships/{workspace}", ut)
    assert [c["id"] for c in own["cases"]] == [draft["id"]] and [d["id"] for d in own["documents"]] == [document]
    assert [d["id"] for d in get(client, "/documents", ut)] == [document]
    assert request(client, "GET", f"/documents/{document}", ut).content == PDF

    # The other party finds it by no route and is not told about it.
    shared = get(client, f"/relationships/{workspace}", wt)
    assert shared["cases"] == [] and shared["documents"] == []
    assert get(client, "/documents", wt) == []
    get(client, f"/documents/{document}", wt, 404)
    get(client, f"/cases/{draft['id']}/attachments/{document}", wt, 404)
    get(client, f"/cases/{draft['id']}/messages", wt, 404)
    assert "New case document" not in [n["title"] for n in get(client, "/notifications", wt)]
    planted = request(client, "POST", f"/cases/{draft['id']}/attachments", wt,
                      files={"file": ("planted.pdf", PDF, "application/pdf")})
    assert planted.status_code == 404

    # Submitting the draft is what shares it.
    post(client, f"/cases/{draft['id']}/actions", ut, {"action": "submit"})
    shared = get(client, f"/relationships/{workspace}", wt)
    assert [c["id"] for c in shared["cases"]] == [draft["id"]] and [d["id"] for d in shared["documents"]] == [document]
    assert [d["id"] for d in get(client, "/documents", wt)] == [document]
    for path in (f"/documents/{document}", f"/cases/{draft['id']}/attachments/{document}"):
        assert request(client, "GET", path, wt).content == PDF


# ------------------------------------------------------------------- recovery
def test_a_decoy_challenge_does_not_tell_registered_addresses_apart(platform, email_settings):
    register(platform)  # a@example.test
    decoy = post(platform, "/auth/forgot-password", None, {"email": "made-up@example.test"})

    def verify(email):
        body = {"email": email, "challenge_id": decoy["challenge_id"], "otp": "000000"}
        return post(platform, "/auth/verify-otp", None, body, 400)

    registered, unknown = verify("a@example.test"), verify("nobody@example.test")
    assert registered == unknown and registered["code"] == "otp_invalid"
    # For the address it was issued to, the decoy still behaves like a real challenge.
    own = verify("made-up@example.test")
    assert own["code"] == "otp_incorrect" and own["attempts_remaining"] == 4


# -------------------------------------------------------------- announcements
class RecordedNotify:
    """Stands in for the PostgreSQL connection that RealtimeHub.publish sends NOTIFY through."""

    def __init__(self):
        self.payloads = []

    async def execute(self, statement, parameters):
        self.payloads += [row["payload"] for row in parameters]


def test_an_announcement_to_a_large_audience_fits_a_postgresql_notify(platform, monkeypatch):
    client = platform

    async def seed():
        async with client.app.state.db.session() as db:
            db.add_all([Account(email=f"member{n}@example.test", name=f"Member {n}", password_hash="x:y")
                        for n in range(600)])
            await db.commit()

    client.portal.call(seed)
    hub = client.app.state.realtime
    events, publish = [], hub.publish

    async def record(session, queued):
        events.extend(queued)
        return await publish(session, queued)

    monkeypatch.setattr(hub, "publish", record)
    sent = post(client, "/admin/announcements", admin_token(client),
                {"title": "Scheduled maintenance tonight", "audience": "all"}, 201)
    told = [uid for event in events if event["type"] == "invalidate" for uid in event["recipients"]]
    assert sent["sent"] == 600 and len(told) == len(set(told)) == 600

    # PostgreSQL refuses a NOTIFY payload of 8000 bytes or more, which fails the whole request.
    postgres = RealtimeHub(SimpleNamespace(engine=SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))))
    connection = RecordedNotify()
    client.portal.call(postgres.publish, connection, events)
    assert connection.payloads and max(len(payload.encode()) for payload in connection.payloads) < 8000


# ------------------------------------------------------------ connection pool
@pytest.fixture
def request_pool(platform, monkeypatch):
    """Swap in a database whose request pool is as small as asked; the limiter keeps a pool of its own."""
    made = []

    def build(**pool):
        url = platform.app.state.db.engine.url
        database = TestDatabase(url)
        database.engine = create_async_engine(url, **pool)
        database.limiter_engine = create_async_engine(url)
        database.factory = async_sessionmaker(database.engine, expire_on_commit=False)
        monkeypatch.setattr(platform.app.state, "db", database)
        made.append(database)
        return database

    yield build
    for database in made:
        platform.portal.call(database.limiter_engine.dispose)
        platform.portal.call(database.engine.dispose)


async def simultaneous(app, token, count):
    """Send ``count`` signed-in requests at once, on the application's own event loop."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    headers = {"X-LegalMind-Client": "web", "Cookie": "legalmind_session=" + token}
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers=headers) as client:
        return await asyncio.gather(*[client.get("/platform/notifications/count") for _ in range(count)])


def test_ten_simultaneous_requests_do_not_exhaust_the_request_pool(platform, request_pool):
    _, token = register(platform)
    # The defaults of DB_POOL_SIZE and DB_MAX_OVERFLOW: ten connections, one held by each request.
    request_pool(pool_size=5, max_overflow=5, pool_timeout=1)
    replies = platform.portal.call(simultaneous, platform.app, token, 10)
    assert [reply.status_code for reply in replies] == [200] * 10


def test_a_request_that_finds_no_free_connection_is_told_to_retry(platform, request_pool):
    _, token = register(platform)
    database = request_pool(pool_size=1, max_overflow=0, pool_timeout=0.2)

    async def while_the_pool_is_busy():
        async with database.engine.connect():
            return (await simultaneous(platform.app, token, 1))[0]

    reply = platform.portal.call(while_the_pool_is_busy)
    assert reply.status_code == 503 and reply.json()["code"] == "unavailable"
    assert reply.headers["retry-after"] == "5"


# ------------------------------------------------------------------ case notes
def test_a_note_can_be_added_while_a_case_is_accepted(platform):
    client = platform
    user, ut, wakeel, wt = people(client)
    workspace = hire(client, ut, wt, wakeel)
    case = post(client, "/cases", ut, {**CASE, "proposed_fee": None, "relationship_id": workspace}, 201)
    assert post(client, f"/cases/{case['id']}/actions", wt, {"action": "accept"})["status"] == "ACCEPTED"
    for token in (ut, wt):
        assert "update" in get(client, f"/cases/{case['id']}", token)["actions"]
        note = {"note": "Documents received, thank you", "status": "ACCEPTED"}
        assert post(client, f"/cases/{case['id']}/updates", token, note)["status"] == "ACCEPTED"

    # A note still cannot move a case back to ACCEPTED.
    fee = post(client, f"/cases/{case['id']}/fees", wt, {"amount": "1000.00"}, 201)
    post(client, f"/cases/{case['id']}/fees/{fee['id']}/decision", ut, {"action": "accept"})
    post(client, f"/cases/{case['id']}/updates", wt, {"note": "Work started", "status": "ACTIVE"})
    post(client, f"/cases/{case['id']}/updates", wt, {"note": "Going back", "status": "ACCEPTED"}, 409)
