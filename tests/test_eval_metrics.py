"""Ranking metrics and the citation checks of the evaluation scripts, on hand-worked examples."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts.eval import benchmark as b, metrics as m


def test_precision_recall_and_hit_on_a_worked_example():
    # Two relevant provisions exist; the search returned five, the 2nd and 5th are relevant.
    flags = [False, True, False, False, True]
    assert m.precision_at_k(flags, 1) == 0.0 and m.precision_at_k(flags, 3) == pytest.approx(1 / 3)
    assert m.precision_at_k(flags, 5) == pytest.approx(2 / 5)
    assert m.recall_at_k(flags, 1, 2) == 0.0 and m.recall_at_k(flags, 3, 2) == 0.5 and m.recall_at_k(flags, 5, 2) == 1.0
    assert not m.hit_at_k(flags, 1) and m.hit_at_k(flags, 3)
    assert m.first_relevant_rank(flags) == 2 and m.reciprocal_rank(flags) == 0.5


def test_places_that_were_not_filled_count_against_precision_only():
    # An exact section look-up returns one provision: perfect recall, precision@5 of 1/5.
    flags = [True]
    assert m.precision_at_k(flags, 5) == pytest.approx(0.2) and m.recall_at_k(flags, 5, 1) == 1.0
    assert m.precision_at_k([], 3) == 0.0 and m.reciprocal_rank([]) == 0.0 and m.first_relevant_rank([]) is None
    assert m.recall_at_k([True], 3, 0) is None and m.ndcg_at_k([True], 3, 0) is None
    with pytest.raises(ValueError):
        m.precision_at_k(flags, 0)


def test_ndcg_rewards_a_higher_rank():
    assert m.ndcg_at_k([True, False, False], 10, 1) == 1.0
    assert m.ndcg_at_k([False, False, True], 10, 1) == pytest.approx(0.5)             # 1 / log2(4)
    assert m.ndcg_at_k([False, True], 10, 1) > m.ndcg_at_k([False, False, True], 10, 1)
    assert m.ndcg_at_k([False] * 10, 10, 1) == 0.0


def test_summary_averages_over_questions():
    summary = m.ranking_summary([([True], 1), ([False, True], 1), ([False, False, False], 1)], ks=(1, 3))
    assert summary["questions"] == 3
    assert summary["hit_at_1"] == pytest.approx(1 / 3, abs=1e-4) and summary["hit_at_3"] == pytest.approx(2 / 3, abs=1e-4)
    assert summary["precision_at_1"] == pytest.approx(1 / 3, abs=1e-4)
    assert summary["precision_at_3"] == pytest.approx(2 / 9, abs=1e-4)
    assert summary["recall_at_3"] == pytest.approx(2 / 3, abs=1e-4)
    assert summary["mrr"] == pytest.approx((1 + 0.5 + 0) / 3, abs=1e-4)
    assert m.ranking_summary([], ks=(1,))["mrr"] is None


def _snapshot():
    law = uuid4()
    root_a, root_b = uuid4(), uuid4()

    def chunk(root, label, text, page):
        return SimpleNamespace(id=uuid4(), instrument_id=law, root_provision_id=root, label=label, text=text,
                               segments=(SimpleNamespace(page_index=page),))

    chunks = [chunk(root_a, "19", "19. Receipt.– Every manufacturer or trader who sells any goods shall issue a receipt", 4),
              chunk(root_a, "19", "showing the date of sale, the description of goods sold and the price", 5),
              chunk(root_b, "20", "20. Return and refund.– Goods may be returned within the period stated on the receipt", 5)]
    return SimpleNamespace(chunks=chunks, instruments={law: SimpleNamespace(title="The Punjab Consumer Protection Act 2005")})


def test_retrieved_passages_are_counted_once_per_provision():
    snapshot = _snapshot()
    candidates = [SimpleNamespace(chunk=chunk) for chunk in snapshot.chunks]
    provisions = b.ranked_provisions(candidates, snapshot)
    assert provisions == [("The Punjab Consumer Protection Act 2005", "19"), ("The Punjab Consumer Protection Act 2005", "20")]
    expected = [["Consumer Protection", "20"]]
    assert [b.is_expected(title, label, expected) for title, label in provisions] == [False, True]
    assert b.expected_in_publication(snapshot, [["Consumer Protection", "19"], ["Consumer Protection", "99"]]) == 1


def test_a_citation_is_checked_against_the_provision_and_page_it_names():
    snapshot = _snapshot()
    first, second, other = snapshot.chunks
    result = b.citation_check([
        # In the cited chunk, on its page.
        {"chunk_id": str(first.id), "quote": "Every manufacturer or trader who sells any goods", "page_index": 4},
        # Wording from the second passage of the same section: still the cited provision; the page is not this chunk's.
        {"chunk_id": str(first.id), "quote": "the description of goods sold and the price", "page_index": 5},
        # Real statute wording, but attributed to the wrong section.
        {"chunk_id": str(other.id), "quote": "Every manufacturer or trader who sells any goods", "page_index": 5},
        # Too short to judge the wording; an unknown passage is ignored altogether.
        {"chunk_id": str(second.id), "quote": "date of sale", "page_index": 5},
        {"chunk_id": str(uuid4()), "quote": "Every manufacturer or trader who sells any goods", "page_index": 1},
    ], snapshot)
    assert result == {"quotes_located": 3, "quotes_in_cited_provision": 2, "pages_checked": 4, "pages_consistent": 3}
