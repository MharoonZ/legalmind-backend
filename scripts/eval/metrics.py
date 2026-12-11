"""Ranking metrics shared by the evaluation scripts. Pure functions, no I/O.

Every function takes ``relevance``: one boolean per retrieved item, best first,
where ``True`` means that item is one of the provisions labelled as answering
the question. An "item" is a distinct provision (law + section), so several
passages cut from one long section count once.

    precision@k   relevant items in the top k, divided by k
    recall@k      relevant items in the top k, divided by all relevant items
    hit@k         1 when at least one relevant item is in the top k, else 0
    MRR           mean over questions of 1 / (rank of the first relevant item)
    nDCG@k        like recall@k but an item counts for less the lower it is ranked

With one answering provision per question (most questions here) precision@k
cannot exceed 1/k, hit@k equals recall@k and precision@1 equals hit@1.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

KS = (1, 3, 5, 10)


def precision_at_k(relevance: Sequence[bool], k: int) -> float:
    """Share of the top ``k`` places that hold a relevant item (empty places count as misses)."""
    if k <= 0:
        raise ValueError("k must be positive")
    return sum(bool(flag) for flag in relevance[:k]) / k


def recall_at_k(relevance: Sequence[bool], k: int, relevant_total: int) -> float | None:
    """Share of all relevant items that appear in the top ``k``; ``None`` when nothing is relevant."""
    if k <= 0:
        raise ValueError("k must be positive")
    if relevant_total <= 0:
        return None
    return min(sum(bool(flag) for flag in relevance[:k]), relevant_total) / relevant_total


def hit_at_k(relevance: Sequence[bool], k: int) -> bool:
    return any(relevance[:k])


def first_relevant_rank(relevance: Sequence[bool]) -> int | None:
    """1-based rank of the first relevant item, or ``None`` when none was retrieved."""
    for rank, flag in enumerate(relevance, 1):
        if flag:
            return rank
    return None


def reciprocal_rank(relevance: Sequence[bool]) -> float:
    rank = first_relevant_rank(relevance)
    return 1.0 / rank if rank else 0.0


def ndcg_at_k(relevance: Sequence[bool], k: int, relevant_total: int) -> float | None:
    """Binary nDCG: discounted gain of the top ``k`` over the best possible ordering."""
    if relevant_total <= 0:
        return None
    gain = sum(1.0 / math.log2(rank + 1) for rank, flag in enumerate(relevance[:k], 1) if flag)
    ideal = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(k, relevant_total) + 1))
    return min(gain / ideal, 1.0)


def mean(values: Iterable[float | None]) -> float | None:
    kept = [value for value in values if value is not None]
    return round(sum(kept) / len(kept), 4) if kept else None


def ranking_summary(rows: Sequence[tuple[Sequence[bool], int]], ks: Sequence[int] = KS) -> dict:
    """Average the metrics over ``rows`` of ``(relevance, relevant_total)``, one per question."""
    summary: dict = {"questions": len(rows)}
    for k in ks:
        summary[f"precision_at_{k}"] = mean(precision_at_k(flags, k) for flags, _ in rows)
        summary[f"recall_at_{k}"] = mean(recall_at_k(flags, k, total) for flags, total in rows)
        summary[f"hit_at_{k}"] = mean(float(hit_at_k(flags, k)) for flags, _ in rows)
    summary["mrr"] = mean(reciprocal_rank(flags) for flags, _ in rows)
    summary[f"ndcg_at_{max(ks)}"] = mean(ndcg_at_k(flags, max(ks), total) for flags, total in rows)
    return summary
