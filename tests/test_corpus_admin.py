"""Rules of the admin library that need no database."""
import pytest
from sqlalchemy.exc import OperationalError

from app.corpus import metadata
from app.corpus.admin import allowed_actions
from app.corpus.jobs import is_transient
from app.corpus.pipeline import auto_review_decision


@pytest.mark.parametrize("text, title, kind", [
    ("1\nTHE PRISONS ACT, 1894\n(Act IX of 1894)\nCONTENTS", "The Prisons Act, 1894", "act"),
    ("THE PUNJAB CONTROL OF GOONDAS\nORDINANCE, 1959\n(W.P. Ord. XXXV of 1959)",
     "The Punjab Control of Goondas Ordinance, 1959", "ordinance"),
    ("THE PREVENTION OF CORRUPTION ACT (WEST PAKISTAN EXTENSION) ORDINANCE, 1958",
     "The Prevention of Corruption Act (West Pakistan Extension) Ordinance, 1958", "ordinance"),
    ("THE PUNJAB SOUND SYSTEMS (REGULATION) ACT 2015", "The Punjab Sound Systems (Regulation) Act 2015", "act"),
    ("The Family Courts Act, 1964\nAn Act to make provision", "The Family Courts Act, 1964", "act"),
    ("THE CODE OF CIVIL PROCEDURE, 1908", "The Code of Civil Procedure, 1908", "act"),
    ("THE PUNJAB PRISON RULES, 1978", "The Punjab Prison Rules, 1978", "rule"),
])
def test_a_title_is_read_from_the_first_page(text, title, kind):
    found = metadata.title_from_text(text)
    assert found == title and metadata.instrument_type(found) == kind


def test_text_without_a_title_is_not_guessed():
    assert metadata.title_from_text("scanned page with no heading at all") is None


def test_a_citation_key_is_a_stable_slug():
    assert metadata.citation_key("The Prisons Act, 1894") == "prisons-act-1894"
    assert metadata.citation_key("  THE  Punjab Arms Ordinance, 1965 ") == "punjab-arms-ordinance-1965"


def test_a_file_name_guess_must_be_confirmed(tmp_path):
    missing = metadata.suggest(tmp_path / "absent.pdf", "family_courts-act.pdf")
    assert missing.source == "file_name" and not missing.confident
    assert missing.title == "Family Courts Act"


def check(**overrides):
    return {"hard_blockers": [], "error_count": 0, "warning_count": 0, "page_review": [], **overrides}


def test_automatic_approval_needs_a_clean_audit():
    assert auto_review_decision(check(), "warnings") == (True, [])
    assert auto_review_decision(check(warning_count=2), "warnings")[0]
    assert not auto_review_decision(check(warning_count=2), "strict")[0]
    assert not auto_review_decision(check(error_count=1), "warnings")[0]
    assert not auto_review_decision(check(page_review=[{"page_index": 3}]), "warnings")[0]
    assert not auto_review_decision(check(hard_blockers=["Structure job is not completed."]), "warnings")[0]
    assert not auto_review_decision(check(), "off")[0]


def document(stage, status, **overrides):
    return {"stage": stage, "status": status, "published": False, "metadata_confirmed": True,
            "chunk_set_id": "set", **overrides}


def test_only_actions_valid_for_the_stage_are_offered():
    assert "approve_extraction" in allowed_actions(document("extraction", "needs_review"))
    assert "approve_extraction" not in allowed_actions(document("extraction", "processing"))
    assert "retry" in allowed_actions(document("structure", "failed"))
    assert "approve_chunks" in allowed_actions(document("chunks", "needs_review"))
    waiting = allowed_actions(document("chunks", "needs_review", metadata_confirmed=False, chunk_set_id=None))
    assert "confirm_metadata" in waiting and "approve_chunks" not in waiting
    assert "publish" in allowed_actions(document("publication", "ready"))
    live = allowed_actions(document("publication", "published", published=True))
    assert "unpublish" in live and "archive" not in live and "rebuild_chunks" not in live
    assert allowed_actions(document("publication", "archived")) == ["restore"]


def test_only_infrastructure_failures_are_retried_automatically():
    assert is_transient(TimeoutError())
    assert is_transient(ConnectionResetError())
    assert is_transient(OperationalError("select 1", {}, Exception("connection lost")))
    assert not is_transient(ValueError("The registered page count differs from the stored PDF."))
