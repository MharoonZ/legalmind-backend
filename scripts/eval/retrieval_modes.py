"""Compare the retrieval signals: keyword only, semantic only, hybrid, hybrid + reranker.

    python -m scripts.eval.retrieval_modes
    python -m scripts.eval.retrieval_modes --no-rerank            # skip the cross-encoder (slow on a CPU)
    python -m scripts.eval.retrieval_modes --output reports/modes

Every plain-language question in ``data/benchmark_questions.json`` (the
``natural`` and ``robustness`` categories) is ranked four ways by the service's
own ranking function with one signal switched off at a time:

* ``keyword``   BM25 over the published passages only;
* ``semantic``  cosine similarity of BGE-M3 embeddings only;
* ``hybrid``    both lists merged by Reciprocal Rank Fusion (what the service does);
* ``hybrid_rerank``  the hybrid list reordered by the cross-encoder reranker.

Questions that name a section ("section 5 of ...") are answered by the exact
look-up path, which uses none of these signals, so they are left out and
counted. No answer model is called and nothing is written to the database.
The metrics are defined in ``scripts/eval/metrics.py``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

from scripts.eval.benchmark import expected_in_publication, is_expected, percentile, ranked_provisions
from scripts.eval.metrics import KS, first_relevant_rank, ranking_summary

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES = ROOT / "data" / "benchmark_questions.json"
MODES = ("keyword", "semantic", "hybrid", "hybrid_rerank")


async def run(args) -> int:
    from app.bootstrap import build_services
    from app.core.config import get_settings
    from app.db.session import Database
    from app.qa.rerank import CrossEncoderReranker
    from app.retrieval.query import analyze, topic_words

    settings = get_settings()
    db = Database(settings)
    if not await db.connect():
        raise SystemExit("The database is unavailable.")
    services = build_services(db, settings)
    modes = [mode for mode in MODES if args.rerank or mode != "hybrid_rerank"]
    rows, skipped = [], []
    try:
        await services.index.refresh()
        snapshot = services.index.snapshot
        if snapshot is None:
            raise SystemExit("No active publication could be loaded.")
        retrieval = services.retrieval
        if not await retrieval.encoder.warm(snapshot.profile):
            raise SystemExit("The embedding model could not be loaded; semantic search cannot be measured.")
        reranker = None
        if args.rerank:
            # "on": always score the candidates, whatever the host's speed, so quality can be measured.
            reranker = CrossEncoderReranker(settings.model_copy(update={"qa_rerank_mode": "on"}))
            await reranker.warm()
            if not reranker.enabled:
                print("The reranker model is not available locally; skipping hybrid_rerank.", flush=True)
                modes.remove("hybrid_rerank")
        limit = max(10, settings.qa_rerank_candidates)
        cases = [case for case in json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
                 if case.get("expected") and case["category"] in args.categories]
        for case in cases:
            total = expected_in_publication(snapshot, case["expected"])
            analysis = analyze(snapshot, case["question"])
            if analysis.has_reference or not total:
                skipped.append({"id": case["id"], "reason": "names a section" if total else "not in this publication"})
                continue
            # The same preparation as RetrievalService._hybrid.
            scope = analysis.scope if analysis.hard_scope else None
            bias = analysis.scope if analysis.scope and not analysis.hard_scope else None
            query = " ".join(topic_words(analysis, snapshot)) if scope else analysis.search_text
            terms, _ = snapshot.lexical.query_terms(query)
            retrieval.encoder._cache.clear()                    # time a real encoding, not a cache hit
            started = perf_counter()
            vector = await retrieval.encoder.encode(query, snapshot.profile)
            encode_ms = (perf_counter() - started) * 1000
            row = {"id": case["id"], "category": case["category"], "question": case["question"],
                   "expected": case["expected"], "relevant_total": total, "modes": {}}
            for mode in modes:
                started = perf_counter()
                candidates = retrieval._ranked(
                    snapshot, [] if mode == "semantic" else terms, None if mode == "keyword" else vector,
                    scope=scope, bias=bias, limit=limit, jurisdiction=analysis.jurisdiction)
                if mode == "hybrid_rerank":
                    candidates, method = await reranker.rerank(analysis.search_text, candidates, snapshot)
                    if method != "cross_encoder":
                        raise SystemExit(f"The reranker did not run ({method}).")
                elapsed = (perf_counter() - started) * 1000 + (0 if mode == "keyword" else encode_ms)
                provisions = ranked_provisions(candidates, snapshot)
                relevance = [is_expected(title, label, case["expected"]) for title, label in provisions]
                row["modes"][mode] = {"rank": first_relevant_rank(relevance), "relevance": relevance,
                                      "retrieved": [f"{title} | {label}" for title, label in provisions],
                                      "milliseconds": round(elapsed, 1)}
            rows.append(row)
            print(f"{case['id']:32s} " + "  ".join(
                f"{mode}={row['modes'][mode]['rank'] or '-'}" for mode in modes), flush=True)
    finally:
        await services.aclose()
        await db.dispose()

    summary = {
        "run": {"at": datetime.now(UTC).isoformat(timespec="seconds"), "publication": str(snapshot.id),
                "laws": len(snapshot.instruments), "passages": len(snapshot.chunks),
                "embedding_model": snapshot.profile.model_id, "rrf_k": settings.legal_search_rrf_k,
                "candidate_pool": settings.legal_search_candidate_pool,
                "reranker": settings.qa_rerank_model_name if "hybrid_rerank" in modes else None,
                "questions": len(rows), "skipped": skipped},
        "modes": {mode: {
            **ranking_summary([(row["modes"][mode]["relevance"], row["relevant_total"]) for row in rows]),
            "median_ms": percentile([row["modes"][mode]["milliseconds"] for row in rows], 0.5),
            "mean_ms": round(statistics.fmean(row["modes"][mode]["milliseconds"] for row in rows), 1) if rows else None,
            "by_category": {category: ranking_summary(
                [(row["modes"][mode]["relevance"], row["relevant_total"]) for row in rows if row["category"] == category])
                for category in sorted({row["category"] for row in rows})}}
            for mode in modes},
    }
    text = markdown(summary)
    print("\n" + text)
    if args.output:
        folder = Path(args.output)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "results.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
        (folder / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        (folder / "summary.md").write_text(text, encoding="utf-8")
        print(f"reports written to {folder}")
    return 0


def markdown(summary: dict) -> str:
    def pct(value):
        return "–" if value is None else f"{value * 100:.1f}%"

    run, modes = summary["run"], summary["modes"]
    out = [f"# Retrieval signals compared, {run['at']}", "",
           f"Publication {run['publication']}: {run['laws']} laws, {run['passages']} passages. "
           f"{run['questions']} plain-language questions; {len(run['skipped'])} left out "
           f"(they name a section or their provision is not published). Embedding model {run['embedding_model']}; "
           f"RRF k = {run['rrf_k']}; reranker {run['reranker'] or 'not run'}.", "",
           "| Mode | " + " | ".join(f"P@{k}" for k in KS) + " | " + " | ".join(f"R@{k}" for k in KS)
           + " | Hit@1 | Hit@5 | MRR | nDCG@10 | Median ms |",
           "|---|" + "---|" * (2 * len(KS) + 5)]
    for mode, item in modes.items():
        out.append(f"| {mode} | " + " | ".join(pct(item[f"precision_at_{k}"]) for k in KS) + " | "
                   + " | ".join(pct(item[f"recall_at_{k}"]) for k in KS)
                   + f" | {pct(item['hit_at_1'])} | {pct(item['hit_at_5'])} | {item['mrr']} | "
                   f"{item[f'ndcg_at_{max(KS)}']} | {item['median_ms']} |")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--categories", nargs="+", default=["natural", "robustness"])
    parser.add_argument("--no-rerank", dest="rerank", action="store_false", help="Skip the cross-encoder mode")
    parser.add_argument("--output", help="Folder for results.json, summary.json and summary.md")
    sys.exit(asyncio.run(run(parser.parse_args())))
