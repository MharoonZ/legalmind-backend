"""The benchmark's own arithmetic: text overlap, quotation checking and generated questions."""
from types import SimpleNamespace
from uuid import uuid4

from scripts.eval import benchmark as b


def test_overlap_metrics_are_one_for_identical_text_and_zero_for_disjoint_text():
    text = "Every manufacturer or trader who sells any goods shall issue a receipt"
    same = b.text_metrics(text, text)
    assert same["rouge1_precision"] == same["rouge1_recall"] == same["token_f1"] == same["rougeL_f1"] == 1.0
    assert same["bleu"] > 0.99
    other = b.text_metrics("completely unrelated wording here", text)
    assert other["token_f1"] == other["rougeL_f1"] == 0.0 and other["bleu"] < 0.1


def test_rouge_l_rewards_order_and_precision_counts_shared_words():
    reference = b.tokens("the seller shall issue a receipt to the purchaser")
    assert b.rouge_l(b.tokens("the seller shall issue a receipt"), reference) > \
        b.rouge_l(b.tokens("receipt a issue shall seller the"), reference)
    scores = b.rouge_1(b.tokens("the seller must issue a bill"), reference)
    assert round(scores["precision"], 3) == round(4 / 6, 3) and round(scores["recall"], 3) == round(4 / 9, 3)


def test_a_quotation_counts_only_when_it_is_in_the_statute_word_for_word():
    corpus = b.normal("19. Receipt.– Every manufacturer or trader who sells any goods shall issue to the "
                      "purchaser a receipt showing – (a) the date of sale;")
    result = b.quote_check([
        "Every manufacturer or trader who sells any goods shall issue to the purchaser a receipt",   # verbatim
        "every manufacturer or trader   who SELLS any goods",                                         # spacing and case
        "Every seller must provide a receipt to every buyer on demand",                               # invented
        "a receipt",                                                                                  # too short to judge
    ], corpus)
    assert result == {"quotes": 3, "verbatim": 2}


def test_citing_the_expected_section_tolerates_how_the_section_is_written():
    expected = [["Consumer Protection", "19"]]
    assert b.cites_expected([("The Punjab Consumer Protection Act 2005", "Section 19")], expected)
    assert b.cites_expected([("Punjab Consumer Protection Act, 2005", "19")], expected)
    assert not b.cites_expected([("The Punjab Consumer Protection Act 2005", "Section 9")], expected)
    assert not b.cites_expected([("The Sale of Goods Act 1930", "19")], expected)
    assert b.names_section("Under section 19 the seller must issue a receipt.", expected)
    assert not b.names_section("Under section 190 the seller must issue a receipt.", expected)


def test_generated_questions_use_real_sections_and_numbers_that_do_not_exist():
    law_a, law_b = uuid4(), uuid4()

    def chunk(law, label):
        return SimpleNamespace(id=uuid4(), instrument_id=law, kind="section", sequence_in_root=1, label=label,
                               prefix="Title — Section", text="Title — Section" + " statutory words" * 20)

    snapshot = SimpleNamespace(
        chunks=[chunk(law_a, str(n)) for n in range(1, 9)] + [chunk(law_b, str(n)) for n in range(1, 5)],
        instruments={law_a: SimpleNamespace(title="The Alpha Act, 1990"), law_b: SimpleNamespace(title="The Beta Act, 2001")})
    cases = b.generated_cases(snapshot, lookups=6, missing=2, seed=7)
    assert cases == b.generated_cases(snapshot, lookups=6, missing=2, seed=7)          # reproducible
    lookups = [case for case in cases if case["category"] == "lookup"]
    assert len(lookups) == 6 and {case["expected"][0][0] for case in lookups} == {"The Alpha Act, 1990", "The Beta Act, 2001"}
    assert len({case["question"] for case in lookups}) == 6
    for case in (c for c in cases if c["category"] == "missing_section"):
        number = int(case["question"].split("section ")[1].split(" ")[0])
        assert case["trap"] and number > 8


def test_percentiles_and_rates():
    assert b.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.5) == 5 and b.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.95) == 10
    assert b.percentile([], 0.5) is None and b.rate(1, 0) is None and b.rate(3, 4) == 0.75
